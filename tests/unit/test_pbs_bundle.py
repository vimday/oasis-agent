"""Offline unit and loopback Anvil tests for dual-executor PBS bundle simulation & fork drill."""

import copy
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import RPCEndpoint

from oasis_agent.fastpath import pbs_bundle as pbs_bundle_mod
from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_EXECUTOR_MODES,
    ALLOWED_SIMULATION_METHODS,
    ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES,
    ATOMIC_EKUBO_BURN_PACKED1_SELECTOR,
    ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE,
    ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_1D_SELECTOR,
    ATOMIC_EKUBO_PACKED_1D_SIGNATURE,
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD,
    ATOMIC_EKUBO_PACKED_MAX_UINT64,
    ATOMIC_EKUBO_PACKED_MAX_UINT96,
    ATOMIC_EKUBO_PACKED_SELECTOR,
    ATOMIC_EKUBO_PACKED_SIGNATURE,
    ATOMIC_EXECUTOR_MODES,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_1D_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96,
    DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS,
    DEFAULT_MAX_BRIBE_WEI,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_PBS_BUILDERS_BY_NAME,
    DEFAULT_SEQUENTIAL_2TX_PBS_BUILDERS,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    DUAL_DEEP_SEQUENTIAL_2TX_EXECUTOR_MODE,
    FORBIDDEN_SUBMISSION_METHODS,
    INVENTORY_BURN_PACKED2_CALLDATA_BYTES,
    INVENTORY_BURN_PACKED2_SELECTOR,
    INVENTORY_BURN_PACKED2_SIGNATURE,
    INVENTORY_PACKED_0D_CALLDATA_BYTES,
    INVENTORY_PACKED_0D_SELECTOR,
    INVENTORY_PACKED_0D_SIGNATURE,
    INVENTORY_PACKED_1D_CALLDATA_BYTES,
    INVENTORY_PACKED_1D_SELECTOR,
    INVENTORY_PACKED_1D_SIGNATURE,
    INVENTORY_PACKED_2D_CALLDATA_BYTES,
    INVENTORY_PACKED_2D_SELECTOR,
    INVENTORY_PACKED_2D_SIGNATURE,
    INVENTORY_PACKED_MAX_UINT64,
    INVENTORY_PACKED_MAX_UINT96,
    REFUND_ALIGNMENT_FINAL_TX,
    REFUND_ALIGNMENT_SOLVENT_SPLIT,
    REFUND_ALIGNMENT_ZERO_BRIBE,
    SEQUENTIAL_2TX_NONCE_OFFSETS,
    SEQUENTIAL_2TX_TX_ORDER,
    SPLIT_EXECUTOR_MODE,
    SPLIT_UNIV4_UNIV3_EXECUTOR_MODE,
    TRI_SPLIT_EXECUTOR_MODE,
    UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA,
    WSTETH_TWO_HOP_EXECUTOR_MODE,
    WSTETH_TWO_HOP_FUNCTION_SELECTOR,
    WSTETH_TWO_HOP_FUNCTION_SIGNATURE,
    WSTETH_TWO_HOP_MAX_INT128,
    WSTETH_TWO_HOP_TUPLE_ABI_TYPE,
    AtomicEkuboBurnPackedIntent,
    AtomicWstethTwoHopBurnPackedIntent,
    BuilderProbeResult,
    BundleSimulationResult,
    InventoryBurnPackedIntent,
    PbsBuilderEndpoint,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    UnsignedSequential2TxPbsBundleSpec,
    WstethTwoHopBurnIntent,
    build_atomic_ekubo_packed_bundle_envelope,
    build_atomic_wsteth_two_hop_packed_bundle_envelope,
    build_eth_call_bundle_payload,
    build_inventory_packed_bundle_envelope,
    build_mev_sim_bundle_payload,
    build_unsigned_sequential_2tx_pbs_bundle_spec,
    build_wsteth_two_hop_bundle_envelope,
    encode_atomic_ekubo_burn_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
    encode_inventory_burn_packed_calldata,
    encode_wsteth_two_hop_burn_calldata,
    pack_atomic_ekubo_burn_words,
    pack_atomic_wsteth_two_hop_words,
    pack_inventory_burn_words,
    parse_bundle_simulation_result,
    parse_strict_json,
    probe_builder_endpoints,
    reconcile_bundle_simulation,
    summarize_simulation_payload_redacted,
    validate_builder_rpc_url,
    validate_pbs_bundle_envelope,
    verify_unsigned_sequential_2tx_pbs_bundle_spec,
)
from oasis_agent.fastpath.reth_wsteth_hop import ERC20_TRANSFER_TOPIC0
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.run_pbs_bundle_fork_drill import (
    COMPETITOR_RETH_HOLDER_ADDRESS,
    DEFAULT_RETH_DONOR_CANDIDATES,
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ERR_BRIBE_EXCEEDS_CAP_SELECTOR,
    ERR_TWO_HOP_ETH_OWED_EXCEEDS_MAX_SELECTOR,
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
    _build_atomic_contract_fn,
    _encode_calldata,
    assemble_drill_report,
    build_anvil_command,
    build_arg_parser,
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
    load_executor_artifact,
    parse_minipools_arg,
    parse_pool_config,
    parse_sqrt_price_limit_x96,
    parse_sqrt_ratio_limit,
    predict_next_base_fee_wei,
    resolve_anvil_backend,
    resolve_executor_defaults,
    resolve_hardfork,
    run_pbs_bundle_drill_on_w3,
    run_pbs_bundle_fork_drill,
    validate_drill_params,
    validate_fork_url,
)
from scripts.run_reth_dynamic_pbs_drill import (
    encode_atomic_ekubo_packed_calldata as drill_encode_atomic_ekubo_packed,
)
from scripts.run_reth_dynamic_pbs_drill import (
    encode_atomic_wsteth_two_hop_packed_calldata as drill_encode_twohop_packed,
)
from scripts.run_reth_dynamic_pbs_drill import (
    encode_inventory_burn_packed_calldata as drill_encode_packed,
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


def _has_local_anvil_and_atomic_artifacts(artifacts_dir: Path = Path("contracts/out")) -> bool:
    if shutil.which("anvil") is None:
        return False
    required = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
        artifacts_dir / "PoolManager.sol/PoolManager.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
    )
    if not all(path.is_file() for path in required):
        return False
    try:
        load_atomic_executor_artifact(artifacts_dir)
    except FileNotFoundError, ValueError:
        return False
    return True


def _has_local_anvil_and_tri_split_artifacts(artifacts_dir: Path = Path("contracts/out")) -> bool:
    if not _has_local_anvil_and_atomic_artifacts(artifacts_dir):
        return False
    tri_required = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockUniswapV3Pool.json",
    )
    if not all(path.is_file() for path in tri_required):
        return False
    try:
        load_atomic_executor_artifact(artifacts_dir, require_tri_split=True)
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
        "buildernet",
    )
    assert DEFAULT_PBS_BUILDERS_BY_NAME["titan"].rpc_url == "https://rpc.titanbuilder.xyz"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["beaverbuild"].rpc_url == "https://rpc.beaverbuild.org"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["flashbots"].rpc_url == "https://relay.flashbots.net"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["buildernet"].rpc_url == "https://rpc.buildernet.org"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["titan"].protocol == "eth_callBundle"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["flashbots"].protocol == "mev_simBundle"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["buildernet"].protocol == "mev_simBundle"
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
    assert len(results) == 4
    assert all(r.ok is True and r.chain_id == 1 and type(r.rtt_us) is int for r in results)
    assert len(calls) == 4

    # Verify original SQLite ledger recorded exactly 1 request per builder and blocks exhaustion.
    policies = tuple(
        BudgetPolicy(source=f"pbs_{ep.name}", max_requests=1, min_interval_ms=1_000)
        for ep in sorted(DEFAULT_PBS_BUILDER_CATALOG, key=lambda item: item.name)
    )
    with RpcBudget(budget_db, policies, read_only=True) as budget:
        assert budget.counts() == {
            "pbs_beaverbuild": 1,
            "pbs_buildernet": 1,
            "pbs_flashbots": 1,
            "pbs_titan": 1,
        }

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
        assert budget.counts() == {
            "pbs_beaverbuild": 0,
            "pbs_buildernet": 0,
            "pbs_flashbots": 0,
            "pbs_titan": 1,
        }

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
        assert budget.counts() == {
            "pbs_beaverbuild": 0,
            "pbs_buildernet": 0,
            "pbs_flashbots": 0,
            "pbs_titan": 1,
        }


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
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(100 * 10**18)]
        )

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
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(50 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )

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

    # Scenario 4: Negative Control C - Excess bribe cap guard blocked pre-simulation.
    s4 = report["scenarios"]["negative_control_c_bribe_cap"]
    assert s4["validation"]["admitted"] is False
    assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
    assert s4["executed_on_fork"] is False
    assert s4["blocked_before_simulation"] is True
    assert s4["state_block_unchanged"] is True
    assert report["summary"]["negative_control_c_blocked"] is True

    _assert_no_floats(report)
    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))


def test_atomic_executor_mode_validation_and_reconciliation() -> None:
    """Verify dual-executor atomic zero-inventory, exact profit, and bribe policy guards."""
    assert (
        frozenset(
            {
                "inventory",
                "atomic_ekubo",
                "atomic_univ4",
                "atomic_split_ekubo_univ4",
                "atomic_split_univ4_univ3",
                "atomic_tri_split",
                "atomic_wsteth_two_hop",
                "dual_deep_sequential_2tx",
            }
        )
        == ALLOWED_EXECUTOR_MODES
    )
    assert (
        frozenset(
            {
                "atomic_ekubo",
                "atomic_univ4",
                "atomic_split_ekubo_univ4",
                "atomic_split_univ4_univ3",
                "atomic_tri_split",
                "atomic_wsteth_two_hop",
                "dual_deep_sequential_2tx",
            }
        )
        == ATOMIC_EXECUTOR_MODES
    )

    with pytest.raises(ValueError, match="executor_mode"):
        _sample_envelope(executor_mode="invalid_mode")

    policy = PbsBundlePolicy()
    next_base_fee = 200_000_000
    eth_owed = 20_970_089_299_116_378
    eth_redeemed = 21_285_588_449_271_062
    gross_profit = eth_redeemed - eth_owed  # 315,499,150,154,684 wei
    bribe = 100_000_000_000_000
    gas_used = 327_091
    tx_gas_fee = gas_used * next_base_fee  # 65,418,200,000,000 wei

    ekubo_env = _sample_envelope(
        executor_mode="atomic_ekubo",
        expected_gross_wei=gross_profit,
        expected_bribe_wei=bribe,
        max_fee_per_gas_wei=225_000_000,
    )
    ok_pre = validate_pbs_bundle_envelope(
        ekubo_env,
        next_base_fee,
        policy,
        executor_mode="atomic_ekubo",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert ok_pre.admitted is True

    # Non-zero starting inventory in atomic mode fails closed pre-simulation.
    nonzero_pre = validate_pbs_bundle_envelope(
        ekubo_env,
        next_base_fee,
        policy,
        executor_mode="atomic_ekubo",
        executor_eth_before_wei=1,
        executor_reth_before_wei=2,
    )
    assert nonzero_pre.admitted is False
    assert "non_zero_atomic_eth_inventory" in nonzero_pre.rejection_reasons
    assert "non_zero_atomic_reth_inventory" in nonzero_pre.rejection_reasons

    # Partial balance snapshot raises ValueError.
    with pytest.raises(ValueError, match="both be set or both None"):
        validate_pbs_bundle_envelope(
            ekubo_env,
            next_base_fee,
            policy,
            executor_eth_before_wei=0,
        )

    # Executor mode mismatch fails closed.
    mismatch_pre = validate_pbs_bundle_envelope(
        ekubo_env,
        next_base_fee,
        policy,
        executor_mode="atomic_univ4",
    )
    assert mismatch_pre.admitted is False
    assert "executor_mode_mismatch" in mismatch_pre.rejection_reasons

    # Bribe cap & bribe share pre-simulation negative controls on atomic envelopes.
    over_bribe_env = _sample_envelope(
        executor_mode="atomic_ekubo",
        expected_gross_wei=100_000_000_000_000_000,
        expected_bribe_wei=policy.max_bribe_wei + 1,
    )
    v_bribe_cap = validate_pbs_bundle_envelope(over_bribe_env, next_base_fee, policy)
    assert v_bribe_cap.admitted is False
    assert "bribe_exceeds_cap" in v_bribe_cap.rejection_reasons

    over_share_env = _sample_envelope(
        executor_mode="atomic_univ4",
        expected_gross_wei=11_419_898_815_903_522,
        expected_bribe_wei=10_971_309_276_998_870,
    )
    # 96.07% > default 95.00% policy cap -> rejected!
    v_share_95 = validate_pbs_bundle_envelope(over_share_env, next_base_fee, policy)
    assert v_share_95.admitted is False
    assert "bribe_share_exceeds_cap" in v_share_95.rejection_reasons
    # Under explicit 97.00% policy cap -> admitted!
    v_share_97 = validate_pbs_bundle_envelope(
        over_share_env,
        next_base_fee,
        PbsBundlePolicy(max_bribe_share_of_gross_bps=9_700),
    )
    assert v_share_97.admitted is True

    # Strict JSON parser accepts optional atomic fields and reconciles exact 0-wei invariants.
    atomic_sim_json = json.dumps(
        {
            "status": 1,
            "reverting": False,
            "coinbase_diff_wei": bribe,
            "gas_used": gas_used,
            "eth_received_wei": gross_profit,
            "bribe_wei": bribe,
            "tx_gas_fee_wei": tx_gas_fee,
            "tx_hash": _SYNTHETIC_HASH_1,
            "executor_eth_before_wei": 0,
            "executor_reth_before_wei": 0,
            "executor_eth_after_wei": gross_profit - bribe,
            "executor_reth_after_wei": 0,
            "eth_redeemed_wei": eth_redeemed,
            "eth_owed_wei": eth_owed,
            "gross_profit_wei": gross_profit,
        }
    )
    atomic_sim = parse_bundle_simulation_result(atomic_sim_json)
    verdict_ok = reconcile_bundle_simulation(
        ekubo_env,
        atomic_sim,
        policy=policy,
        executor_mode="atomic_ekubo",
    )
    assert verdict_ok.admitted is True
    assert verdict_ok.coinbase_residual_wei == 0
    assert verdict_ok.net_profit_wei == gross_profit - bribe - tx_gas_fee

    # Missing atomic fields fail closed.
    incomplete_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=bribe,
        gas_used=gas_used,
        eth_received_wei=gross_profit,
        bribe_wei=bribe,
        tx_gas_fee_wei=tx_gas_fee,
    )
    v_missing = reconcile_bundle_simulation(ekubo_env, incomplete_sim, policy=policy)
    assert v_missing.admitted is False
    assert {
        "missing_atomic_inventory_balances",
        "missing_atomic_post_balances",
        "missing_atomic_accounting",
    }.issubset(set(v_missing.rejection_reasons))

    # 1-wei start inventory, 1-wei rETH residual, 1-wei gross mismatch, 1-wei ETH residual.
    bad_atomic_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=bribe,
        gas_used=gas_used,
        eth_received_wei=gross_profit + 1,
        bribe_wei=bribe,
        tx_gas_fee_wei=tx_gas_fee,
        executor_eth_before_wei=1,
        executor_reth_before_wei=1,
        executor_eth_after_wei=gross_profit - bribe + 2,
        executor_reth_after_wei=1,
        eth_redeemed_wei=eth_redeemed,
        eth_owed_wei=eth_owed,
        gross_profit_wei=gross_profit - 1,
    )
    v_bad = reconcile_bundle_simulation(ekubo_env, bad_atomic_sim, policy=policy)
    assert v_bad.admitted is False
    assert {
        "non_zero_atomic_eth_inventory",
        "non_zero_atomic_reth_inventory",
        "non_zero_atomic_reth_residual",
        "atomic_gross_profit_mismatch",
        "atomic_eth_received_mismatch",
        "atomic_executor_eth_residual",
    }.issubset(set(v_bad.rejection_reasons))

    # Post-simulation bribe-cap & bribe-share rejection under tighter policy.
    tight_policy = PbsBundlePolicy(
        max_bribe_wei=bribe - 1,
        max_bribe_share_of_gross_bps=1_000,
    )
    v_tight = reconcile_bundle_simulation(ekubo_env, atomic_sim, policy=tight_policy)
    assert v_tight.admitted is False
    assert "bribe_exceeds_cap" in v_tight.rejection_reasons
    assert "bribe_share_exceeds_cap" in v_tight.rejection_reasons


def test_unified_drill_cli_defaults_validation_before_anvil_and_atomic_decoders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify mode-specific CLI defaults, Osaka auto-hardfork, and pre-anvil validation."""
    parser = build_arg_parser()

    inv_args = parser.parse_args(["--out", "inv.json"])
    assert inv_args.executor == "inventory"
    assert inv_args.hardfork is None
    assert resolve_hardfork(inv_args.executor, inv_args.hardfork) == "cancun"
    assert inv_args.fork_block == 26_676_034
    assert inv_args.minipools == "0x3c1441be074932d187f6691bc196232d11b1f764"
    assert inv_args.bribe_wei == 91_675_000_000_000

    ekubo_args = parser.parse_args(["--executor", "atomic_ekubo", "--out", "ekubo.json"])
    assert ekubo_args.executor == "atomic_ekubo"
    assert ekubo_args.hardfork is None
    assert resolve_hardfork(ekubo_args.executor, ekubo_args.hardfork) == "osaka"
    assert ekubo_args.fork_block == 26_676_074
    assert len(parse_minipools_arg(ekubo_args.minipools)) == 3
    assert ekubo_args.bribe_wei == 100_000_000_000_000
    assert ekubo_args.eth_swap_in_wei == 20_970_089_299_116_378
    assert ekubo_args.skip_ahead == 0

    univ4_args = parser.parse_args(["--executor", "atomic_univ4", "--out", "univ4.json"])
    assert univ4_args.executor == "atomic_univ4"
    assert univ4_args.hardfork is None
    assert resolve_hardfork(univ4_args.executor, univ4_args.hardfork) == "osaka"
    assert univ4_args.fork_block == 26_688_871
    assert univ4_args.minipools == ""
    assert univ4_args.bribe_wei == 10_971_309_276_998_870
    assert univ4_args.univ4_fee == 20_500
    assert univ4_args.univ4_tick_spacing == 205
    assert univ4_args.univ4_amount_specified == -871_200_000_000_000_000
    assert univ4_args.univ4_sqrt_price_limit_x96 == "4295128740"
    assert univ4_args.fund_reth_collateral_wei == 0

    # Explicit override of 0 bribe and cancun hardfork is preserved.
    explicit_args = parser.parse_args(
        [
            "--executor",
            "atomic_univ4",
            "--hardfork",
            "cancun",
            "--bribe-wei",
            "0",
            "--out",
            "u.json",
        ]
    )
    assert explicit_args.hardfork == "cancun"
    assert resolve_hardfork(explicit_args.executor, explicit_args.hardfork) == "cancun"
    assert explicit_args.bribe_wei == 0

    # Anvil command honors hardfork flag for both local and docker backends.
    osaka_cmd, _ = build_anvil_command(
        backend="local",
        port=18557,
        fork_url="https://eth.drpc.org",
        fork_block=26_676_074,
        hardfork="osaka",
    )
    assert osaka_cmd[osaka_cmd.index("--hardfork") + 1] == "osaka"
    docker_osaka, _ = build_anvil_command(
        backend="docker",
        port=18558,
        fork_url="https://eth.drpc.org",
        fork_block=26_688_871,
        hardfork="osaka",
        container_name="pbs-osaka-test",
    )
    assert docker_osaka[docker_osaka.index("--hardfork") + 1] == "osaka"

    # CRITICAL: Even on Docker-only hosts (no `anvil` on PATH), invalid CLI args raise ValueError
    # BEFORE checking local `anvil` binary!
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="unsupported executor"):
        run_pbs_bundle_fork_drill(out_path=tmp_path / "x.json", executor="unknown")
    with pytest.raises(ValueError, match="unsupported hardfork"):
        run_pbs_bundle_fork_drill(out_path=tmp_path / "x.json", hardfork="shanghai")
    with pytest.raises(ValueError, match="fund_reth_collateral_wei"):
        run_pbs_bundle_fork_drill(
            out_path=tmp_path / "x.json",
            executor="inventory",
            fund_reth_collateral_wei=1,
        )
    with pytest.raises(ValueError, match="extension address"):
        run_pbs_bundle_fork_drill(
            out_path=tmp_path / "x.json",
            executor="atomic_ekubo",
            pool_config="0x" + "11" * 32,
        )
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_pbs_bundle_fork_drill(
            out_path=tmp_path / "x.json",
            executor="atomic_univ4",
            univ4_amount_specified=0,
        )
    with pytest.raises(ValueError, match="rpc-budget-db"):
        run_pbs_bundle_fork_drill(
            out_path=tmp_path / "x.json",
            executor="atomic_ekubo",
            probe_builders=True,
            rpc_budget_db=None,
        )

    # Canonical parsers and event decoders match run_atomic_reth_burn_fork_replay.py.
    assert resolve_executor_defaults("atomic_ekubo")["hardfork"] == "osaka"
    assert parse_sqrt_ratio_limit("0x00000000400065a8177fae27") == 0x400065A8177FAE27
    assert len(parse_pool_config(ekubo_args.pool_config)) == 32
    assert len(parse_pool_config("0x" + "00" * 30 + "03e8")) == 32
    assert parse_sqrt_price_limit_x96("4295128740") == 4_295_128_740
    assert (
        derive_univ4_pool_id(
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            fee=20_500,
            tick_spacing=205,
        )
        == UNIV4_ETH_RETH_POOL_ID
    )
    validated_u4 = validate_drill_params(executor="atomic_univ4", fund_reth_collateral_wei=123)
    assert validated_u4["hardfork"] == "osaka"
    assert validated_u4["fund_reth_collateral_wei"] == 123

    executor_addr = "0x3333333333333333333333333333333333333333"
    ekubo_data = (
        bytes.fromhex(executor_addr[2:])
        + bytes.fromhex(EKUBO_ETH_RETH_POOL_ID[2:])
        + (20_970_089_299_116_378).to_bytes(16, "big", signed=True)
        + (-18_067_000_000_000_000).to_bytes(16, "big", signed=True)
        + b"\x00" * 32
    )
    ekubo_evt = extract_ekubo_swap_event(
        [{"address": EKUBO_CORE_ADDRESS, "topics": [], "data": "0x" + ekubo_data.hex()}],
        expected_ekubo_address=EKUBO_CORE_ADDRESS,
        expected_sender=executor_addr,
    )
    assert ekubo_evt is not None
    assert ekubo_evt["delta0"] == 20_970_089_299_116_378
    assert ekubo_evt["delta1"] == -18_067_000_000_000_000

    topic_sender = "0x" + ("0" * 24) + executor_addr[2:]
    swap_data = (
        "0x"
        + encode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            [
                -871_200_000_000_000_000,
                749_069_653_071_770_071,
                74_401_412_061_116_157_733_357_855_518,
                500 * 10**18,
                -1258,
                20_500,
            ],
        ).hex()
    )
    univ4_evt = extract_univ4_swap_event(
        [
            {
                "address": UNIV4_POOL_MANAGER_ADDRESS,
                "topics": [UNIV4_SWAP_TOPIC0, UNIV4_ETH_RETH_POOL_ID, topic_sender],
                "data": swap_data,
            }
        ],
        expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        expected_pool_id=UNIV4_ETH_RETH_POOL_ID,
        expected_sender=executor_addr,
    )
    assert univ4_evt is not None
    assert univ4_evt["amount0"] == -871_200_000_000_000_000
    assert univ4_evt["amount1"] == 749_069_653_071_770_071


def _start_offline_local_anvil(*, hardfork: str = "osaka") -> tuple[subprocess.Popen[bytes], str]:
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
            hardfork,
            "--chain-id",
            "1",
            "--base-fee",
            "100000000",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    return proc, rpc_url


def _deploy_test_contract(
    w3: Web3,
    deployer: Any,
    artifacts_dir: Path,
    rel: str,
    *ctor_args: Any,
) -> Any:
    data = json.loads((artifacts_dir / rel).read_text(encoding="utf-8"))
    factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
    tx = factory.constructor(*ctor_args).build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(deployer.address),
            "gas": 8_000_000,
            "gasPrice": max(w3.eth.gas_price or 0, 1_000_000_000),
        }
    )
    signed = deployer.sign_transaction(tx)
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
    )
    assert rcpt["status"] == 1
    return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])


def _send_test_call(w3: Web3, deployer: Any, fn_call: Any, *, value: int = 0) -> None:
    tx = fn_call.build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(deployer.address),
            "gas": 3_000_000,
            "gasPrice": max(w3.eth.gas_price or 0, 1_000_000_000),
            "value": value,
        }
    )
    signed = deployer.sign_transaction(tx)
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
    )
    assert rcpt["status"] == 1


@pytest.mark.skipif(
    not _has_local_anvil_and_atomic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor artifacts",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_ekubo_e2e() -> None:
    """Exercise all 4 PBS bundle scenarios for `atomic_ekubo` offline on loopback Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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

        mock_reth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        mock_mp = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            mock_reth.address,
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(50 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )
        _send_test_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 50 * 10**18))
        _send_test_call(w3, deployer, mock_mp.functions.setRewardBalance(10**16))

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_ekubo",
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
            minipools=(mock_mp.address.lower(),),
            eth_swap_in_wei=20_970_089_299_116_378,
            bribe_wei=100_000_000_000_000,
        )
        assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report["executor"] == "atomic_ekubo"
        assert report["hardfork"] == "osaka"
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is True
        assert report["synthetic_backrun_collateral_wei"] == "0"
        assert report["summary"]["all_invariants_passed"] is True
        assert report["summary"]["zero_inventory_atomic_start"] is True
        assert report["summary"]["zero_wei_atomic_residual"] is True
        assert report["summary"]["negative_control_c_blocked"] is True

        s1 = report["scenarios"]["admitted_pbs_bundle"]
        assert s1["path"] == "executeAtomicBurnEkubo"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["execution"]["status"] == 1
        assert s1["execution"]["executor_eth_before_wei"] == "0"
        assert s1["execution"]["executor_reth_before_wei"] == "0"
        assert s1["execution"]["executor_reth_after_wei"] == "0"
        assert s1["execution"]["coinbase_residual_wei"] == "0"
        assert s1["execution"]["zero_wei_atomic_residual"] is True
        assert s1["execution"]["ekubo_swap_event_verified"] is True
        assert s1["execution"]["tokens_burned_event_verified"] is True
        assert s1["simulation_payloads"]["eth_callBundle"]["raw_txs_redacted"] is True
        assert s1["simulation_payloads"]["mev_simBundle"]["raw_txs_redacted"] is True

        s2 = report["scenarios"]["negative_control_a_bid_explosion"]
        assert s2["validation"]["admitted"] is False
        assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
        assert s2["executed_on_fork"] is False
        assert s2["state_block_unchanged"] is True

        s3 = report["scenarios"]["negative_control_b_zero_revert"]
        assert s3["fault_injected"] == "impossible_min_net_eth_after_bribe"
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert s3["execution"]["executor_reth_unchanged"] is True
        assert s3["execution"]["executor_eth_unchanged"] is True
        assert s3["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        s4 = report["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False
        assert s4["blocked_before_simulation"] is True
        assert s4["state_block_unchanged"] is True

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


@pytest.mark.skipif(
    not _has_local_anvil_and_atomic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor artifacts",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_univ4_e2e() -> None:
    """Exercise all 4 PBS bundle scenarios for `atomic_univ4` offline on loopback Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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

        mock_reth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        v4_manager = _deploy_test_contract(
            w3, deployer, artifacts_dir, "PoolManager.sol/PoolManager.json", deployer.address
        )
        v4_helper = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )

        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send_test_call(
            w3,
            deployer,
            v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000),
        )
        _send_test_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send_test_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            ),
        )

        # Case 1: Synthetic backrun collateral explicitly labeled `real_state_only: False`.
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 1_000_000_000_000_000_000
        report_syn = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_univ4",
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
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
        )
        assert report_syn["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report_syn["executor"] == "atomic_univ4"
        assert report_syn["hardfork"] == "osaka"
        assert report_syn["shadow_only"] is True
        assert report_syn["execution_eligible"] is False
        assert report_syn["release_permitted"] is False
        assert report_syn["real_state_only"] is False
        assert report_syn["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report_syn["fork_provenance"]["real_state_only"] is False
        assert report_syn["summary"]["all_invariants_passed"] is True
        assert report_syn["summary"]["zero_inventory_atomic_start"] is True
        assert report_syn["summary"]["zero_wei_atomic_residual"] is True
        assert report_syn["summary"]["negative_control_c_blocked"] is True

        s1 = report_syn["scenarios"]["admitted_pbs_bundle"]
        assert s1["path"] == "executeAtomicBurnUniV4"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["execution"]["status"] == 1
        assert s1["execution"]["executor_eth_before_wei"] == "0"
        assert s1["execution"]["executor_reth_before_wei"] == "0"
        assert s1["execution"]["executor_reth_after_wei"] == "0"
        assert s1["execution"]["coinbase_residual_wei"] == "0"
        assert s1["execution"]["zero_wei_atomic_residual"] is True
        assert s1["execution"]["univ4_swap_event_verified"] is True
        assert s1["execution"]["tokens_burned_event_verified"] is True
        assert s1["execution"]["univ4_pool_id"] == derive_univ4_pool_id(
            reth_address=mock_reth.address,
            fee=20_500,
            tick_spacing=205,
        )

        s3 = report_syn["scenarios"]["negative_control_b_zero_revert"]
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        s4 = report_syn["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False
        assert s4["state_block_unchanged"] is True

        _assert_no_floats(report_syn)
        body_syn = {k: v for k, v in report_syn.items() if k != "report_sha256"}
        assert report_syn["report_sha256"] == sha256_hex(canonical_json(body_syn))

        # Case 2: Pure real-state (no synthetic funding) + exact-output UniV4 swap.
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(50 * 10**18)]
        )
        report_real = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_univ4",
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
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
        )
        assert report_real["real_state_only"] is True
        assert report_real["synthetic_backrun_collateral_wei"] == "0"
        assert report_real["summary"]["all_invariants_passed"] is True
        assert (
            report_real["scenarios"]["admitted_pbs_bundle"]["execution"]["reth_burned_wei"]
            == "250000000000000000"
        )
        _assert_no_floats(report_real)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Nested Ekubo+UniV4 split executor (`atomic_split_ekubo_univ4`)
# ---------------------------------------------------------------------------

# Wave 13 block 26,688,871 split proof shape (0.8167 rETH Ekubo + 4.1836 rETH UniV4).
_SPLIT_NEXT_BASE_FEE = 339_053_515
_SPLIT_MAX_FEE = (_SPLIT_NEXT_BASE_FEE * 11_250) // 10_000
_SPLIT_GROSS = 71_185_156_512_839_557
_SPLIT_ETH_OWED = 5_829_000_000_000_000_000
_SPLIT_ETH_REDEEMED = _SPLIT_ETH_OWED + _SPLIT_GROSS
_SPLIT_EKUBO_RETH = 816_700_000_000_000_000
_SPLIT_UNIV4_RETH = 4_183_600_000_000_000_000
_SPLIT_BRIBE = 10_000_000_000_000_000
_SPLIT_GAS_USED = 254_806
_SPLIT_TX_GAS_FEE = _SPLIT_GAS_USED * _SPLIT_NEXT_BASE_FEE

_SPLIT_FN_SIGNATURE = (
    "executeAtomicBurnEkuboUniV4Split((uint64,bytes32,uint96,int128,uint32,"
    "(address,address,uint24,int24,address),int256,uint160,uint256,uint256,uint256,address[]))"
)
_SPLIT_TUPLE_TYPE = (
    "(uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),"
    "int256,uint160,uint256,uint256,uint256,address[])"
)
_SPLIT_FN_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "executeAtomicBurnEkuboUniV4Split",
        "stateMutability": "nonpayable",
        "inputs": [
            {
                "name": "params",
                "type": "tuple",
                "components": [
                    {"name": "deadline", "type": "uint64"},
                    {"name": "ekuboPoolConfig", "type": "bytes32"},
                    {"name": "ekuboSqrtRatioLimit", "type": "uint96"},
                    {"name": "ekuboSwapAmount", "type": "int128"},
                    {"name": "ekuboSkipAhead", "type": "uint32"},
                    {
                        "name": "uniV4PoolKey",
                        "type": "tuple",
                        "components": [
                            {"name": "currency0", "type": "address"},
                            {"name": "currency1", "type": "address"},
                            {"name": "fee", "type": "uint24"},
                            {"name": "tickSpacing", "type": "int24"},
                            {"name": "hooks", "type": "address"},
                        ],
                    },
                    {"name": "uniV4AmountSpecified", "type": "int256"},
                    {"name": "uniV4SqrtPriceLimitX96", "type": "uint160"},
                    {"name": "minTotalRethOut", "type": "uint256"},
                    {"name": "bribeWei", "type": "uint256"},
                    {"name": "minNetEthAfterBribe", "type": "uint256"},
                    {"name": "minipools", "type": "address[]"},
                ],
            }
        ],
        "outputs": [
            {"name": "rethBurned", "type": "uint256"},
            {"name": "ethOwed", "type": "uint256"},
            {"name": "ethRedeemed", "type": "uint256"},
            {"name": "netEthProfit", "type": "uint256"},
        ],
    }
]


def _split_envelope(**overrides: Any) -> PbsBundleEnvelope:
    params: dict[str, Any] = {
        "executor_mode": "atomic_split_ekubo_univ4",
        "target_block": 26_688_872,
        "state_block_number": 26_688_871,
        "expected_gross_wei": _SPLIT_GROSS,
        "expected_bribe_wei": _SPLIT_BRIBE,
        "max_fee_per_gas_wei": _SPLIT_MAX_FEE,
    }
    params.update(overrides)
    return _sample_envelope(**params)


def _split_sim_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "status": 1,
        "reverting": False,
        "coinbase_diff_wei": _SPLIT_BRIBE,
        "gas_used": _SPLIT_GAS_USED,
        "eth_received_wei": _SPLIT_GROSS,
        "bribe_wei": _SPLIT_BRIBE,
        "tx_gas_fee_wei": _SPLIT_TX_GAS_FEE,
        "tx_hash": _SYNTHETIC_HASH_2,
        "executor_eth_before_wei": 0,
        "executor_reth_before_wei": 0,
        "executor_eth_after_wei": _SPLIT_GROSS - _SPLIT_BRIBE,
        "executor_reth_after_wei": 0,
        "eth_redeemed_wei": _SPLIT_ETH_REDEEMED,
        "eth_owed_wei": _SPLIT_ETH_OWED,
        "gross_profit_wei": _SPLIT_GROSS,
        "tokens_burned_event_count": 1,
        "ekubo_reth_swapped_wei": _SPLIT_EKUBO_RETH,
        "univ4_reth_swapped_wei": _SPLIT_UNIV4_RETH,
        "ekubo_swap_event_verified": True,
        "univ4_swap_event_verified": True,
        "single_burn_verified": True,
    }
    fields.update(overrides)
    return fields


def _reconcile_split(**overrides: Any) -> tuple[str, ...]:
    verdict = reconcile_bundle_simulation(
        _split_envelope(),
        BundleSimulationResult(**_split_sim_fields(**overrides)),
        policy=PbsBundlePolicy(),
        executor_mode="atomic_split_ekubo_univ4",
    )
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False
    return verdict.rejection_reasons


def test_atomic_split_executor_mode_constants_and_envelope_validation() -> None:
    """Split mode is atomic, keeps prior modes intact, and is gated pre-simulation."""
    assert SPLIT_EXECUTOR_MODE == "atomic_split_ekubo_univ4"
    assert SPLIT_EXECUTOR_MODE in ALLOWED_EXECUTOR_MODES
    assert SPLIT_EXECUTOR_MODE in ATOMIC_EXECUTOR_MODES
    assert {"inventory", "atomic_ekubo", "atomic_univ4"}.issubset(ALLOWED_EXECUTOR_MODES)
    assert "inventory" not in ATOMIC_EXECUTOR_MODES

    policy = PbsBundlePolicy()
    env = _split_envelope()
    assert env.executor_mode == "atomic_split_ekubo_univ4"
    ok = validate_pbs_bundle_envelope(
        env,
        _SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_ekubo_univ4",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert ok.admitted is True
    assert ok.rejection_reasons == ()
    assert ok.max_allowed_bribe_wei == DEFAULT_MAX_BRIBE_WEI

    # Zero-inventory start is enforced before simulation.
    nonzero = validate_pbs_bundle_envelope(
        env,
        _SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_ekubo_univ4",
        executor_eth_before_wei=1,
        executor_reth_before_wei=1,
    )
    assert nonzero.admitted is False
    assert {"non_zero_atomic_eth_inventory", "non_zero_atomic_reth_inventory"}.issubset(
        set(nonzero.rejection_reasons)
    )

    # Neg A: 10x fee-cap bid explosion guard.
    exploded = validate_pbs_bundle_envelope(
        _split_envelope(max_fee_per_gas_wei=10 * _SPLIT_NEXT_BASE_FEE),
        _SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_ekubo_univ4",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert exploded.admitted is False
    assert "fee_cap_exceeds_multiplier" in exploded.rejection_reasons

    # Neg C: excess bribe cap guard.
    over_cap = validate_pbs_bundle_envelope(
        _split_envelope(expected_bribe_wei=policy.max_bribe_wei + 1),
        _SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_ekubo_univ4",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert over_cap.admitted is False
    assert "bribe_exceeds_cap" in over_cap.rejection_reasons

    # Mode mismatch between envelope and caller fails closed both ways.
    mismatch = validate_pbs_bundle_envelope(
        env, _SPLIT_NEXT_BASE_FEE, policy, executor_mode="atomic_univ4"
    )
    assert "executor_mode_mismatch" in mismatch.rejection_reasons
    mismatch_rev = validate_pbs_bundle_envelope(
        _sample_envelope(executor_mode="atomic_ekubo"),
        _SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_ekubo_univ4",
    )
    assert "executor_mode_mismatch" in mismatch_rev.rejection_reasons

    # Authority invariants are structurally immutable.
    with pytest.raises(ValueError, match="shadow_only"):
        _split_envelope(shadow_only=False)
    with pytest.raises(ValueError, match="execution_eligible"):
        _split_envelope(execution_eligible=True)


def test_atomic_split_reconciliation_admitted_and_fail_closed_violations() -> None:
    """Split reconciliation admits a clean single-burn run and rejects every violation."""
    sim = parse_bundle_simulation_result(json.dumps(_split_sim_fields()))
    assert sim.tokens_burned_event_count == 1
    assert sim.single_burn_verified is True
    assert sim.ekubo_swap_event_verified is True
    assert sim.univ4_swap_event_verified is True
    assert sim.ekubo_reth_swapped_wei == _SPLIT_EKUBO_RETH
    assert sim.univ4_reth_swapped_wei == _SPLIT_UNIV4_RETH

    verdict = reconcile_bundle_simulation(
        _split_envelope(),
        sim,
        policy=PbsBundlePolicy(),
        executor_mode="atomic_split_ekubo_univ4",
    )
    assert verdict.admitted is True
    assert verdict.rejection_reasons == ()
    assert verdict.coinbase_residual_wei == 0
    expected_net = _SPLIT_GROSS - _SPLIT_BRIBE - _SPLIT_TX_GAS_FEE
    assert verdict.net_profit_wei == expected_net
    assert expected_net > 0
    # Envelope mode alone (no explicit executor_mode) is honored too.
    assert reconcile_bundle_simulation(_split_envelope(), sim).admitted is True
    # Optional split fields may be omitted entirely (generic atomic checks still apply).
    minimal = {
        k: v
        for k, v in _split_sim_fields().items()
        if k
        not in {
            "tokens_burned_event_count",
            "ekubo_reth_swapped_wei",
            "univ4_reth_swapped_wei",
            "ekubo_swap_event_verified",
            "univ4_swap_event_verified",
            "single_burn_verified",
        }
    }
    assert reconcile_bundle_simulation(
        _split_envelope(), parse_bundle_simulation_result(minimal)
    ).admitted

    # Single-burn violations.
    assert "split_multiple_burns_detected" in _reconcile_split(tokens_burned_event_count=2)
    assert "split_burn_event_missing" in _reconcile_split(tokens_burned_event_count=0)
    assert "split_single_burn_unverified" in _reconcile_split(single_burn_verified=False)

    # Dual-venue Swap event violations.
    assert "split_ekubo_swap_event_unverified" in _reconcile_split(ekubo_swap_event_verified=False)
    assert "split_univ4_swap_event_unverified" in _reconcile_split(univ4_swap_event_verified=False)
    assert "split_swap_event_flags_incomplete" in _reconcile_split(univ4_swap_event_verified=None)
    assert "split_ekubo_leg_empty" in _reconcile_split(ekubo_reth_swapped_wei=0)
    assert "split_univ4_leg_empty" in _reconcile_split(univ4_reth_swapped_wei=0)

    # Non-zero residuals and inventory.
    reth_residual = _reconcile_split(executor_reth_after_wei=1)
    assert {"non_zero_atomic_reth_residual", "split_non_zero_reth_residual"}.issubset(reth_residual)
    inv_start = _reconcile_split(executor_eth_before_wei=1)
    assert {"non_zero_atomic_eth_inventory", "split_non_zero_inventory_start"}.issubset(inv_start)
    reth_start = _reconcile_split(executor_reth_before_wei=1)
    assert {"non_zero_atomic_reth_inventory", "split_non_zero_inventory_start"}.issubset(reth_start)
    assert "coinbase_diff_mismatch" in _reconcile_split(coinbase_diff_wei=_SPLIT_BRIBE + 1)
    assert "atomic_executor_eth_residual" in _reconcile_split(
        executor_eth_after_wei=_SPLIT_GROSS - _SPLIT_BRIBE + 1
    )

    # Revert: zero-revert gate rejects with tx_reverted; split event checks are skipped.
    reverted = _reconcile_split(
        status=0,
        reverting=True,
        coinbase_diff_wei=0,
        eth_received_wei=0,
        bribe_wei=0,
        executor_eth_after_wei=0,
        eth_redeemed_wei=0,
        eth_owed_wei=0,
        gross_profit_wei=0,
        tokens_burned_event_count=0,
        ekubo_reth_swapped_wei=0,
        univ4_reth_swapped_wei=0,
        ekubo_swap_event_verified=False,
        univ4_swap_event_verified=False,
        single_burn_verified=False,
    )
    assert "tx_reverted" in reverted
    assert "bundle_reverting" in reverted
    assert not any(reason.startswith("split_") for reason in reverted)

    # Excess bribe: post-simulation cap & share guards.
    v_over = reconcile_bundle_simulation(
        _split_envelope(),
        BundleSimulationResult(**_split_sim_fields()),
        policy=PbsBundlePolicy(max_bribe_wei=_SPLIT_BRIBE - 1),
        executor_mode="atomic_split_ekubo_univ4",
    )
    assert v_over.admitted is False
    assert "bribe_exceeds_cap" in v_over.rejection_reasons
    excess_cap = DEFAULT_MAX_BRIBE_WEI + 1
    excess = _reconcile_split(
        bribe_wei=excess_cap,
        coinbase_diff_wei=excess_cap,
        executor_eth_after_wei=_SPLIT_GROSS - excess_cap,
    )
    assert "bribe_exceeds_cap" in excess
    assert "bribe_mismatch" in excess

    # Split-only fields leaking into another atomic mode fail closed.
    ekubo_leak = reconcile_bundle_simulation(
        _split_envelope(executor_mode="atomic_ekubo"),
        BundleSimulationResult(**_split_sim_fields()),
        policy=PbsBundlePolicy(),
        executor_mode="atomic_ekubo",
    )
    assert "split_fields_unexpected" in ekubo_leak.rejection_reasons

    # Strict typing: bool counts, int flags, and float literals are rejected.
    with pytest.raises(TypeError, match="tokens_burned_event_count"):
        BundleSimulationResult(**_split_sim_fields(tokens_burned_event_count=True))
    with pytest.raises(TypeError, match="ekubo_swap_event_verified"):
        BundleSimulationResult(**_split_sim_fields(ekubo_swap_event_verified=1))
    with pytest.raises(TypeError, match="single_burn_verified"):
        BundleSimulationResult(**_split_sim_fields(single_burn_verified="yes"))
    with pytest.raises(ValueError, match="univ4_reth_swapped_wei"):
        BundleSimulationResult(**_split_sim_fields(univ4_reth_swapped_wei=-1))
    float_json = json.dumps(_split_sim_fields()).replace(
        f'"ekubo_reth_swapped_wei": {_SPLIT_EKUBO_RETH}', '"ekubo_reth_swapped_wei": 1.5'
    )
    with pytest.raises(ValueError):
        parse_bundle_simulation_result(float_json)
    with pytest.raises(ValueError, match="unknown simulation result keys"):
        parse_bundle_simulation_result({**_split_sim_fields(), "burn_count": 1})


def test_atomic_split_calldata_encoding_matches_canonical_abi() -> None:
    """`_build_atomic_contract_fn` encodes `EkuboUniV4SplitParams` exactly per Solidity ABI."""
    parser = build_arg_parser()
    split_args = parser.parse_args(["--executor", "atomic_split_ekubo_univ4", "--out", "s.json"])
    pool_config_bytes = parse_pool_config(split_args.pool_config)
    sqrt_ratio_limit = parse_sqrt_ratio_limit(split_args.sqrt_ratio_limit)
    univ4_sqrt_limit = parse_sqrt_price_limit_x96(split_args.univ4_sqrt_price_limit_x96)
    executor_cs = Web3.to_checksum_address("0x" + "33" * 20)
    reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
    minipool_cs = Web3.to_checksum_address("0x3c1441be074932d187f6691bc196232d11b1f764")
    w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
    contract = w3.eth.contract(address=executor_cs, abi=_SPLIT_FN_ABI)

    fn = _build_atomic_contract_fn(
        contract,
        executor_mode="atomic_split_ekubo_univ4",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=split_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=split_args.univ4_fee,
        univ4_tick_spacing=split_args.univ4_tick_spacing,
        univ4_amount_specified=split_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
    )
    calldata = _encode_calldata(fn)
    zero = "0x" + "00" * 20
    expected_args = encode(
        [_SPLIT_TUPLE_TYPE],
        [
            (
                1_760_000_600,
                pool_config_bytes,
                sqrt_ratio_limit,
                950_000_000_000_000_000,
                0,
                (zero, reth_cs, 20_500, 205, zero),
                4_183_600_000_000_000_000,
                univ4_sqrt_limit,
                1,
                _SPLIT_BRIBE,
                1,
                [minipool_cs],
            )
        ],
    )
    selector = keccak(_SPLIT_FN_SIGNATURE.encode("ascii"))[:4]
    assert calldata == "0x" + (selector + expected_args).hex()

    # Impossible minNetEthAfterBribe (Neg B) changes ONLY the minNetEthAfterBribe word.
    neg_b_fn = _build_atomic_contract_fn(
        contract,
        executor_mode="atomic_split_ekubo_univ4",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=_SPLIT_GROSS + 10**18,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=split_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=split_args.univ4_fee,
        univ4_tick_spacing=split_args.univ4_tick_spacing,
        univ4_amount_specified=split_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
    )
    neg_b_bytes = bytes.fromhex(_encode_calldata(neg_b_fn)[2:])
    base_bytes = bytes.fromhex(calldata[2:])
    assert len(neg_b_bytes) == len(base_bytes)
    diff_words = {
        (idx - 4) // 32 for idx in range(4, len(base_bytes)) if base_bytes[idx] != neg_b_bytes[idx]
    }
    assert len(diff_words) == 1

    # Selector must match the compiled artifact whenever it is available locally.
    artifacts_dir = Path("contracts/out")
    try:
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir, require_split=True)
    except FileNotFoundError:
        return
    artifact_contract = w3.eth.contract(address=executor_cs, abi=abi)
    artifact_fn = _build_atomic_contract_fn(
        artifact_contract,
        executor_mode="atomic_split_ekubo_univ4",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=split_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=split_args.univ4_fee,
        univ4_tick_spacing=split_args.univ4_tick_spacing,
        univ4_amount_specified=split_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
    )
    assert _encode_calldata(artifact_fn) == calldata


def test_atomic_split_cli_defaults_flags_and_pre_anvil_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Split CLI defaults, explicit flag overrides, and fail-closed validation before Anvil."""
    parser = build_arg_parser()
    args = parser.parse_args(["--executor", "atomic_split_ekubo_univ4", "--out", "split.json"])
    assert args.executor == "atomic_split_ekubo_univ4"
    assert args.hardfork is None
    assert resolve_hardfork(args.executor, args.hardfork) == "osaka"
    assert args.fork_block == 26_688_871
    assert args.minipools == ""
    assert args.eth_swap_in_wei == 950_000_000_000_000_000
    assert args.univ4_fee == 20_500
    assert args.univ4_tick_spacing == 205
    assert args.univ4_amount_specified == 4_183_600_000_000_000_000
    assert args.univ4_sqrt_price_limit_x96 == "4295128740"
    assert args.fund_reth_collateral_wei == 6_000_000_000_000_000_000
    assert args.bribe_wei == 10_000_000_000_000_000
    assert args.min_net_eth_wei == 1
    assert args.min_reth_out_wei == 1

    # Default bribe fits under the 0.05 ETH cap AND the 95% share cap of ~0.07118 ETH gross,
    # leaving strictly positive net ETH profit after the measured split tx gas fee.
    defaults = resolve_executor_defaults("atomic_split_ekubo_univ4")
    assert defaults["hardfork"] == "osaka"
    assert defaults["max_bribe_share_bps"] == DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS
    bribe = int(defaults["bribe_wei"])
    assert 0 < bribe <= DEFAULT_MAX_BRIBE_WEI
    assert bribe * 10_000 <= _SPLIT_GROSS * DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS
    assert _SPLIT_GROSS - bribe - _SPLIT_TX_GAS_FEE > 60_000_000_000_000_000

    # Explicit overrides win over executor defaults (including explicit zeros).
    explicit = parser.parse_args(
        [
            "--executor",
            "atomic_split_ekubo_univ4",
            "--hardfork",
            "prague",
            "--fork-block",
            "26700000",
            "--eth-swap-in-wei",
            "500000000000000000",
            "--univ4-amount-specified",
            "-871200000000000000",
            "--fund-reth-collateral-wei",
            "0",
            "--bribe-wei",
            "0",
            "--out",
            "split.json",
        ]
    )
    assert explicit.hardfork == "prague"
    assert explicit.fork_block == 26_700_000
    assert explicit.eth_swap_in_wei == 500_000_000_000_000_000
    assert explicit.univ4_amount_specified == -871_200_000_000_000_000
    assert explicit.fund_reth_collateral_wei == 0
    assert explicit.bribe_wei == 0

    # Backward compatibility: prior executors keep their exact defaults.
    inv = parser.parse_args(["--out", "inv.json"])
    assert inv.fund_reth_collateral_wei == 0
    assert inv.eth_swap_in_wei == 20_970_089_299_116_378
    assert inv.univ4_amount_specified == -871_200_000_000_000_000
    ek = parser.parse_args(["--executor", "atomic_ekubo", "--out", "e.json"])
    assert ek.eth_swap_in_wei == 20_970_089_299_116_378
    assert ek.fund_reth_collateral_wei == 0
    u4 = parser.parse_args(["--executor", "atomic_univ4", "--out", "u.json"])
    assert u4.univ4_amount_specified == -871_200_000_000_000_000
    assert u4.fund_reth_collateral_wei == 0
    assert validate_drill_params(executor="atomic_univ4")["univ4_amount_specified"] == (
        -871_200_000_000_000_000
    )
    assert validate_drill_params(executor="atomic_ekubo")["eth_swap_in_wei"] == (
        20_970_089_299_116_378
    )
    assert validate_drill_params(executor="inventory")["fund_reth_collateral_wei"] == 0

    validated = validate_drill_params(executor="atomic_split_ekubo_univ4")
    assert validated["executor"] == "atomic_split_ekubo_univ4"
    assert validated["hardfork"] == "osaka"
    assert validated["fork_block"] == 26_688_871
    assert validated["minipools"] == ()
    assert validated["eth_swap_in_wei"] == 950_000_000_000_000_000
    assert validated["univ4_amount_specified"] == 4_183_600_000_000_000_000
    assert validated["fund_reth_collateral_wei"] == 6_000_000_000_000_000_000
    assert validated["bribe_wei"] == 10_000_000_000_000_000
    assert len(validated["pool_config"]) == 32
    assert validated["sqrt_ratio_limit"] > 0
    assert validated["univ4_sqrt_price_limit_x96"] == 4_295_128_740
    assert validated["policy"].max_bribe_wei == DEFAULT_MAX_BRIBE_WEI

    # CRITICAL: invalid split args raise BEFORE checking for local `anvil` / `docker`.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    out = tmp_path / "split.json"
    split = "atomic_split_ekubo_univ4"
    with pytest.raises(ValueError, match="eth_swap_in_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, eth_swap_in_wei=0)
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, univ4_amount_specified=0)
    with pytest.raises(ValueError, match="univ4_tick_spacing"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, univ4_tick_spacing=0)
    with pytest.raises(ValueError, match="extension address"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, pool_config="0x" + "11" * 32)
    with pytest.raises(ValueError, match="fund_reth_collateral_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, fund_reth_collateral_wei=-1)
    with pytest.raises(ValueError, match="min_net_eth_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, min_net_eth_wei=0)
    with pytest.raises(ValueError, match="bribe_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, bribe_wei=-1)
    with pytest.raises(ValueError, match="rpc-budget-db"):
        run_pbs_bundle_fork_drill(out_path=out, executor=split, probe_builders=True)
    with pytest.raises(RuntimeError, match="anvil"):
        resolve_anvil_backend("local", which_fn=lambda _name: None)
    assert not out.exists()


def test_extract_all_tokens_burned_events_counts_every_burn_and_report_gates_split() -> None:
    """Multi-burn logs are counted, and split report gating requires exactly one burn."""
    burner = "0x" + "44" * 20
    topic_burner = "0x" + ("0" * 24) + burner[2:]

    def _burn_log(reth: int, eth: int) -> dict[str, Any]:
        return {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
            "data": "0x" + encode(["uint256"] * 3, [reth, eth, 1_760_000_000]).hex(),
        }

    other_burner_log = {
        **_burn_log(1, 1),
        "topics": [TOKENS_BURNED_TOPIC0, "0x" + ("0" * 24) + "55" * 20],
    }
    logs = [_burn_log(5, 6), other_burner_log, _burn_log(7, 8)]
    events = extract_all_tokens_burned_events(
        logs, expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS, expected_burner=burner
    )
    assert [e["reth_amount_wei"] for e in events] == [5, 7]
    first = extract_tokens_burned_event(
        logs, expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS, expected_burner=burner
    )
    assert first is not None and first["eth_amount_wei"] == 6
    assert (
        extract_all_tokens_burned_events(
            [], expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS, expected_burner=burner
        )
        == []
    )
    with pytest.raises(ValueError, match="TokensBurned data length"):
        extract_all_tokens_burned_events(
            [{**_burn_log(1, 1), "data": "0x" + "00" * 64}],
            expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            expected_burner=burner,
        )

    def _split_execution(**overrides: Any) -> dict[str, Any]:
        execution: dict[str, Any] = {
            "status": 1,
            "coinbase_residual_wei": "0",
            "zero_wei_coinbase_residual": True,
            "zero_inventory_start": True,
            "zero_reth_residual": True,
            "zero_wei_atomic_residual": True,
            "zero_wei_residual": True,
            "tokens_burned_event_verified": True,
            "swap_event_verified": True,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "ekubo_swap_event_verified": True,
            "univ4_swap_event_verified": True,
        }
        execution.update(overrides)
        return execution

    def _report(execution: dict[str, Any], collateral: int) -> dict[str, Any]:
        return assemble_drill_report(
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            fork_block_number=26_688_871,
            fork_block_hash=_SYNTHETIC_HASH_1,
            fork_block_timestamp=1_760_000_000,
            fork_base_fee_wei=_SPLIT_NEXT_BASE_FEE,
            state_block_number=26_688_880,
            target_block=26_688_881,
            next_base_fee_wei=_SPLIT_NEXT_BASE_FEE,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            reth_code_sha256="ab" * 32,
            reth_donor=None,
            executor_address=burner,
            minipools=(),
            reth_burn_wei=0,
            bribe_wei=_SPLIT_BRIBE,
            policy=PbsBundlePolicy(),
            admitted_scenario={
                "pre_sim_validation": {"admitted": True, "rejection_reasons": []},
                "simulation_verdict": {"admitted": True, "rejection_reasons": []},
                "execution": execution,
            },
            negative_control_a={
                "validation": {
                    "admitted": False,
                    "rejection_reasons": ["fee_cap_exceeds_multiplier"],
                },
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            negative_control_b={
                "execution": {
                    "status": 0,
                    "coinbase_diff_wei": "0",
                    "executor_reth_unchanged": True,
                    "executor_eth_unchanged": True,
                },
                "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
            },
            negative_control_c={
                "validation": {"admitted": False, "rejection_reasons": ["bribe_exceeds_cap"]},
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            executor="atomic_split_ekubo_univ4",
            hardfork="osaka",
            synthetic_backrun_collateral_wei=collateral,
            atomic_inputs={"eth_swap_in_wei": "950000000000000000"},
            redacted_raw_txs=(_SYNTHETIC_TX_1,),
            retrieved_at="2026-12-24T00:00:00+00:00",
        )

    ok = _report(_split_execution(), 6_000_000_000_000_000_000)
    assert ok["executor"] == "atomic_split_ekubo_univ4"
    assert ok["schema"] == "oasis.pbs-bundle-fork-drill.v1"
    assert ok["shadow_only"] is True
    assert ok["execution_eligible"] is False
    assert ok["release_permitted"] is False
    assert ok["real_state_only"] is False
    assert ok["synthetic_backrun_collateral_wei"] == "6000000000000000000"
    assert ok["fork_provenance"]["real_state_only"] is False
    assert ok["drill_inputs"]["fund_reth_collateral_wei"] == "6000000000000000000"
    assert ok["summary"]["all_invariants_passed"] is True
    assert ok["summary"]["single_burn_verified"] is True
    assert ok["summary"]["dual_venue_swap_events_verified"] is True
    assert ok["summary"]["negative_control_c_blocked"] is True
    _assert_no_floats(ok)

    real = _report(_split_execution(), 0)
    assert real["real_state_only"] is True

    for bad in (
        {"tokens_burned_event_count": 2},
        {"tokens_burned_event_count": 0},
        {"single_burn_verified": False},
        {"ekubo_swap_event_verified": False},
        {"univ4_swap_event_verified": False},
        {"zero_wei_residual": False},
    ):
        bad_report = _report(_split_execution(**bad), 0)
        assert bad_report["summary"]["admitted_scenario_passed"] is False, bad
        assert bad_report["summary"]["all_invariants_passed"] is False, bad


@pytest.mark.skipif(
    not _has_local_anvil_and_atomic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor artifacts",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_split_e2e() -> None:
    """Exercise all 4 PBS scenarios for nested split offline on loopback Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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
        mock_reth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        v4_manager = _deploy_test_contract(
            w3, deployer, artifacts_dir, "PoolManager.sol/PoolManager.json", deployer.address
        )
        v4_helper = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )
        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send_test_call(
            w3,
            deployer,
            v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000),
        )
        _send_test_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 50 * 10**18))
        _send_test_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send_test_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            ),
        )
        # rETH holds 1 wei; synthetic loopback collateral must be labeled non-real-state.
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 2_000_000_000_000_000_000
        split_bribe = 1_000_000_000_000_000

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_split_ekubo_univ4",
            artifacts_dir=artifacts_dir,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            minipools=(),
            eth_swap_in_wei=20_970_089_299_116_378,
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-871_200_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=split_bribe,
        )
        assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report["executor"] == "atomic_split_ekubo_univ4"
        assert report["hardfork"] == "osaka"
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is False
        assert report["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        summary = report["summary"]
        assert summary["all_invariants_passed"] is True
        assert summary["zero_inventory_atomic_start"] is True
        assert summary["zero_wei_atomic_residual"] is True
        assert summary["single_burn_verified"] is True
        assert summary["dual_venue_swap_events_verified"] is True
        assert summary["negative_control_c_blocked"] is True
        assert report["drill_inputs"]["eth_swap_in_wei"] == "20970089299116378"
        assert report["drill_inputs"]["univ4_amount_specified"] == "-871200000000000000"

        s1 = report["scenarios"]["admitted_pbs_bundle"]
        ex = s1["execution"]
        assert s1["path"] == "executeAtomicBurnEkuboUniV4Split"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["simulation_verdict"]["rejection_reasons"] == []
        assert ex["status"] == 1
        assert ex["max_priority_fee_per_gas_wei"] == "0"
        assert ex["executor_eth_before_wei"] == "0"
        assert ex["executor_reth_before_wei"] == "0"
        assert ex["executor_reth_after_wei"] == "0"
        assert ex["coinbase_residual_wei"] == "0"
        assert ex["bribe_paid_wei"] == str(split_bribe)
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["zero_wei_atomic_residual"] is True
        assert ex["log_eth_residual_wei"] == "0"
        assert ex["log_reth_residual_wei"] == "0"
        assert int(ex["ekubo_reth_swapped_wei"]) > 0
        assert int(ex["univ4_reth_swapped_wei"]) > 0
        assert int(ex["reth_burned_wei"]) == int(ex["ekubo_reth_swapped_wei"]) + int(
            ex["univ4_reth_swapped_wei"]
        )
        assert int(ex["eth_owed_wei"]) == int(ex["ekubo_eth_owed_wei"]) + int(
            ex["univ4_eth_owed_wei"]
        )
        assert int(ex["gross_profit_wei"]) > split_bribe
        for proto in ("eth_callBundle", "mev_simBundle"):
            payload = s1["simulation_payloads"][proto]
            assert payload["raw_txs_redacted"] is True
            assert len(payload["payload_sha256"]) == 64

        s2 = report["scenarios"]["negative_control_a_bid_explosion"]
        assert s2["validation"]["admitted"] is False
        assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
        assert s2["executed_on_fork"] is False
        assert s2["state_block_unchanged"] is True

        s3 = report["scenarios"]["negative_control_b_zero_revert"]
        assert s3["fault_injected"] == "impossible_min_net_eth_after_bribe"
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert s3["execution"]["executor_reth_unchanged"] is True
        assert s3["execution"]["executor_eth_unchanged"] is True
        assert s3["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        s4 = report["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False
        assert s4["blocked_before_simulation"] is True
        assert s4["state_block_unchanged"] is True

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 3-venue nested Ekubo+UniV4+UniV3 tri-split executor (`atomic_tri_split`)
# ---------------------------------------------------------------------------

# Wave 15 Aleph Osaka Anvil block 26,701,700 20.0 rETH verified proof shape.
_TRI_SPLIT_NEXT_BASE_FEE = 121_289_361
_TRI_SPLIT_MAX_FEE = (_TRI_SPLIT_NEXT_BASE_FEE * 11_250) // 10_000
_TRI_SPLIT_ETH_REDEEMED = 23_568_421_859_200_992_427
_TRI_SPLIT_ETH_OWED = 23_476_853_345_008_147_883
_TRI_SPLIT_GROSS = _TRI_SPLIT_ETH_REDEEMED - _TRI_SPLIT_ETH_OWED
_TRI_SPLIT_EKUBO_RETH = 2_596_041_760_873_495_138
_TRI_SPLIT_UNIV4_RETH = 5_084_749_900_694_520_684
_TRI_SPLIT_UNIV3_RETH = 12_319_208_338_431_984_180
_TRI_SPLIT_UNIV3_WETH_OWED = 14_464_216_787_606_925_099
_TRI_SPLIT_BRIBE = 10_000_000_000_000_000
_TRI_SPLIT_GAS_USED = 406_678
_TRI_SPLIT_TX_GAS_FEE = _TRI_SPLIT_GAS_USED * _TRI_SPLIT_NEXT_BASE_FEE

_TRI_SPLIT_FN_SIGNATURE = (
    "executeAtomicBurnTriSplit((uint64,bytes32,uint96,int128,uint32,"
    "(address,address,uint24,int24,address),int256,uint160,"
    "address,uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
)
_TRI_SPLIT_TUPLE_TYPE = (
    "(uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),"
    "int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[])"
)
_TRI_SPLIT_FN_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "executeAtomicBurnTriSplit",
        "stateMutability": "nonpayable",
        "inputs": [
            {
                "name": "params",
                "type": "tuple",
                "components": [
                    {"name": "deadline", "type": "uint64"},
                    {"name": "ekuboPoolConfig", "type": "bytes32"},
                    {"name": "ekuboSqrtRatioLimit", "type": "uint96"},
                    {"name": "ekuboSwapAmount", "type": "int128"},
                    {"name": "ekuboSkipAhead", "type": "uint32"},
                    {
                        "name": "uniV4PoolKey",
                        "type": "tuple",
                        "components": [
                            {"name": "currency0", "type": "address"},
                            {"name": "currency1", "type": "address"},
                            {"name": "fee", "type": "uint24"},
                            {"name": "tickSpacing", "type": "int24"},
                            {"name": "hooks", "type": "address"},
                        ],
                    },
                    {"name": "uniV4AmountSpecified", "type": "int256"},
                    {"name": "uniV4SqrtPriceLimitX96", "type": "uint160"},
                    {"name": "uniV3Pool", "type": "address"},
                    {"name": "uniV3RethOut", "type": "uint128"},
                    {"name": "uniV3SqrtPriceLimitX96", "type": "uint160"},
                    {"name": "maxUniV3WethIn", "type": "uint256"},
                    {"name": "minTotalRethOut", "type": "uint256"},
                    {"name": "bribeWei", "type": "uint256"},
                    {"name": "minNetEthAfterBribe", "type": "uint256"},
                    {"name": "minipools", "type": "address[]"},
                ],
            }
        ],
        "outputs": [
            {"name": "rethBurned", "type": "uint256"},
            {"name": "ethOwed", "type": "uint256"},
            {"name": "ethRedeemed", "type": "uint256"},
            {"name": "netEthProfit", "type": "uint256"},
        ],
    }
]


def _tri_split_envelope(**overrides: Any) -> PbsBundleEnvelope:
    params: dict[str, Any] = {
        "executor_mode": "atomic_tri_split",
        "target_block": 26_701_701,
        "state_block_number": 26_701_700,
        "expected_gross_wei": _TRI_SPLIT_GROSS,
        "expected_bribe_wei": _TRI_SPLIT_BRIBE,
        "max_fee_per_gas_wei": _TRI_SPLIT_MAX_FEE,
    }
    params.update(overrides)
    return _sample_envelope(**params)


def _tri_split_sim_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "status": 1,
        "reverting": False,
        "coinbase_diff_wei": _TRI_SPLIT_BRIBE,
        "gas_used": _TRI_SPLIT_GAS_USED,
        "eth_received_wei": _TRI_SPLIT_GROSS,
        "bribe_wei": _TRI_SPLIT_BRIBE,
        "tx_gas_fee_wei": _TRI_SPLIT_TX_GAS_FEE,
        "tx_hash": _SYNTHETIC_HASH_2,
        "executor_eth_before_wei": 0,
        "executor_reth_before_wei": 0,
        "executor_eth_after_wei": _TRI_SPLIT_GROSS - _TRI_SPLIT_BRIBE,
        "executor_reth_after_wei": 0,
        "eth_redeemed_wei": _TRI_SPLIT_ETH_REDEEMED,
        "eth_owed_wei": _TRI_SPLIT_ETH_OWED,
        "gross_profit_wei": _TRI_SPLIT_GROSS,
        "tokens_burned_event_count": 1,
        "ekubo_reth_swapped_wei": _TRI_SPLIT_EKUBO_RETH,
        "univ4_reth_swapped_wei": _TRI_SPLIT_UNIV4_RETH,
        "ekubo_swap_event_verified": True,
        "univ4_swap_event_verified": True,
        "single_burn_verified": True,
        "univ3_reth_swapped_wei": _TRI_SPLIT_UNIV3_RETH,
        "univ3_weth_owed_wei": _TRI_SPLIT_UNIV3_WETH_OWED,
        "univ3_swap_event_verified": True,
        "tri_venue_swap_events_verified": True,
    }
    fields.update(overrides)
    return fields


def _reconcile_tri_split(**overrides: Any) -> tuple[str, ...]:
    verdict = reconcile_bundle_simulation(
        _tri_split_envelope(),
        BundleSimulationResult(**_tri_split_sim_fields(**overrides)),
        policy=PbsBundlePolicy(),
        executor_mode="atomic_tri_split",
    )
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False
    return verdict.rejection_reasons


def test_atomic_tri_split_executor_mode_constants_and_envelope_validation() -> None:
    """Tri-split mode is atomic, preserves all 4 prior modes, and is gated pre-simulation."""
    assert TRI_SPLIT_EXECUTOR_MODE == "atomic_tri_split"
    assert TRI_SPLIT_EXECUTOR_MODE in ALLOWED_EXECUTOR_MODES
    assert TRI_SPLIT_EXECUTOR_MODE in ATOMIC_EXECUTOR_MODES
    assert {
        "inventory",
        "atomic_ekubo",
        "atomic_univ4",
        "atomic_split_ekubo_univ4",
        "atomic_split_univ4_univ3",
        "atomic_tri_split",
        "atomic_wsteth_two_hop",
        "dual_deep_sequential_2tx",
    } == ALLOWED_EXECUTOR_MODES
    assert "inventory" not in ATOMIC_EXECUTOR_MODES

    policy = PbsBundlePolicy()
    env = _tri_split_envelope()
    assert env.executor_mode == "atomic_tri_split"
    ok = validate_pbs_bundle_envelope(
        env,
        _TRI_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_tri_split",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert ok.admitted is True
    assert ok.rejection_reasons == ()
    assert ok.max_allowed_bribe_wei == DEFAULT_MAX_BRIBE_WEI

    # Zero-inventory start is enforced before simulation.
    nonzero = validate_pbs_bundle_envelope(
        env,
        _TRI_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_tri_split",
        executor_eth_before_wei=1,
        executor_reth_before_wei=1,
    )
    assert nonzero.admitted is False
    assert {"non_zero_atomic_eth_inventory", "non_zero_atomic_reth_inventory"}.issubset(
        set(nonzero.rejection_reasons)
    )

    # Neg A: 10x fee-cap bid explosion guard.
    exploded = validate_pbs_bundle_envelope(
        _tri_split_envelope(max_fee_per_gas_wei=10 * _TRI_SPLIT_NEXT_BASE_FEE),
        _TRI_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_tri_split",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert exploded.admitted is False
    assert "fee_cap_exceeds_multiplier" in exploded.rejection_reasons

    # Neg C: excess bribe cap guard.
    over_cap = validate_pbs_bundle_envelope(
        _tri_split_envelope(expected_bribe_wei=policy.max_bribe_wei + 1),
        _TRI_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_tri_split",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert over_cap.admitted is False
    assert "bribe_exceeds_cap" in over_cap.rejection_reasons

    # Mode mismatch between envelope and caller fails closed both ways.
    mismatch = validate_pbs_bundle_envelope(
        env, _TRI_SPLIT_NEXT_BASE_FEE, policy, executor_mode="atomic_split_ekubo_univ4"
    )
    assert "executor_mode_mismatch" in mismatch.rejection_reasons
    mismatch_rev = validate_pbs_bundle_envelope(
        _split_envelope(),
        _TRI_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_tri_split",
    )
    assert "executor_mode_mismatch" in mismatch_rev.rejection_reasons

    # Authority invariants are structurally immutable.
    with pytest.raises(ValueError, match="shadow_only"):
        _tri_split_envelope(shadow_only=False)
    with pytest.raises(ValueError, match="execution_eligible"):
        _tri_split_envelope(execution_eligible=True)
    with pytest.raises(ValueError, match="release_permitted"):
        _tri_split_envelope(release_permitted=True)


def test_atomic_tri_split_reconciliation_admitted_and_fail_closed_violations() -> None:
    """Tri-split reconciliation admits a clean 3-venue single-burn run and rejects violations."""
    sim = parse_bundle_simulation_result(json.dumps(_tri_split_sim_fields()))
    assert sim.tokens_burned_event_count == 1
    assert sim.single_burn_verified is True
    assert sim.ekubo_swap_event_verified is True
    assert sim.univ4_swap_event_verified is True
    assert sim.univ3_swap_event_verified is True
    assert sim.tri_venue_swap_events_verified is True
    assert sim.ekubo_reth_swapped_wei == _TRI_SPLIT_EKUBO_RETH
    assert sim.univ4_reth_swapped_wei == _TRI_SPLIT_UNIV4_RETH
    assert sim.univ3_reth_swapped_wei == _TRI_SPLIT_UNIV3_RETH
    assert sim.univ3_weth_owed_wei == _TRI_SPLIT_UNIV3_WETH_OWED

    verdict = reconcile_bundle_simulation(
        _tri_split_envelope(),
        sim,
        policy=PbsBundlePolicy(),
        executor_mode="atomic_tri_split",
    )
    assert verdict.admitted is True
    assert verdict.rejection_reasons == ()
    assert verdict.coinbase_residual_wei == 0
    expected_net = _TRI_SPLIT_GROSS - _TRI_SPLIT_BRIBE - _TRI_SPLIT_TX_GAS_FEE
    assert verdict.net_profit_wei == expected_net
    assert expected_net > 81_000_000_000_000_000
    # Envelope mode alone (no explicit executor_mode) is honored too.
    assert reconcile_bundle_simulation(_tri_split_envelope(), sim).admitted is True

    # Single-burn violations (missing, None, >1, unverified).
    assert "split_multiple_burns_detected" in _reconcile_tri_split(tokens_burned_event_count=2)
    assert "split_burn_event_missing" in _reconcile_tri_split(tokens_burned_event_count=0)
    assert "split_burn_event_missing" in _reconcile_tri_split(tokens_burned_event_count=None)
    assert "split_single_burn_unverified" in _reconcile_tri_split(single_burn_verified=False)
    assert "split_single_burn_unverified" in _reconcile_tri_split(single_burn_verified=None)

    # All three venue Swap event violations (explicit False OR omitted None fail closed).
    assert "split_ekubo_swap_event_unverified" in _reconcile_tri_split(
        ekubo_swap_event_verified=False
    )
    assert "split_ekubo_swap_event_unverified" in _reconcile_tri_split(
        ekubo_swap_event_verified=None
    )
    assert "split_univ4_swap_event_unverified" in _reconcile_tri_split(
        univ4_swap_event_verified=False
    )
    assert "split_univ4_swap_event_unverified" in _reconcile_tri_split(
        univ4_swap_event_verified=None
    )
    assert "tri_split_univ3_swap_event_unverified" in _reconcile_tri_split(
        univ3_swap_event_verified=False
    )
    assert "tri_split_univ3_swap_event_unverified" in _reconcile_tri_split(
        univ3_swap_event_verified=None
    )
    assert "tri_split_swap_events_unverified" in _reconcile_tri_split(
        tri_venue_swap_events_verified=False
    )
    assert "tri_split_swap_events_unverified" in _reconcile_tri_split(
        tri_venue_swap_events_verified=None
    )

    # Empty leg and UniV3 WETH owed sanity checks.
    assert "split_ekubo_leg_empty" in _reconcile_tri_split(ekubo_reth_swapped_wei=0)
    assert "split_ekubo_leg_empty" in _reconcile_tri_split(ekubo_reth_swapped_wei=None)
    assert "split_univ4_leg_empty" in _reconcile_tri_split(univ4_reth_swapped_wei=0)
    assert "split_univ4_leg_empty" in _reconcile_tri_split(univ4_reth_swapped_wei=None)
    assert "tri_split_univ3_leg_empty" in _reconcile_tri_split(univ3_reth_swapped_wei=0)
    assert "tri_split_univ3_leg_empty" in _reconcile_tri_split(univ3_reth_swapped_wei=None)
    assert "tri_split_univ3_weth_owed_non_positive" in _reconcile_tri_split(univ3_weth_owed_wei=0)
    assert "tri_split_univ3_weth_exceeds_total_owed" in _reconcile_tri_split(
        univ3_weth_owed_wei=_TRI_SPLIT_ETH_OWED + 1
    )

    # Non-zero residuals and starting inventory fail closed.
    reth_residual = _reconcile_tri_split(executor_reth_after_wei=1)
    assert {"non_zero_atomic_reth_residual", "split_non_zero_reth_residual"}.issubset(reth_residual)
    inv_start = _reconcile_tri_split(executor_eth_before_wei=1)
    assert {"non_zero_atomic_eth_inventory", "split_non_zero_inventory_start"}.issubset(inv_start)
    reth_start = _reconcile_tri_split(executor_reth_before_wei=1)
    assert {"non_zero_atomic_reth_inventory", "split_non_zero_inventory_start"}.issubset(reth_start)
    assert "coinbase_diff_mismatch" in _reconcile_tri_split(coinbase_diff_wei=_TRI_SPLIT_BRIBE + 1)
    assert "atomic_executor_eth_residual" in _reconcile_tri_split(
        executor_eth_after_wei=_TRI_SPLIT_GROSS - _TRI_SPLIT_BRIBE + 1
    )

    # Revert: zero-revert gate rejects with tx_reverted; tri-split event checks are skipped.
    reverted = _reconcile_tri_split(
        status=0,
        reverting=True,
        coinbase_diff_wei=0,
        eth_received_wei=0,
        bribe_wei=0,
        executor_eth_after_wei=0,
        eth_redeemed_wei=0,
        eth_owed_wei=0,
        gross_profit_wei=0,
        tokens_burned_event_count=0,
        ekubo_reth_swapped_wei=0,
        univ4_reth_swapped_wei=0,
        univ3_reth_swapped_wei=0,
        univ3_weth_owed_wei=0,
        ekubo_swap_event_verified=False,
        univ4_swap_event_verified=False,
        univ3_swap_event_verified=False,
        tri_venue_swap_events_verified=False,
        single_burn_verified=False,
    )
    assert "tx_reverted" in reverted
    assert "bundle_reverting" in reverted
    assert not any(reason.startswith(("split_", "tri_split_")) for reason in reverted)

    # Excess bribe: post-simulation cap & mismatch guards.
    v_over = reconcile_bundle_simulation(
        _tri_split_envelope(),
        BundleSimulationResult(**_tri_split_sim_fields()),
        policy=PbsBundlePolicy(max_bribe_wei=_TRI_SPLIT_BRIBE - 1),
        executor_mode="atomic_tri_split",
    )
    assert v_over.admitted is False
    assert "bribe_exceeds_cap" in v_over.rejection_reasons
    excess_cap = DEFAULT_MAX_BRIBE_WEI + 1
    excess = _reconcile_tri_split(
        bribe_wei=excess_cap,
        coinbase_diff_wei=excess_cap,
        executor_eth_after_wei=_TRI_SPLIT_GROSS - excess_cap,
    )
    assert "bribe_exceeds_cap" in excess
    assert "bribe_mismatch" in excess

    # Tri-split-only fields leaking into ANY non-tri-split mode fail closed cleanly.
    for other_mode in ("inventory", "atomic_ekubo", "atomic_univ4", "atomic_split_ekubo_univ4"):
        leak_fields = (
            _split_sim_fields(univ3_swap_event_verified=True)
            if other_mode == "atomic_split_ekubo_univ4"
            else _tri_split_sim_fields()
        )
        leak = reconcile_bundle_simulation(
            _tri_split_envelope(executor_mode=other_mode),
            BundleSimulationResult(**leak_fields),
            policy=PbsBundlePolicy(),
            executor_mode=other_mode,
        )
        assert leak.admitted is False, other_mode
        assert "tri_split_fields_unexpected" in leak.rejection_reasons, other_mode

    # Strict typing: bool ints, int/str bools, negative ints, floats, and unknown keys fail.
    with pytest.raises(TypeError, match="univ3_reth_swapped_wei"):
        BundleSimulationResult(**_tri_split_sim_fields(univ3_reth_swapped_wei=True))
    with pytest.raises(TypeError, match="univ3_weth_owed_wei"):
        BundleSimulationResult(**_tri_split_sim_fields(univ3_weth_owed_wei=False))
    with pytest.raises(TypeError, match="univ3_swap_event_verified"):
        BundleSimulationResult(**_tri_split_sim_fields(univ3_swap_event_verified=1))
    with pytest.raises(TypeError, match="tri_venue_swap_events_verified"):
        BundleSimulationResult(**_tri_split_sim_fields(tri_venue_swap_events_verified="true"))
    with pytest.raises(ValueError, match="univ3_reth_swapped_wei"):
        BundleSimulationResult(**_tri_split_sim_fields(univ3_reth_swapped_wei=-1))
    with pytest.raises(ValueError, match="univ3_weth_owed_wei"):
        BundleSimulationResult(**_tri_split_sim_fields(univ3_weth_owed_wei=-1))
    float_json = json.dumps(_tri_split_sim_fields()).replace(
        f'"univ3_reth_swapped_wei": {_TRI_SPLIT_UNIV3_RETH}', '"univ3_reth_swapped_wei": 1.25'
    )
    with pytest.raises(ValueError):
        parse_bundle_simulation_result(float_json)
    with pytest.raises(ValueError, match="unknown simulation result keys"):
        parse_bundle_simulation_result({**_tri_split_sim_fields(), "univ3_fee": 100})


def test_atomic_tri_split_calldata_encoding_matches_canonical_abi() -> None:
    """`_build_atomic_contract_fn` encodes `TriSplitParams` exactly per Solidity ABI."""
    parser = build_arg_parser()
    tri_args = parser.parse_args(["--executor", "atomic_tri_split", "--out", "tri.json"])
    pool_config_bytes = parse_pool_config(tri_args.pool_config)
    sqrt_ratio_limit = parse_sqrt_ratio_limit(tri_args.sqrt_ratio_limit)
    univ4_sqrt_limit = parse_sqrt_price_limit_x96(tri_args.univ4_sqrt_price_limit_x96)
    univ3_sqrt_limit = parse_sqrt_price_limit_x96(
        tri_args.univ3_sqrt_price_limit_x96, name="univ3_sqrt_price_limit_x96"
    )
    executor_cs = Web3.to_checksum_address("0x" + "33" * 20)
    reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
    univ3_pool_cs = Web3.to_checksum_address(tri_args.univ3_pool)
    weth_cs = Web3.to_checksum_address(tri_args.weth_address)
    minipool_cs = Web3.to_checksum_address("0x" + "44" * 20)
    w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
    contract = w3.eth.contract(address=executor_cs, abi=_TRI_SPLIT_FN_ABI)

    fn = _build_atomic_contract_fn(
        contract,
        executor_mode="atomic_tri_split",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_TRI_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=tri_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=tri_args.univ4_fee,
        univ4_tick_spacing=tri_args.univ4_tick_spacing,
        univ4_amount_specified=tri_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
        univ3_pool_cs=univ3_pool_cs,
        univ3_reth_out_wei=tri_args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_limit,
        max_univ3_weth_in_wei=tri_args.max_univ3_weth_in_wei,
    )
    calldata = _encode_calldata(fn)
    zero = "0x" + "00" * 20
    expected_args = encode(
        [_TRI_SPLIT_TUPLE_TYPE],
        [
            (
                1_760_000_600,
                pool_config_bytes,
                sqrt_ratio_limit,
                3_045_300_235_002_381_235,
                0,
                (zero, reth_cs, 20_500, 205, zero),
                5_084_749_900_694_520_684,
                univ4_sqrt_limit,
                univ3_pool_cs,
                12_319_208_338_431_984_180,
                univ3_sqrt_limit,
                14_600_000_000_000_000_000,
                1,
                _TRI_SPLIT_BRIBE,
                1,
                [minipool_cs],
            )
        ],
    )
    selector = keccak(_TRI_SPLIT_FN_SIGNATURE.encode("ascii"))[:4]
    assert calldata == "0x" + (selector + expected_args).hex()

    # Impossible minNetEthAfterBribe (Neg B) changes ONLY the minNetEthAfterBribe word.
    neg_b_fn = _build_atomic_contract_fn(
        contract,
        executor_mode="atomic_tri_split",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_TRI_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=_TRI_SPLIT_GROSS + 10**18,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=tri_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=tri_args.univ4_fee,
        univ4_tick_spacing=tri_args.univ4_tick_spacing,
        univ4_amount_specified=tri_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
        univ3_pool_cs=univ3_pool_cs,
        univ3_reth_out_wei=tri_args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_limit,
        max_univ3_weth_in_wei=tri_args.max_univ3_weth_in_wei,
    )
    neg_b_bytes = bytes.fromhex(_encode_calldata(neg_b_fn)[2:])
    base_bytes = bytes.fromhex(calldata[2:])
    assert len(neg_b_bytes) == len(base_bytes)
    diff_words = {
        (idx - 4) // 32 for idx in range(4, len(base_bytes)) if base_bytes[idx] != neg_b_bytes[idx]
    }
    assert len(diff_words) == 1

    # Selector and encoding must match compiled OasisAtomicRethBurnExecutor.json when present.
    artifacts_dir = Path("contracts/out")
    try:
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir, require_tri_split=True)
    except FileNotFoundError:
        return
    artifact_contract = w3.eth.contract(address=executor_cs, abi=abi)
    artifact_fn = _build_atomic_contract_fn(
        artifact_contract,
        executor_mode="atomic_tri_split",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_TRI_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=pool_config_bytes,
        sqrt_ratio_limit=sqrt_ratio_limit,
        eth_swap_in_wei=tri_args.eth_swap_in_wei,
        skip_ahead=0,
        univ4_fee=tri_args.univ4_fee,
        univ4_tick_spacing=tri_args.univ4_tick_spacing,
        univ4_amount_specified=tri_args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
        univ3_pool_cs=univ3_pool_cs,
        univ3_reth_out_wei=tri_args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_limit,
        max_univ3_weth_in_wei=tri_args.max_univ3_weth_in_wei,
    )
    assert _encode_calldata(artifact_fn) == calldata
    approve_calldata = _encode_calldata(
        artifact_contract.functions.setApprovedUniV3Pool(univ3_pool_cs, weth_cs)
    )
    approve_sel = keccak(b"setApprovedUniV3Pool(address,address)")[:4]
    approve_expected = (
        "0x" + (approve_sel + encode(["address", "address"], [univ3_pool_cs, weth_cs])).hex()
    )
    assert approve_calldata == approve_expected


def test_atomic_tri_split_cli_defaults_flags_and_pre_anvil_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tri-split Wave 15 CLI defaults, overrides, and fail-closed pre-Anvil validation."""
    parser = build_arg_parser()
    args = parser.parse_args(["--executor", "atomic_tri_split", "--out", "tri.json"])
    assert args.executor == "atomic_tri_split"
    assert args.hardfork is None
    assert resolve_hardfork(args.executor, args.hardfork) == "osaka"
    assert args.fork_block == 26_701_700
    assert args.minipools == ""
    assert args.eth_swap_in_wei == 3_045_300_235_002_381_235
    assert args.univ4_fee == 20_500
    assert args.univ4_tick_spacing == 205
    assert args.univ4_amount_specified == 5_084_749_900_694_520_684
    assert args.univ4_sqrt_price_limit_x96 == "4295128740"
    assert args.univ3_pool.lower() == UNIV3_100_POOL_ADDRESS.lower()
    assert args.weth_address.lower() == WETH_ADDRESS.lower()
    assert args.univ3_reth_out_wei == 12_319_208_338_431_984_180
    assert args.max_univ3_weth_in_wei == 14_600_000_000_000_000_000
    assert args.fund_reth_collateral_wei == 24_000_000_000_000_000_000
    assert args.bribe_wei == 10_000_000_000_000_000
    assert args.min_net_eth_wei == 1
    assert args.min_reth_out_wei == 1

    # Default bribe fits under the 0.05 ETH cap and 95% share cap, leaving ~0.0815 ETH net.
    defaults = resolve_executor_defaults("atomic_tri_split")
    assert defaults["hardfork"] == "osaka"
    assert defaults["fork_block"] == 26_701_700
    assert defaults["max_bribe_share_bps"] == DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS
    bribe = int(defaults["bribe_wei"])
    assert 0 < bribe <= DEFAULT_MAX_BRIBE_WEI
    assert bribe * 10_000 <= _TRI_SPLIT_GROSS * DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS
    assert _TRI_SPLIT_GROSS - bribe - _TRI_SPLIT_TX_GAS_FEE > 81_000_000_000_000_000

    # Explicit overrides win over executor defaults (including explicit zeros and custom addresses).
    custom_pool = "0x" + "33" * 20
    custom_weth = "0x" + "44" * 20
    explicit = parser.parse_args(
        [
            "--executor",
            "atomic_tri_split",
            "--hardfork",
            "prague",
            "--fork-block",
            "26701999",
            "--eth-swap-in-wei",
            "500000000000000000",
            "--univ4-amount-specified",
            "-871200000000000000",
            "--univ3-pool",
            custom_pool,
            "--weth-address",
            custom_weth,
            "--univ3-reth-out-wei",
            "2000000000000000000",
            "--univ3-sqrt-price-limit-x96",
            "100000000000000000000000000000",
            "--max-univ3-weth-in-wei",
            "3000000000000000000",
            "--fund-reth-collateral-wei",
            "0",
            "--bribe-wei",
            "0",
            "--out",
            "tri_custom.json",
        ]
    )
    assert explicit.hardfork == "prague"
    assert explicit.fork_block == 26_701_999
    assert explicit.eth_swap_in_wei == 500_000_000_000_000_000
    assert explicit.univ4_amount_specified == -871_200_000_000_000_000
    assert explicit.univ3_pool == custom_pool
    assert explicit.weth_address == custom_weth
    assert explicit.univ3_reth_out_wei == 2_000_000_000_000_000_000
    assert explicit.univ3_sqrt_price_limit_x96 == "100000000000000000000000000000"
    assert explicit.max_univ3_weth_in_wei == 3_000_000_000_000_000_000
    assert explicit.fund_reth_collateral_wei == 0
    assert explicit.bribe_wei == 0

    validated = validate_drill_params(executor="atomic_tri_split")
    assert validated["executor"] == "atomic_tri_split"
    assert validated["hardfork"] == "osaka"
    assert validated["fork_block"] == 26_701_700
    assert validated["minipools"] == ()
    assert validated["eth_swap_in_wei"] == 3_045_300_235_002_381_235
    assert validated["univ4_amount_specified"] == 5_084_749_900_694_520_684
    assert validated["univ3_pool"] == UNIV3_100_POOL_ADDRESS.lower()
    assert validated["weth_address"] == WETH_ADDRESS.lower()
    assert validated["univ3_reth_out_wei"] == 12_319_208_338_431_984_180
    assert validated["max_univ3_weth_in_wei"] == 14_600_000_000_000_000_000
    assert validated["fund_reth_collateral_wei"] == 24_000_000_000_000_000_000
    assert validated["bribe_wei"] == 10_000_000_000_000_000
    assert validated["policy"].max_bribe_wei == DEFAULT_MAX_BRIBE_WEI

    # Artifact loader enforces tri-split functions when require_tri_split=True.
    bad_art_dir = tmp_path / "bad_out"
    bad_art_path = bad_art_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    bad_art_path.parent.mkdir(parents=True, exist_ok=True)
    bad_art_path.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeAtomicBurnEkubo"},
                    {"type": "function", "name": "executeAtomicBurnUniV4"},
                    {"type": "function", "name": "locked_6416899205"},
                    {"type": "function", "name": "unlockCallback"},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="executeAtomicBurnTriSplit"):
        load_atomic_executor_artifact(bad_art_dir, require_tri_split=True)
    with pytest.raises(ValueError, match="require_tri_split"):
        load_atomic_executor_artifact(bad_art_dir, require_tri_split=1)  # type: ignore[arg-type]

    # CRITICAL: invalid tri-split args raise BEFORE checking for local `anvil` / `docker`.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    out = tmp_path / "tri.json"
    tri = "atomic_tri_split"
    zero = "0x" + "00" * 20
    with pytest.raises(ValueError, match="univ3_pool"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, univ3_pool=zero)
    with pytest.raises(ValueError, match="weth_address"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, weth_address=zero)
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, univ3_reth_out_wei=0)
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, univ3_reth_out_wei=(1 << 128))
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, max_univ3_weth_in_wei=0)
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, max_univ3_weth_in_wei=(1 << 128))
    with pytest.raises(ValueError, match="univ3_sqrt_price_limit_x96"):
        run_pbs_bundle_fork_drill(
            out_path=out, executor=tri, univ3_sqrt_price_limit_x96="4295128739"
        )
    with pytest.raises(ValueError, match="eth_swap_in_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, eth_swap_in_wei=0)
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, univ4_amount_specified=0)
    with pytest.raises(ValueError, match="fund_reth_collateral_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, fund_reth_collateral_wei=-1)
    with pytest.raises(ValueError, match="bribe_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, bribe_wei=-1)
    with pytest.raises(ValueError, match="rpc-budget-db"):
        run_pbs_bundle_fork_drill(out_path=out, executor=tri, probe_builders=True)
    assert not out.exists()


def test_extract_univ3_swap_event_and_tri_split_report_gating() -> None:
    """UniV3 Swap decoder strictly validates topics/ABI, and tri-split report gates all 3 legs."""
    expected_topic0 = (
        "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
    )
    assert expected_topic0 == UNIV3_SWAP_TOPIC0

    pool = UNIV3_100_POOL_ADDRESS
    sender = "0x" + "44" * 20
    topic_sender = "0x" + ("0" * 24) + sender[2:]
    sqrt_price = 85_954_662_104_822_141_606_741_301_929
    valid_data = (
        "0x"
        + encode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            [-_TRI_SPLIT_UNIV3_RETH, _TRI_SPLIT_UNIV3_WETH_OWED, sqrt_price, 10**20, 1630],
        ).hex()
    )
    valid_log: dict[str, Any] = {
        "address": pool,
        "topics": [UNIV3_SWAP_TOPIC0, topic_sender, topic_sender],
        "data": valid_data,
    }
    wrong_pool_log = {**valid_log, "address": "0x" + "55" * 20}
    decoded = extract_univ3_swap_event(
        [wrong_pool_log, valid_log],
        expected_pool_address=pool,
        expected_sender=sender,
        expected_recipient=sender,
    )
    assert decoded is not None
    assert decoded["pool"] == pool.lower()
    assert decoded["amount0"] == -_TRI_SPLIT_UNIV3_RETH
    assert decoded["amount1"] == _TRI_SPLIT_UNIV3_WETH_OWED
    assert decoded["sqrt_price_x96"] == sqrt_price
    assert decoded["tick"] == 1630

    assert (
        extract_univ3_swap_event(
            [wrong_pool_log],
            expected_pool_address=pool,
            expected_sender=sender,
        )
        is None
    )
    with pytest.raises(ValueError, match="UniV3 Swap data length"):
        extract_univ3_swap_event(
            [{**valid_log, "data": "0x" + "00" * 128}],
            expected_pool_address=pool,
            expected_sender=sender,
        )
    with pytest.raises(ValueError, match="sender topic"):
        extract_univ3_swap_event(
            [{**valid_log, "topics": [UNIV3_SWAP_TOPIC0, "0x" + "ff" * 32, topic_sender]}],
            expected_pool_address=pool,
            expected_sender=sender,
        )

    def _tri_execution(**overrides: Any) -> dict[str, Any]:
        execution: dict[str, Any] = {
            "status": 1,
            "coinbase_residual_wei": "0",
            "zero_wei_coinbase_residual": True,
            "zero_inventory_start": True,
            "zero_reth_residual": True,
            "zero_wei_atomic_residual": True,
            "zero_wei_residual": True,
            "tokens_burned_event_verified": True,
            "swap_event_verified": True,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "ekubo_swap_event_verified": True,
            "univ4_swap_event_verified": True,
            "univ3_swap_event_verified": True,
            "tri_venue_swap_events_verified": True,
        }
        execution.update(overrides)
        return execution

    def _report(execution: dict[str, Any], collateral: int) -> dict[str, Any]:
        return assemble_drill_report(
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            fork_block_number=26_701_700,
            fork_block_hash=_SYNTHETIC_HASH_1,
            fork_block_timestamp=1_760_000_000,
            fork_base_fee_wei=_TRI_SPLIT_NEXT_BASE_FEE,
            state_block_number=26_701_705,
            target_block=26_701_706,
            next_base_fee_wei=_TRI_SPLIT_NEXT_BASE_FEE,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            reth_code_sha256="ab" * 32,
            reth_donor=None,
            executor_address=sender,
            minipools=(),
            reth_burn_wei=0,
            bribe_wei=_TRI_SPLIT_BRIBE,
            policy=PbsBundlePolicy(),
            admitted_scenario={
                "pre_sim_validation": {"admitted": True, "rejection_reasons": []},
                "simulation_verdict": {"admitted": True, "rejection_reasons": []},
                "execution": execution,
            },
            negative_control_a={
                "validation": {
                    "admitted": False,
                    "rejection_reasons": ["fee_cap_exceeds_multiplier"],
                },
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            negative_control_b={
                "execution": {
                    "status": 0,
                    "coinbase_diff_wei": "0",
                    "executor_reth_unchanged": True,
                    "executor_eth_unchanged": True,
                },
                "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
            },
            negative_control_c={
                "validation": {"admitted": False, "rejection_reasons": ["bribe_exceeds_cap"]},
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            executor="atomic_tri_split",
            hardfork="osaka",
            synthetic_backrun_collateral_wei=collateral,
            univ3_pool_address=pool,
            univ3_pool_code_sha256="cd" * 32,
            weth_address=WETH_ADDRESS,
            weth_code_sha256="ef" * 32,
            atomic_inputs={"univ3_pool": pool.lower()},
            redacted_raw_txs=(_SYNTHETIC_TX_1,),
            retrieved_at="2026-12-25T00:00:00+00:00",
        )

    ok = _report(_tri_execution(), 24_000_000_000_000_000_000)
    assert ok["executor"] == "atomic_tri_split"
    assert ok["schema"] == "oasis.pbs-bundle-fork-drill.v1"
    assert ok["shadow_only"] is True
    assert ok["execution_eligible"] is False
    assert ok["release_permitted"] is False
    assert ok["real_state_only"] is False
    assert ok["synthetic_backrun_collateral_wei"] == "24000000000000000000"
    assert ok["fork_provenance"]["real_state_only"] is False
    assert ok["fork_provenance"]["univ3_pool_address"] == pool.lower()
    assert ok["fork_provenance"]["weth_address"] == WETH_ADDRESS.lower()
    assert ok["drill_inputs"]["fund_reth_collateral_wei"] == "24000000000000000000"
    assert ok["summary"]["all_invariants_passed"] is True
    assert ok["summary"]["single_burn_verified"] is True
    assert ok["summary"]["tri_venue_swap_events_verified"] is True
    assert ok["summary"]["negative_control_c_blocked"] is True
    _assert_no_floats(ok)

    real = _report(_tri_execution(), 0)
    assert real["real_state_only"] is True

    for bad in (
        {"tokens_burned_event_count": 2},
        {"tokens_burned_event_count": 0},
        {"single_burn_verified": False},
        {"ekubo_swap_event_verified": False},
        {"univ4_swap_event_verified": False},
        {"univ3_swap_event_verified": False},
        {"tri_venue_swap_events_verified": False},
        {"zero_wei_residual": False},
    ):
        bad_report = _report(_tri_execution(**bad), 0)
        assert bad_report["summary"]["admitted_scenario_passed"] is False, bad
        assert bad_report["summary"]["all_invariants_passed"] is False, bad


@pytest.mark.skipif(
    not _has_local_anvil_and_tri_split_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + MockWETH9/V3",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_tri_split_e2e() -> None:
    """Exercise all 4 PBS scenarios for 3-venue tri-split offline on loopback Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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
        mock_reth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        v4_manager = _deploy_test_contract(
            w3, deployer, artifacts_dir, "PoolManager.sol/PoolManager.json", deployer.address
        )
        v4_helper = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )
        mock_weth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json",
        )
        mock_v3_pool = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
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
        _send_test_call(
            w3,
            deployer,
            v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000),
        )
        _send_test_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 50 * 10**18))
        _send_test_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        _send_test_call(w3, deployer, mock_reth.functions.mint(mock_v3_pool.address, 100 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send_test_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            ),
        )
        # rETH holds 1 wei; synthetic loopback collateral must be labeled non-real-state.
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 5_000_000_000_000_000_000
        tri_bribe = 10_000_000_000_000_000

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_tri_split",
            artifacts_dir=artifacts_dir,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            univ3_pool=mock_v3_pool.address,
            weth_address=mock_weth.address,
            minipools=(),
            eth_swap_in_wei=500_000_000_000_000_000,
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-1_000_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            univ3_reth_out_wei=2_000_000_000_000_000_000,
            max_univ3_weth_in_wei=3_000_000_000_000_000_000,
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=tri_bribe,
        )
        assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report["executor"] == "atomic_tri_split"
        assert report["hardfork"] == "osaka"
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is False
        assert report["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report["fork_provenance"]["univ3_pool_address"] == mock_v3_pool.address.lower()
        assert report["fork_provenance"]["weth_address"] == mock_weth.address.lower()
        assert len(report["fork_provenance"]["univ3_pool_code_sha256"]) == 64
        assert len(report["fork_provenance"]["weth_code_sha256"]) == 64
        summary = report["summary"]
        assert summary["all_invariants_passed"] is True
        assert summary["zero_inventory_atomic_start"] is True
        assert summary["zero_wei_atomic_residual"] is True
        assert summary["single_burn_verified"] is True
        assert summary["tri_venue_swap_events_verified"] is True
        assert summary["negative_control_c_blocked"] is True
        assert report["drill_inputs"]["univ3_reth_out_wei"] == "2000000000000000000"
        assert report["drill_inputs"]["max_univ3_weth_in_wei"] == "3000000000000000000"

        s1 = report["scenarios"]["admitted_pbs_bundle"]
        ex = s1["execution"]
        assert s1["path"] == "executeAtomicBurnTriSplit"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["simulation_verdict"]["rejection_reasons"] == []
        assert ex["status"] == 1
        assert ex["max_priority_fee_per_gas_wei"] == "0"
        assert ex["executor_eth_before_wei"] == "0"
        assert ex["executor_reth_before_wei"] == "0"
        assert ex["executor_reth_after_wei"] == "0"
        assert ex["coinbase_residual_wei"] == "0"
        assert ex["bribe_paid_wei"] == str(tri_bribe)
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ3_swap_event_verified"] is True
        assert ex["tri_venue_swap_events_verified"] is True
        assert ex["univ3_pool"] == mock_v3_pool.address.lower()
        assert ex["univ3_reth_swapped_wei"] == "2000000000000000000"
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["zero_wei_atomic_residual"] is True
        assert ex["log_eth_residual_wei"] == "0"
        assert ex["log_reth_residual_wei"] == "0"
        assert int(ex["ekubo_reth_swapped_wei"]) > 0
        assert int(ex["univ4_reth_swapped_wei"]) > 0
        assert int(ex["univ3_weth_owed_wei"]) > 0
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
        assert int(ex["gross_profit_wei"]) > tri_bribe
        for proto in ("eth_callBundle", "mev_simBundle"):
            payload = s1["simulation_payloads"][proto]
            assert payload["raw_txs_redacted"] is True
            assert len(payload["payload_sha256"]) == 64

        s2 = report["scenarios"]["negative_control_a_bid_explosion"]
        assert s2["validation"]["admitted"] is False
        assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
        assert s2["executed_on_fork"] is False
        assert s2["state_block_unchanged"] is True

        s3 = report["scenarios"]["negative_control_b_zero_revert"]
        assert s3["fault_injected"] == "impossible_min_net_eth_after_bribe"
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert s3["execution"]["executor_reth_unchanged"] is True
        assert s3["execution"]["executor_eth_unchanged"] is True
        assert s3["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        s4 = report["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False
        assert s4["blocked_before_simulation"] is True
        assert s4["state_block_unchanged"] is True

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Atomic nested UniV4 + UniV3 2-venue split (`atomic_split_univ4_univ3`) tests
# ---------------------------------------------------------------------------

_V4V3_SPLIT_UNIV4_RETH = 5_084_749_900_694_520_684
_V4V3_SPLIT_UNIV3_RETH = 12_319_208_338_431_984_180
_V4V3_SPLIT_UNIV3_WETH_OWED = 14_480_000_000_000_000_000
_V4V3_SPLIT_ETH_OWED = 20_445_000_000_000_000_000
_V4V3_SPLIT_ETH_REDEEMED = 20_525_000_000_000_000_000
_V4V3_SPLIT_GROSS = _V4V3_SPLIT_ETH_REDEEMED - _V4V3_SPLIT_ETH_OWED
_V4V3_SPLIT_BRIBE = 10_000_000_000_000_000
_V4V3_SPLIT_NEXT_BASE_FEE = 100_000_000
_V4V3_SPLIT_MAX_FEE = 112_500_000
_V4V3_SPLIT_GAS_USED = 430_000
_V4V3_SPLIT_TX_GAS_FEE = _V4V3_SPLIT_GAS_USED * _V4V3_SPLIT_NEXT_BASE_FEE

_V4V3_SPLIT_TUPLE_TYPE = (
    "(uint64,(address,address,uint24,int24,address),int256,uint160,"
    "address,uint128,uint160,uint256,uint256,uint256,uint256,address[])"
)
_V4V3_SPLIT_FN_SIGNATURE = f"executeAtomicBurnUniV4UniV3Split({_V4V3_SPLIT_TUPLE_TYPE})"
_V4V3_SPLIT_FN_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "executeAtomicBurnUniV4UniV3Split",
        "stateMutability": "nonpayable",
        "inputs": [
            {
                "name": "params",
                "type": "tuple",
                "components": [
                    {"name": "deadline", "type": "uint64"},
                    {
                        "name": "uniV4PoolKey",
                        "type": "tuple",
                        "components": [
                            {"name": "currency0", "type": "address"},
                            {"name": "currency1", "type": "address"},
                            {"name": "fee", "type": "uint24"},
                            {"name": "tickSpacing", "type": "int24"},
                            {"name": "hooks", "type": "address"},
                        ],
                    },
                    {"name": "uniV4AmountSpecified", "type": "int256"},
                    {"name": "uniV4SqrtPriceLimitX96", "type": "uint160"},
                    {"name": "uniV3Pool", "type": "address"},
                    {"name": "uniV3RethOut", "type": "uint128"},
                    {"name": "uniV3SqrtPriceLimitX96", "type": "uint160"},
                    {"name": "maxUniV3WethIn", "type": "uint256"},
                    {"name": "minTotalRethOut", "type": "uint256"},
                    {"name": "bribeWei", "type": "uint256"},
                    {"name": "minNetEthAfterBribe", "type": "uint256"},
                    {"name": "minipools", "type": "address[]"},
                ],
            }
        ],
        "outputs": [
            {"name": "rethBurned", "type": "uint256"},
            {"name": "ethOwed", "type": "uint256"},
            {"name": "ethRedeemed", "type": "uint256"},
            {"name": "netEthProfit", "type": "uint256"},
        ],
    }
]


def _v4v3_split_envelope(**overrides: Any) -> PbsBundleEnvelope:
    params: dict[str, Any] = {
        "executor_mode": "atomic_split_univ4_univ3",
        "target_block": 26_701_701,
        "state_block_number": 26_701_700,
        "expected_gross_wei": _V4V3_SPLIT_GROSS,
        "expected_bribe_wei": _V4V3_SPLIT_BRIBE,
        "max_fee_per_gas_wei": _V4V3_SPLIT_MAX_FEE,
    }
    params.update(overrides)
    return _sample_envelope(**params)


def _v4v3_split_sim_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "status": 1,
        "reverting": False,
        "coinbase_diff_wei": _V4V3_SPLIT_BRIBE,
        "gas_used": _V4V3_SPLIT_GAS_USED,
        "eth_received_wei": _V4V3_SPLIT_GROSS,
        "bribe_wei": _V4V3_SPLIT_BRIBE,
        "tx_gas_fee_wei": _V4V3_SPLIT_TX_GAS_FEE,
        "tx_hash": _SYNTHETIC_HASH_2,
        "executor_eth_before_wei": 0,
        "executor_reth_before_wei": 0,
        "executor_eth_after_wei": _V4V3_SPLIT_GROSS - _V4V3_SPLIT_BRIBE,
        "executor_reth_after_wei": 0,
        "eth_redeemed_wei": _V4V3_SPLIT_ETH_REDEEMED,
        "eth_owed_wei": _V4V3_SPLIT_ETH_OWED,
        "gross_profit_wei": _V4V3_SPLIT_GROSS,
        "tokens_burned_event_count": 1,
        "univ4_reth_swapped_wei": _V4V3_SPLIT_UNIV4_RETH,
        "univ4_swap_event_verified": True,
        "single_burn_verified": True,
        "univ3_reth_swapped_wei": _V4V3_SPLIT_UNIV3_RETH,
        "univ3_weth_owed_wei": _V4V3_SPLIT_UNIV3_WETH_OWED,
        "univ3_swap_event_verified": True,
    }
    fields.update(overrides)
    return fields


def _reconcile_v4v3_split(**overrides: Any) -> tuple[str, ...]:
    verdict = reconcile_bundle_simulation(
        _v4v3_split_envelope(),
        BundleSimulationResult(**_v4v3_split_sim_fields(**overrides)),
        policy=PbsBundlePolicy(),
        executor_mode="atomic_split_univ4_univ3",
    )
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False
    return verdict.rejection_reasons


def test_atomic_v4v3_split_executor_mode_constants_and_envelope_validation() -> None:
    """UniV4+UniV3 2-venue split mode is atomic, preserves all 5 prior modes, and gates pre-sim."""
    assert SPLIT_UNIV4_UNIV3_EXECUTOR_MODE == "atomic_split_univ4_univ3"
    assert SPLIT_UNIV4_UNIV3_EXECUTOR_MODE in ALLOWED_EXECUTOR_MODES
    assert SPLIT_UNIV4_UNIV3_EXECUTOR_MODE in ATOMIC_EXECUTOR_MODES
    assert len(ALLOWED_EXECUTOR_MODES) == 8
    assert len(ATOMIC_EXECUTOR_MODES) == 7

    policy = PbsBundlePolicy()
    env = _v4v3_split_envelope()
    assert env.executor_mode == "atomic_split_univ4_univ3"
    ok = validate_pbs_bundle_envelope(
        env,
        _V4V3_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_univ4_univ3",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert ok.admitted is True
    assert ok.rejection_reasons == ()

    nonzero = validate_pbs_bundle_envelope(
        env,
        _V4V3_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_univ4_univ3",
        executor_eth_before_wei=1,
        executor_reth_before_wei=1,
    )
    assert nonzero.admitted is False
    assert {"non_zero_atomic_eth_inventory", "non_zero_atomic_reth_inventory"}.issubset(
        set(nonzero.rejection_reasons)
    )

    exploded = validate_pbs_bundle_envelope(
        _v4v3_split_envelope(max_fee_per_gas_wei=10 * _V4V3_SPLIT_NEXT_BASE_FEE),
        _V4V3_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_univ4_univ3",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert exploded.admitted is False
    assert "fee_cap_exceeds_multiplier" in exploded.rejection_reasons

    over_cap = validate_pbs_bundle_envelope(
        _v4v3_split_envelope(expected_bribe_wei=policy.max_bribe_wei + 1),
        _V4V3_SPLIT_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_split_univ4_univ3",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert over_cap.admitted is False
    assert "bribe_exceeds_cap" in over_cap.rejection_reasons

    mismatch = validate_pbs_bundle_envelope(
        env, _V4V3_SPLIT_NEXT_BASE_FEE, policy, executor_mode="atomic_tri_split"
    )
    assert "executor_mode_mismatch" in mismatch.rejection_reasons

    with pytest.raises(ValueError, match="shadow_only"):
        _v4v3_split_envelope(shadow_only=False)
    with pytest.raises(ValueError, match="execution_eligible"):
        _v4v3_split_envelope(execution_eligible=True)
    with pytest.raises(ValueError, match="release_permitted"):
        _v4v3_split_envelope(release_permitted=True)


def test_atomic_v4v3_split_reconciliation_admitted_and_fail_closed_violations() -> None:
    """UniV4+UniV3 split reconciliation admits clean 2-venue single-burn and rejects leaks."""
    sim = parse_bundle_simulation_result(json.dumps(_v4v3_split_sim_fields()))
    assert sim.tokens_burned_event_count == 1
    assert sim.single_burn_verified is True
    assert sim.ekubo_reth_swapped_wei is None
    assert sim.ekubo_swap_event_verified is None
    assert sim.tri_venue_swap_events_verified is None
    assert sim.univ4_swap_event_verified is True
    assert sim.univ3_swap_event_verified is True

    verdict = reconcile_bundle_simulation(
        _v4v3_split_envelope(),
        sim,
        policy=PbsBundlePolicy(),
        executor_mode="atomic_split_univ4_univ3",
    )
    assert verdict.admitted is True
    assert verdict.rejection_reasons == ()
    assert verdict.coinbase_residual_wei == 0
    assert verdict.net_profit_wei == _V4V3_SPLIT_GROSS - _V4V3_SPLIT_BRIBE - _V4V3_SPLIT_TX_GAS_FEE
    assert reconcile_bundle_simulation(_v4v3_split_envelope(), sim).admitted is True

    # Single-burn & event violations fail closed.
    assert "split_multiple_burns_detected" in _reconcile_v4v3_split(tokens_burned_event_count=2)
    assert "split_burn_event_missing" in _reconcile_v4v3_split(tokens_burned_event_count=0)
    assert "split_burn_event_missing" in _reconcile_v4v3_split(tokens_burned_event_count=None)
    assert "split_single_burn_unverified" in _reconcile_v4v3_split(single_burn_verified=False)
    assert "split_single_burn_unverified" in _reconcile_v4v3_split(single_burn_verified=None)
    assert "split_univ4_swap_event_unverified" in _reconcile_v4v3_split(
        univ4_swap_event_verified=False
    )
    assert "split_univ4_swap_event_unverified" in _reconcile_v4v3_split(
        univ4_swap_event_verified=None
    )
    assert "split_univ3_swap_event_unverified" in _reconcile_v4v3_split(
        univ3_swap_event_verified=False
    )
    assert "split_univ3_swap_event_unverified" in _reconcile_v4v3_split(
        univ3_swap_event_verified=None
    )

    # Empty leg and UniV3 WETH owed sanity checks.
    assert "split_univ4_leg_empty" in _reconcile_v4v3_split(univ4_reth_swapped_wei=0)
    assert "split_univ4_leg_empty" in _reconcile_v4v3_split(univ4_reth_swapped_wei=None)
    assert "split_univ3_leg_empty" in _reconcile_v4v3_split(univ3_reth_swapped_wei=0)
    assert "split_univ3_leg_empty" in _reconcile_v4v3_split(univ3_reth_swapped_wei=None)
    assert "split_univ3_weth_owed_non_positive" in _reconcile_v4v3_split(univ3_weth_owed_wei=0)
    assert "split_univ3_weth_exceeds_total_owed" in _reconcile_v4v3_split(
        univ3_weth_owed_wei=_V4V3_SPLIT_ETH_OWED + 1
    )

    # Ekubo & tri-split fields leaking into atomic_split_univ4_univ3 fail closed.
    assert "v4v3_ekubo_fields_unexpected" in _reconcile_v4v3_split(ekubo_reth_swapped_wei=1)
    assert "v4v3_ekubo_fields_unexpected" in _reconcile_v4v3_split(ekubo_swap_event_verified=True)
    assert "tri_split_fields_unexpected" in _reconcile_v4v3_split(
        tri_venue_swap_events_verified=True
    )

    # Non-zero residuals and starting inventory fail closed.
    reth_residual = _reconcile_v4v3_split(executor_reth_after_wei=1)
    assert {"non_zero_atomic_reth_residual", "split_non_zero_reth_residual"}.issubset(reth_residual)
    inv_start = _reconcile_v4v3_split(executor_eth_before_wei=1)
    assert {"non_zero_atomic_eth_inventory", "split_non_zero_inventory_start"}.issubset(inv_start)
    assert "coinbase_diff_mismatch" in _reconcile_v4v3_split(
        coinbase_diff_wei=_V4V3_SPLIT_BRIBE + 1
    )

    # Revert: zero-revert gate rejects with tx_reverted; split event checks are skipped.
    reverted = _reconcile_v4v3_split(
        status=0,
        reverting=True,
        coinbase_diff_wei=0,
        eth_received_wei=0,
        bribe_wei=0,
        executor_eth_after_wei=0,
        eth_redeemed_wei=0,
        eth_owed_wei=0,
        gross_profit_wei=0,
        tokens_burned_event_count=0,
        univ4_reth_swapped_wei=0,
        univ3_reth_swapped_wei=0,
        univ3_weth_owed_wei=0,
        univ4_swap_event_verified=False,
        univ3_swap_event_verified=False,
        single_burn_verified=False,
    )
    assert "tx_reverted" in reverted
    assert "bundle_reverting" in reverted
    assert not any(reason.startswith(("split_", "v4v3_")) for reason in reverted)


def test_atomic_v4v3_split_calldata_encoding_matches_canonical_abi() -> None:
    """`_build_atomic_contract_fn` encodes `UniV4UniV3SplitParams` exactly per Solidity ABI."""
    parser = build_arg_parser()
    args = parser.parse_args(["--executor", "atomic_split_univ4_univ3", "--out", "v4v3.json"])
    univ4_sqrt_limit = parse_sqrt_price_limit_x96(args.univ4_sqrt_price_limit_x96)
    univ3_sqrt_limit = parse_sqrt_price_limit_x96(
        args.univ3_sqrt_price_limit_x96, name="univ3_sqrt_price_limit_x96"
    )
    executor_cs = Web3.to_checksum_address("0x" + "33" * 20)
    reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
    univ3_pool_cs = Web3.to_checksum_address(args.univ3_pool)
    minipool_cs = Web3.to_checksum_address("0x" + "44" * 20)
    w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
    contract = w3.eth.contract(address=executor_cs, abi=_V4V3_SPLIT_FN_ABI)

    fn = _build_atomic_contract_fn(
        contract,
        executor_mode="atomic_split_univ4_univ3",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_V4V3_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=b"",
        sqrt_ratio_limit=0,
        eth_swap_in_wei=0,
        skip_ahead=0,
        univ4_fee=args.univ4_fee,
        univ4_tick_spacing=args.univ4_tick_spacing,
        univ4_amount_specified=args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
        univ3_pool_cs=univ3_pool_cs,
        univ3_reth_out_wei=args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_limit,
        max_univ3_weth_in_wei=args.max_univ3_weth_in_wei,
    )
    calldata = _encode_calldata(fn)
    zero = "0x" + "00" * 20
    expected_args = encode(
        [_V4V3_SPLIT_TUPLE_TYPE],
        [
            (
                1_760_000_600,
                (zero, reth_cs, 20_500, 205, zero),
                5_084_749_900_694_520_684,
                univ4_sqrt_limit,
                univ3_pool_cs,
                12_319_208_338_431_984_180,
                univ3_sqrt_limit,
                14_600_000_000_000_000_000,
                1,
                _V4V3_SPLIT_BRIBE,
                1,
                [minipool_cs],
            )
        ],
    )
    selector = keccak(_V4V3_SPLIT_FN_SIGNATURE.encode("ascii"))[:4]
    assert calldata == "0x" + (selector + expected_args).hex()

    # Compiled Foundry artifact must match the exact selector and encoding.
    artifacts_dir = Path("contracts/out")
    try:
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir, require_v4v3_split=True)
    except FileNotFoundError:
        return
    artifact_contract = w3.eth.contract(address=executor_cs, abi=abi)
    artifact_fn = _build_atomic_contract_fn(
        artifact_contract,
        executor_mode="atomic_split_univ4_univ3",
        deadline=1_760_000_600,
        reth_cs=reth_cs,
        checksum_minipools=[minipool_cs],
        bribe_wei=_V4V3_SPLIT_BRIBE,
        min_reth_out_wei=1,
        min_net_eth_wei=1,
        pool_config_bytes=b"",
        sqrt_ratio_limit=0,
        eth_swap_in_wei=0,
        skip_ahead=0,
        univ4_fee=args.univ4_fee,
        univ4_tick_spacing=args.univ4_tick_spacing,
        univ4_amount_specified=args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_limit,
        univ3_pool_cs=univ3_pool_cs,
        univ3_reth_out_wei=args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_limit,
        max_univ3_weth_in_wei=args.max_univ3_weth_in_wei,
    )
    assert _encode_calldata(artifact_fn) == calldata


def test_atomic_v4v3_split_cli_defaults_validation_and_report_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UniV4+UniV3 CLI defaults, artifact check, pre-Anvil validation, and report gating."""
    parser = build_arg_parser()
    args = parser.parse_args(["--executor", "atomic_split_univ4_univ3", "--out", "v4v3.json"])
    assert args.executor == "atomic_split_univ4_univ3"
    assert resolve_hardfork(args.executor, args.hardfork) == "osaka"
    assert args.fork_block == 26_701_700
    assert args.minipools == ""
    assert args.univ4_amount_specified == 5_084_749_900_694_520_684
    assert args.univ3_pool.lower() == UNIV3_100_POOL_ADDRESS.lower()
    assert args.weth_address.lower() == WETH_ADDRESS.lower()
    assert args.univ3_reth_out_wei == 12_319_208_338_431_984_180
    assert args.max_univ3_weth_in_wei == 14_600_000_000_000_000_000
    assert args.fund_reth_collateral_wei == 21_000_000_000_000_000_000
    assert args.bribe_wei == 10_000_000_000_000_000

    # Artifact loader enforces executeAtomicBurnUniV4UniV3Split when require_v4v3_split=True.
    bad_art_dir = tmp_path / "bad_v4v3_out"
    bad_art_path = bad_art_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    bad_art_path.parent.mkdir(parents=True, exist_ok=True)
    bad_art_path.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeAtomicBurnEkubo"},
                    {"type": "function", "name": "executeAtomicBurnUniV4"},
                    {"type": "function", "name": "locked_6416899205"},
                    {"type": "function", "name": "unlockCallback"},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="executeAtomicBurnUniV4UniV3Split"):
        load_atomic_executor_artifact(bad_art_dir, require_v4v3_split=True)
    with pytest.raises(ValueError, match="require_v4v3_split"):
        load_atomic_executor_artifact(bad_art_dir, require_v4v3_split=1)  # type: ignore[arg-type]

    # Fail-closed validation runs BEFORE checking local anvil/docker binaries.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    out = tmp_path / "v4v3.json"
    mode = "atomic_split_univ4_univ3"
    zero = "0x" + "00" * 20
    with pytest.raises(ValueError, match="univ3_pool"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, univ3_pool=zero)
    with pytest.raises(ValueError, match="weth_address"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, weth_address=zero)
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, univ3_reth_out_wei=0)
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, max_univ3_weth_in_wei=0)
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, univ4_amount_specified=0)
    assert not out.exists()

    # Report gating for atomic_split_univ4_univ3.
    sender = "0x" + "44" * 20
    pool = UNIV3_100_POOL_ADDRESS

    def _v4v3_exec(**overrides: Any) -> dict[str, Any]:
        ex: dict[str, Any] = {
            "status": 1,
            "coinbase_residual_wei": "0",
            "zero_wei_coinbase_residual": True,
            "zero_inventory_start": True,
            "zero_reth_residual": True,
            "zero_wei_atomic_residual": True,
            "zero_wei_residual": True,
            "tokens_burned_event_verified": True,
            "swap_event_verified": True,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "univ4_swap_event_verified": True,
            "univ3_swap_event_verified": True,
            "dual_venue_swap_events_verified": True,
        }
        ex.update(overrides)
        return ex

    def _report(execution: dict[str, Any]) -> dict[str, Any]:
        return assemble_drill_report(
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            fork_block_number=26_701_700,
            fork_block_hash=_SYNTHETIC_HASH_1,
            fork_block_timestamp=1_760_000_000,
            fork_base_fee_wei=_V4V3_SPLIT_NEXT_BASE_FEE,
            state_block_number=26_701_705,
            target_block=26_701_706,
            next_base_fee_wei=_V4V3_SPLIT_NEXT_BASE_FEE,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            reth_code_sha256="ab" * 32,
            reth_donor=None,
            executor_address=sender,
            minipools=(),
            reth_burn_wei=0,
            bribe_wei=_V4V3_SPLIT_BRIBE,
            policy=PbsBundlePolicy(),
            admitted_scenario={
                "pre_sim_validation": {"admitted": True, "rejection_reasons": []},
                "simulation_verdict": {"admitted": True, "rejection_reasons": []},
                "execution": execution,
            },
            negative_control_a={
                "validation": {
                    "admitted": False,
                    "rejection_reasons": ["fee_cap_exceeds_multiplier"],
                },
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            negative_control_b={
                "execution": {
                    "status": 0,
                    "coinbase_diff_wei": "0",
                    "executor_reth_unchanged": True,
                    "executor_eth_unchanged": True,
                },
                "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
            },
            negative_control_c={
                "validation": {"admitted": False, "rejection_reasons": ["bribe_exceeds_cap"]},
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            executor="atomic_split_univ4_univ3",
            hardfork="osaka",
            synthetic_backrun_collateral_wei=0,
            univ3_pool_address=pool,
            univ3_pool_code_sha256="cd" * 32,
            weth_address=WETH_ADDRESS,
            weth_code_sha256="ef" * 32,
            atomic_inputs={"univ3_pool": pool.lower()},
            redacted_raw_txs=(_SYNTHETIC_TX_1,),
            retrieved_at="2026-12-26T00:00:00+00:00",
        )

    ok = _report(_v4v3_exec())
    assert ok["executor"] == "atomic_split_univ4_univ3"
    assert ok["real_state_only"] is True
    assert ok["fork_provenance"]["univ3_pool_address"] == pool.lower()
    assert ok["fork_provenance"]["weth_address"] == WETH_ADDRESS.lower()
    assert ok["summary"]["all_invariants_passed"] is True
    assert ok["summary"]["single_burn_verified"] is True
    assert ok["summary"]["dual_venue_swap_events_verified"] is True
    assert "tri_venue_swap_events_verified" not in ok["summary"]
    _assert_no_floats(ok)

    for bad in (
        {"tokens_burned_event_count": 2},
        {"single_burn_verified": False},
        {"univ4_swap_event_verified": False},
        {"univ3_swap_event_verified": False},
        {"zero_wei_residual": False},
    ):
        bad_report = _report(_v4v3_exec(**bad))
        assert bad_report["summary"]["admitted_scenario_passed"] is False, bad
        assert bad_report["summary"]["all_invariants_passed"] is False, bad


@pytest.mark.skipif(
    not _has_local_anvil_and_tri_split_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + MockWETH9/V3",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_v4v3_split_e2e() -> None:
    """Exercise all 4 PBS scenarios for 2-venue UniV4+UniV3 split offline on Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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
        mock_reth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        v4_manager = _deploy_test_contract(
            w3, deployer, artifacts_dir, "PoolManager.sol/PoolManager.json", deployer.address
        )
        v4_helper = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )
        mock_weth = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json",
        )
        mock_v3_pool = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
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
        _send_test_call(
            w3,
            deployer,
            v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000),
        )
        _send_test_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        _send_test_call(w3, deployer, mock_reth.functions.mint(mock_v3_pool.address, 100 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send_test_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            ),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 5_000_000_000_000_000_000
        v4v3_bribe = 10_000_000_000_000_000

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_split_univ4_univ3",
            artifacts_dir=artifacts_dir,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            univ3_pool=mock_v3_pool.address,
            weth_address=mock_weth.address,
            minipools=(),
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-1_000_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            univ3_reth_out_wei=2_000_000_000_000_000_000,
            max_univ3_weth_in_wei=3_000_000_000_000_000_000,
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=v4v3_bribe,
        )
        assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report["executor"] == "atomic_split_univ4_univ3"
        assert report["hardfork"] == "osaka"
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is False
        assert report["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report["fork_provenance"]["univ3_pool_address"] == mock_v3_pool.address.lower()
        assert report["fork_provenance"]["weth_address"] == mock_weth.address.lower()
        assert int(mock_ekubo.functions.lockCallCount().call()) == 0

        summary = report["summary"]
        assert summary["all_invariants_passed"] is True
        assert summary["zero_inventory_atomic_start"] is True
        assert summary["zero_wei_atomic_residual"] is True
        assert summary["single_burn_verified"] is True
        assert summary["dual_venue_swap_events_verified"] is True
        assert summary["negative_control_c_blocked"] is True
        assert "tri_venue_swap_events_verified" not in summary

        s1 = report["scenarios"]["admitted_pbs_bundle"]
        ex = s1["execution"]
        assert s1["path"] == "executeAtomicBurnUniV4UniV3Split"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["simulation_verdict"]["rejection_reasons"] == []
        assert ex["status"] == 1
        assert ex["executor_eth_before_wei"] == "0"
        assert ex["executor_reth_before_wei"] == "0"
        assert ex["executor_reth_after_wei"] == "0"
        assert ex["coinbase_residual_wei"] == "0"
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ3_swap_event_verified"] is True
        assert ex["dual_venue_swap_events_verified"] is True
        assert "ekubo_swap_event_verified" not in ex
        assert "ekubo_reth_swapped_wei" not in ex
        assert "tri_venue_swap_events_verified" not in ex
        assert int(ex["reth_burned_wei"]) == (
            int(ex["univ4_reth_swapped_wei"]) + int(ex["univ3_reth_swapped_wei"])
        )
        assert int(ex["eth_owed_wei"]) == (
            int(ex["univ4_eth_owed_wei"]) + int(ex["univ3_weth_owed_wei"])
        )
        assert ex["univ3_reth_swapped_wei"] == "2000000000000000000"
        assert ex["zero_wei_residual"] is True
        assert ex["log_eth_residual_wei"] == "0"
        assert ex["log_reth_residual_wei"] == "0"

        s2 = report["scenarios"]["negative_control_a_bid_explosion"]
        assert s2["validation"]["admitted"] is False
        assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
        assert s2["executed_on_fork"] is False

        s3 = report["scenarios"]["negative_control_b_zero_revert"]
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert s3["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        s4 = report["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Atomic ETH -> wstETH -> rETH two-hop (`atomic_wsteth_two_hop`) tests
# ---------------------------------------------------------------------------

# Wave 23 Aleph Osaka live mainnet block 26,715,160 exact 0-wei verified vector (271,555 gas).
_TWOHOP_RETH_OUT = 100_000_000_000_000_000  # 0.1 rETH
_TWOHOP_WSTETH_AMT = 93_675_814_155_022_901
_TWOHOP_ETH_OWED = 117_294_420_895_957_156
_TWOHOP_ETH_REDEEMED = 117_855_814_118_077_132
_TWOHOP_GROSS = _TWOHOP_ETH_REDEEMED - _TWOHOP_ETH_OWED  # 561,393,222,119,976 wei
_TWOHOP_BRIBE = 100_000_000_000_000  # 0.0001 ETH
_TWOHOP_NEXT_BASE_FEE = 100_000_000
_TWOHOP_MAX_FEE = 112_500_000
_TWOHOP_GAS_USED = 271_555
_TWOHOP_TX_GAS_FEE = _TWOHOP_GAS_USED * _TWOHOP_NEXT_BASE_FEE
_TWOHOP_MAX_ETH_OWED = 200_000_000_000_000_000
_TWOHOP_SQRT_RATIO_LIMIT = 0x00000000400065A8177FAE27
_TWOHOP_UNIV4_SQRT_PRICE_LIMIT = 4_295_128_740


def _has_local_anvil_and_twohop_artifacts(artifacts_dir: Path = Path("contracts/out")) -> bool:
    if not _has_local_anvil_and_atomic_artifacts(artifacts_dir):
        return False
    twohop_required = (artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",)
    if not all(path.is_file() for path in twohop_required):
        return False
    try:
        load_atomic_executor_artifact(artifacts_dir, require_wsteth_two_hop=True)
    except FileNotFoundError, ValueError:
        return False
    return True


def _sample_twohop_intent(**overrides: Any) -> WstethTwoHopBurnIntent:
    params: dict[str, Any] = {
        "deadline": 1_800_000_000,
        "ekubo_pool_config": DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        "ekubo_sqrt_ratio_limit": _TWOHOP_SQRT_RATIO_LIMIT,
        "ekubo_skip_ahead": 0,
        "univ4_currency0": WSTETH_ADDRESS,
        "univ4_currency1": ROCKET_TOKEN_RETH_ADDRESS,
        "univ4_fee": DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        "univ4_tick_spacing": DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        "reth_out_wei": _TWOHOP_RETH_OUT,
        "univ4_sqrt_price_limit_x96": _TWOHOP_UNIV4_SQRT_PRICE_LIMIT,
        "max_eth_owed_wei": _TWOHOP_MAX_ETH_OWED,
        "min_reth_out_wei": 1,
        "bribe_wei": _TWOHOP_BRIBE,
        "min_net_eth_wei": 1,
        "minipools": (),
    }
    params.update(overrides)
    return WstethTwoHopBurnIntent(**params)


def _twohop_envelope(**overrides: Any) -> PbsBundleEnvelope:
    intent = _sample_twohop_intent()
    kwargs: dict[str, Any] = {
        "raw_txs": (_SYNTHETIC_TX_1,),
        "target_block": 26_715_161,
        "state_block_number": 26_715_160,
        "min_timestamp": 1_760_000_000,
        "max_timestamp": 1_760_000_024,
        "expected_gross_wei": _TWOHOP_GROSS,
        "max_fee_per_gas_wei": _TWOHOP_MAX_FEE,
        "max_priority_fee_per_gas_wei": 0,
        "gas_limit": 1_000_000,
        "builder_targets": ("titan", "beaverbuild", "flashbots"),
    }
    intent_overrides: dict[str, Any] = {}
    if "expected_bribe_wei" in overrides:
        bribe = overrides.pop("expected_bribe_wei")
        intent_overrides["bribe_wei"] = bribe
        if type(bribe) is int and bribe > DEFAULT_MAX_BRIBE_WEI:
            intent_overrides["max_bribe_wei"] = bribe
    if intent_overrides:
        intent = _sample_twohop_intent(**intent_overrides)
    kwargs.update(overrides)
    return build_wsteth_two_hop_bundle_envelope(intent, **kwargs)


def _twohop_sim_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "status": 1,
        "reverting": False,
        "coinbase_diff_wei": _TWOHOP_BRIBE,
        "gas_used": _TWOHOP_GAS_USED,
        "eth_received_wei": _TWOHOP_GROSS,
        "bribe_wei": _TWOHOP_BRIBE,
        "tx_gas_fee_wei": _TWOHOP_TX_GAS_FEE,
        "tx_hash": _SYNTHETIC_HASH_2,
        "executor_eth_before_wei": 0,
        "executor_reth_before_wei": 0,
        "executor_eth_after_wei": _TWOHOP_GROSS - _TWOHOP_BRIBE,
        "executor_reth_after_wei": 0,
        "eth_redeemed_wei": _TWOHOP_ETH_REDEEMED,
        "eth_owed_wei": _TWOHOP_ETH_OWED,
        "gross_profit_wei": _TWOHOP_GROSS,
        "tokens_burned_event_count": 1,
        "univ4_reth_swapped_wei": _TWOHOP_RETH_OUT,
        "ekubo_swap_event_verified": True,
        "univ4_swap_event_verified": True,
        "single_burn_verified": True,
        "executor_wsteth_before_wei": 0,
        "executor_wsteth_after_wei": 0,
        "ekubo_wsteth_out_wei": _TWOHOP_WSTETH_AMT,
        "univ4_wsteth_in_wei": _TWOHOP_WSTETH_AMT,
        "wsteth_transfer_wei": _TWOHOP_WSTETH_AMT,
        "wsteth_transfer_event_verified": True,
        "wsteth_conservation_verified": True,
    }
    fields.update(overrides)
    return fields


def _reconcile_twohop(**overrides: Any) -> tuple[str, ...]:
    verdict = reconcile_bundle_simulation(
        _twohop_envelope(),
        BundleSimulationResult(**_twohop_sim_fields(**overrides)),
        policy=PbsBundlePolicy(),
        executor_mode="atomic_wsteth_two_hop",
    )
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False
    return verdict.rejection_reasons


def test_atomic_wsteth_two_hop_mode_constants_intent_bounds_and_calldata_abi_parity() -> None:
    """Two-hop mode is atomic, enforces strict Solidity bounds, and matches ABI bit-for-bit."""
    assert WSTETH_TWO_HOP_EXECUTOR_MODE == "atomic_wsteth_two_hop"
    assert WSTETH_TWO_HOP_EXECUTOR_MODE in ALLOWED_EXECUTOR_MODES
    assert WSTETH_TWO_HOP_EXECUTOR_MODE in ATOMIC_EXECUTOR_MODES
    assert len(ALLOWED_EXECUTOR_MODES) == 8
    assert len(ATOMIC_EXECUTOR_MODES) == 7
    assert WSTETH_TWO_HOP_MAX_INT128 == (1 << 127) - 1

    expected_sig = (
        "executeAtomicBurnWstethTwoHop("
        "(uint64,bytes32,uint96,uint32,(address,address,uint24,int24,address),"
        "uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
    )
    assert expected_sig == WSTETH_TWO_HOP_FUNCTION_SIGNATURE
    expected_selector = keccak(expected_sig.encode("ascii"))[:4]
    assert "0x" + expected_selector.hex() == WSTETH_TWO_HOP_FUNCTION_SELECTOR

    minipool = "0x" + "44" * 20
    intent = _sample_twohop_intent(minipools=(minipool,))
    assert intent.shadow_only is True
    assert intent.execution_eligible is False
    assert intent.release_permitted is False

    calldata = encode_wsteth_two_hop_burn_calldata(intent)
    zero = "0x" + "00" * 20
    manual_args = encode(
        [WSTETH_TWO_HOP_TUPLE_ABI_TYPE],
        [
            (
                intent.deadline,
                bytes.fromhex(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG[2:]),
                _TWOHOP_SQRT_RATIO_LIMIT,
                0,
                (
                    Web3.to_checksum_address(WSTETH_ADDRESS),
                    Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
                    100,
                    1,
                    zero,
                ),
                _TWOHOP_RETH_OUT,
                _TWOHOP_UNIV4_SQRT_PRICE_LIMIT,
                _TWOHOP_MAX_ETH_OWED,
                1,
                _TWOHOP_BRIBE,
                1,
                [Web3.to_checksum_address(minipool)],
            )
        ],
    )
    assert calldata == "0x" + (expected_selector + manual_args).hex()

    # Exact parity against compiled Foundry artifact `OasisAtomicRethBurnExecutor.json`.
    artifacts_dir = Path("contracts/out")
    if (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    ).is_file():
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir, require_wsteth_two_hop=True)
        w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
        executor_cs = Web3.to_checksum_address("0x" + "33" * 20)
        contract = w3.eth.contract(address=executor_cs, abi=abi)
        fn = _build_atomic_contract_fn(
            contract,
            executor_mode="atomic_wsteth_two_hop",
            deadline=intent.deadline,
            reth_cs=Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            checksum_minipools=[Web3.to_checksum_address(minipool)],
            bribe_wei=_TWOHOP_BRIBE,
            min_reth_out_wei=1,
            min_net_eth_wei=1,
            pool_config_bytes=b"",
            sqrt_ratio_limit=_TWOHOP_SQRT_RATIO_LIMIT,
            eth_swap_in_wei=0,
            skip_ahead=0,
            univ4_fee=0,
            univ4_tick_spacing=0,
            univ4_amount_specified=0,
            univ4_sqrt_price_limit_x96=_TWOHOP_UNIV4_SQRT_PRICE_LIMIT,
            wsteth_cs=Web3.to_checksum_address(WSTETH_ADDRESS),
            twohop_ekubo_pool_config_bytes=bytes.fromhex(
                DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG[2:]
            ),
            twohop_univ4_fee=100,
            twohop_univ4_tick_spacing=1,
            twohop_reth_out_wei=_TWOHOP_RETH_OUT,
            twohop_max_eth_owed_wei=_TWOHOP_MAX_ETH_OWED,
        )
        assert _encode_calldata(fn).lower() == calldata

    # Exhaustive fail-closed bounds checks on WstethTwoHopBurnIntent.
    bad_value_cases: list[tuple[str, dict[str, Any]]] = [
        ("deadline", {"deadline": 0}),
        ("deadline", {"deadline": (1 << 64)}),
        ("ekubo_pool_config", {"ekubo_pool_config": "0x" + "00" * 32}),
        (
            "extension",
            {
                "ekubo_pool_config": (
                    "0x0000000000000000000000000000000000000001000346dc5d63886680000064"
                )
            },
        ),
        ("ekubo_pool_config", {"ekubo_pool_config": "0x1234"}),
        ("ekubo_sqrt_ratio_limit", {"ekubo_sqrt_ratio_limit": 0}),
        ("ekubo_sqrt_ratio_limit", {"ekubo_sqrt_ratio_limit": (1 << 96)}),
        ("ekubo_skip_ahead", {"ekubo_skip_ahead": -1}),
        ("ekubo_skip_ahead", {"ekubo_skip_ahead": (1 << 31)}),
        ("univ4_currency0", {"univ4_currency0": zero}),
        ("univ4_currency0", {"univ4_currency0": "0x" + "11" * 20}),
        ("univ4_currency1", {"univ4_currency1": "0x" + "99" * 20}),
        (
            "strictly less",
            {
                "wsteth_address": ROCKET_TOKEN_RETH_ADDRESS,
                "univ4_currency0": ROCKET_TOKEN_RETH_ADDRESS,
            },
        ),
        ("univ4_hooks", {"univ4_hooks": "0x" + "22" * 20}),
        ("univ4_fee", {"univ4_fee": -1}),
        ("univ4_fee", {"univ4_fee": 1_000_001}),
        ("univ4_tick_spacing", {"univ4_tick_spacing": 0}),
        ("univ4_tick_spacing", {"univ4_tick_spacing": 32_768}),
        ("reth_out_wei", {"reth_out_wei": 0}),
        ("reth_out_wei", {"reth_out_wei": (1 << 127)}),
        ("univ4_sqrt_price_limit_x96", {"univ4_sqrt_price_limit_x96": 4_295_128_739}),
        ("max_eth_owed_wei", {"max_eth_owed_wei": 0}),
        ("max_eth_owed_wei", {"max_eth_owed_wei": (1 << 256)}),
        ("bribe_wei", {"bribe_wei": DEFAULT_MAX_BRIBE_WEI + 1}),
        ("bribe_wei", {"bribe_wei": -1}),
        ("min_net_eth_wei", {"min_net_eth_wei": 0}),
        ("minipools", {"minipools": (zero,)}),
        ("minipools", {"minipools": tuple(f"0x{i:040x}" for i in range(1, 10))}),
        ("shadow_only", {"shadow_only": False}),
        ("execution_eligible", {"execution_eligible": True}),
        ("release_permitted", {"release_permitted": True}),
    ]
    for pattern, override in bad_value_cases:
        with pytest.raises(ValueError, match=pattern):
            _sample_twohop_intent(**override)

    # Strict int/bool rejection (no floats, bools, or numeric strings).
    for override in (
        {"reth_out_wei": True},
        {"reth_out_wei": 1.5},
        {"max_eth_owed_wei": "200000000000000000"},
        {"univ4_fee": 100.0},
        {"minipools": [minipool]},
    ):
        with pytest.raises(TypeError):
            _sample_twohop_intent(**override)

    # Defense-in-depth against forged object.__new__(WstethTwoHopBurnIntent).
    forged = object.__new__(WstethTwoHopBurnIntent)
    for field_name in (
        "deadline",
        "ekubo_pool_config",
        "ekubo_sqrt_ratio_limit",
        "ekubo_skip_ahead",
        "univ4_currency0",
        "univ4_currency1",
        "univ4_fee",
        "univ4_tick_spacing",
        "reth_out_wei",
        "univ4_sqrt_price_limit_x96",
        "max_eth_owed_wei",
        "min_reth_out_wei",
        "bribe_wei",
        "min_net_eth_wei",
        "minipools",
        "univ4_hooks",
        "wsteth_address",
        "reth_address",
        "max_bribe_wei",
        "shadow_only",
        "execution_eligible",
        "release_permitted",
    ):
        object.__setattr__(forged, field_name, getattr(intent, field_name))
    object.__setattr__(forged, "execution_eligible", True)
    with pytest.raises(ValueError, match="execution_eligible"):
        encode_wsteth_two_hop_burn_calldata(forged)
    with pytest.raises(ValueError, match="execution_eligible"):
        build_wsteth_two_hop_bundle_envelope(
            forged,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_715_161,
            state_block_number=26_715_160,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=_TWOHOP_GROSS,
            max_fee_per_gas_wei=_TWOHOP_MAX_FEE,
        )


def test_atomic_wsteth_two_hop_envelope_sanitized_payloads_and_reconciliation() -> None:
    """Two-hop envelope redacts raw txs and reconciles 0-wei 3-asset conservation strictly."""
    policy = PbsBundlePolicy()
    env = _twohop_envelope()
    assert env.executor_mode == "atomic_wsteth_two_hop"
    assert env.shadow_only is True
    assert env.execution_eligible is False
    assert env.release_permitted is False

    # Policy check inside build_wsteth_two_hop_bundle_envelope rejects bribe above policy cap.
    high_bribe_intent = _sample_twohop_intent(
        bribe_wei=policy.max_bribe_wei + 1,
        max_bribe_wei=policy.max_bribe_wei + 1,
    )
    with pytest.raises(ValueError, match=r"policy\.max_bribe_wei"):
        build_wsteth_two_hop_bundle_envelope(
            high_bribe_intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_715_161,
            state_block_number=26_715_160,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=_TWOHOP_GROSS,
            max_fee_per_gas_wei=_TWOHOP_MAX_FEE,
            policy=policy,
        )

    # Canonical sanitized eth_callBundle / mev_simBundle payloads redact ALL raw signed tx bytes.
    call_payload = build_eth_call_bundle_payload(env, request_id=11)
    sim_payload = build_mev_sim_bundle_payload(env, request_id=12)
    call_redacted = summarize_simulation_payload_redacted(call_payload)
    sim_redacted = summarize_simulation_payload_redacted(sim_payload)
    assert call_redacted["raw_txs_redacted"] is True
    assert sim_redacted["raw_txs_redacted"] is True
    assert call_redacted["payload_sha256"] == sha256_hex(canonical_json(call_payload))
    assert sim_redacted["payload_sha256"] == sha256_hex(canonical_json(sim_payload))
    serialized = canonical_json({"call": call_redacted, "sim": sim_redacted}).decode("utf-8")
    assert _SYNTHETIC_TX_1 not in serialized
    assert _SYNTHETIC_TX_1[2:] not in serialized
    _assert_no_floats(call_redacted)
    _assert_no_floats(sim_redacted)

    # Pre-simulation validation enforces 0-wei ETH/rETH/wstETH inventory and policy caps.
    ok_pre = validate_pbs_bundle_envelope(
        env,
        _TWOHOP_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_wsteth_two_hop",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_wsteth_before_wei=0,
    )
    assert ok_pre.admitted is True
    assert ok_pre.rejection_reasons == ()

    nonzero_inv = validate_pbs_bundle_envelope(
        env,
        _TWOHOP_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_wsteth_two_hop",
        executor_eth_before_wei=1,
        executor_reth_before_wei=1,
        executor_wsteth_before_wei=1,
    )
    assert nonzero_inv.admitted is False
    assert {
        "non_zero_atomic_eth_inventory",
        "non_zero_atomic_reth_inventory",
        "non_zero_atomic_wsteth_inventory",
    }.issubset(set(nonzero_inv.rejection_reasons))

    exploded = validate_pbs_bundle_envelope(
        _twohop_envelope(max_fee_per_gas_wei=10 * _TWOHOP_NEXT_BASE_FEE),
        _TWOHOP_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_wsteth_two_hop",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_wsteth_before_wei=0,
    )
    assert "fee_cap_exceeds_multiplier" in exploded.rejection_reasons

    over_bribe = validate_pbs_bundle_envelope(
        _twohop_envelope(expected_bribe_wei=policy.max_bribe_wei + 1),
        _TWOHOP_NEXT_BASE_FEE,
        policy,
        executor_mode="atomic_wsteth_two_hop",
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_wsteth_before_wei=0,
    )
    assert "bribe_exceeds_cap" in over_bribe.rejection_reasons

    mismatch = validate_pbs_bundle_envelope(
        env, _TWOHOP_NEXT_BASE_FEE, policy, executor_mode="atomic_ekubo"
    )
    assert "executor_mode_mismatch" in mismatch.rejection_reasons

    # Post-simulation reconciliation admits clean 271,555-gas Wave 23 vector.
    raw_json = json.dumps(_twohop_sim_fields())
    sim = parse_bundle_simulation_result(raw_json)
    assert sim.executor_wsteth_before_wei == 0
    assert sim.executor_wsteth_after_wei == 0
    assert sim.ekubo_wsteth_out_wei == _TWOHOP_WSTETH_AMT
    assert sim.univ4_wsteth_in_wei == _TWOHOP_WSTETH_AMT
    assert sim.wsteth_transfer_wei == _TWOHOP_WSTETH_AMT
    assert sim.wsteth_transfer_event_verified is True
    assert sim.wsteth_conservation_verified is True
    assert sim.ekubo_reth_swapped_wei is None

    verdict = reconcile_bundle_simulation(
        env, sim, policy=policy, executor_mode="atomic_wsteth_two_hop"
    )
    assert verdict.admitted is True
    assert verdict.rejection_reasons == ()
    assert verdict.coinbase_residual_wei == 0
    assert verdict.net_profit_wei == _TWOHOP_GROSS - _TWOHOP_BRIBE - _TWOHOP_TX_GAS_FEE
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False

    # Rejects floats in JSON.
    with pytest.raises(ValueError, match="float"):
        parse_bundle_simulation_result(
            raw_json.replace(f"{_TWOHOP_WSTETH_AMT}", f"{_TWOHOP_WSTETH_AMT}.5", 1)
        )

    # Every fail-closed two-hop conservation, residual, event, and unit-isolation breach.
    assert "two_hop_wsteth_balance_missing" in _reconcile_twohop(executor_wsteth_before_wei=None)
    assert "two_hop_non_zero_wsteth_inventory_start" in _reconcile_twohop(
        executor_wsteth_before_wei=1
    )
    assert "two_hop_wsteth_post_balance_missing" in _reconcile_twohop(
        executor_wsteth_after_wei=None
    )
    assert "two_hop_non_zero_wsteth_residual" in _reconcile_twohop(executor_wsteth_after_wei=1)
    assert "two_hop_burn_event_missing" in _reconcile_twohop(tokens_burned_event_count=0)
    assert "two_hop_burn_event_missing" in _reconcile_twohop(tokens_burned_event_count=None)
    assert "two_hop_multiple_burns_detected" in _reconcile_twohop(tokens_burned_event_count=2)
    assert "two_hop_single_burn_unverified" in _reconcile_twohop(single_burn_verified=False)
    assert "two_hop_ekubo_swap_event_unverified" in _reconcile_twohop(
        ekubo_swap_event_verified=False
    )
    assert "two_hop_univ4_swap_event_unverified" in _reconcile_twohop(
        univ4_swap_event_verified=False
    )
    assert "two_hop_wsteth_transfer_event_unverified" in _reconcile_twohop(
        wsteth_transfer_event_verified=False
    )
    assert "two_hop_wsteth_conservation_unverified" in _reconcile_twohop(
        wsteth_conservation_verified=False
    )
    assert "two_hop_wsteth_amounts_missing" in _reconcile_twohop(wsteth_transfer_wei=None)
    assert "two_hop_wsteth_amount_non_positive" in _reconcile_twohop(ekubo_wsteth_out_wei=0)
    assert "two_hop_wsteth_conservation_mismatch" in _reconcile_twohop(
        wsteth_transfer_wei=_TWOHOP_WSTETH_AMT - 1
    )
    assert "two_hop_univ4_reth_leg_empty" in _reconcile_twohop(univ4_reth_swapped_wei=0)
    assert "two_hop_ekubo_reth_field_unexpected" in _reconcile_twohop(ekubo_reth_swapped_wei=1)
    assert "tri_split_fields_unexpected" in _reconcile_twohop(univ3_reth_swapped_wei=1)
    assert "coinbase_diff_mismatch" in _reconcile_twohop(coinbase_diff_wei=_TWOHOP_BRIBE + 1)
    assert "non_zero_atomic_reth_residual" in _reconcile_twohop(executor_reth_after_wei=1)

    # Two-hop fields leaking into another atomic mode fail closed.
    ekubo_env = _sample_envelope(
        executor_mode="atomic_ekubo",
        expected_gross_wei=_TWOHOP_GROSS,
        expected_bribe_wei=_TWOHOP_BRIBE,
        max_fee_per_gas_wei=_TWOHOP_MAX_FEE,
    )
    leaked_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=_TWOHOP_BRIBE,
        gas_used=_TWOHOP_GAS_USED,
        eth_received_wei=_TWOHOP_GROSS,
        bribe_wei=_TWOHOP_BRIBE,
        tx_gas_fee_wei=_TWOHOP_TX_GAS_FEE,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_eth_after_wei=_TWOHOP_GROSS - _TWOHOP_BRIBE,
        executor_reth_after_wei=0,
        eth_redeemed_wei=_TWOHOP_ETH_REDEEMED,
        eth_owed_wei=_TWOHOP_ETH_OWED,
        gross_profit_wei=_TWOHOP_GROSS,
        wsteth_transfer_wei=_TWOHOP_WSTETH_AMT,
    )
    leaked_verdict = reconcile_bundle_simulation(
        ekubo_env, leaked_sim, policy=policy, executor_mode="atomic_ekubo"
    )
    assert leaked_verdict.admitted is False
    assert "two_hop_fields_unexpected" in leaked_verdict.rejection_reasons

    # Clean revert rejects with tx_reverted without spurious two_hop event errors.
    reverted = _reconcile_twohop(
        status=0,
        reverting=True,
        coinbase_diff_wei=0,
        eth_received_wei=0,
        bribe_wei=0,
        executor_eth_after_wei=0,
        eth_redeemed_wei=0,
        eth_owed_wei=0,
        gross_profit_wei=0,
        tokens_burned_event_count=0,
        univ4_reth_swapped_wei=0,
        ekubo_swap_event_verified=False,
        univ4_swap_event_verified=False,
        single_burn_verified=False,
        ekubo_wsteth_out_wei=0,
        univ4_wsteth_in_wei=0,
        wsteth_transfer_wei=0,
        wsteth_transfer_event_verified=False,
        wsteth_conservation_verified=False,
    )
    assert "tx_reverted" in reverted
    assert "bundle_reverting" in reverted
    assert not any(reason.startswith("two_hop_") for reason in reverted)


def test_atomic_wsteth_two_hop_cli_defaults_pool_ids_validation_and_report_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-hop CLI defaults, cryptographic pool IDs, event decoders, and report gating."""
    # Verify exact keccak256 mainnet pool IDs.
    derived_ekubo = derive_ekubo_pool_id(
        token1=WSTETH_ADDRESS,
        pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    )
    assert derived_ekubo == EKUBO_ETH_WSTETH_POOL_ID
    assert derived_ekubo.startswith("0xb89fdd4f")
    assert derived_ekubo.endswith("441f31a1")

    derived_v4 = derive_univ4_pool_id(
        currency0=WSTETH_ADDRESS,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        fee=100,
        tick_spacing=1,
    )
    assert derived_v4 == UNIV4_WSTETH_RETH_POOL_ID
    assert derived_v4.startswith("0xf24af07c")
    assert derived_v4.endswith("095b4f4d")

    with pytest.raises(ValueError, match="currency0 < currency1"):
        derive_univ4_pool_id(
            currency0=ROCKET_TOKEN_RETH_ADDRESS,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            fee=100,
            tick_spacing=1,
        )

    # CLI defaults for `--executor atomic_wsteth_two_hop`.
    parser = build_arg_parser()
    args = parser.parse_args(["--executor", "atomic_wsteth_two_hop", "--out", "twohop.json"])
    assert args.executor == "atomic_wsteth_two_hop"
    assert resolve_hardfork(args.executor, args.hardfork) == "osaka"
    assert args.fork_block == 26_715_160
    assert args.minipools == ""
    assert args.wsteth_address.lower() == WSTETH_ADDRESS.lower()
    assert args.twohop_ekubo_pool_config == DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG
    assert args.twohop_univ4_fee == 100
    assert args.twohop_univ4_tick_spacing == 1
    assert args.twohop_reth_out_wei == 100_000_000_000_000_000
    assert args.twohop_max_eth_owed_wei == 200_000_000_000_000_000
    assert args.fund_reth_collateral_wei == 200_000_000_000_000_000
    assert args.bribe_wei == 100_000_000_000_000

    # Custom CLI overrides parse cleanly.
    override_args = parser.parse_args(
        [
            "--executor",
            "atomic_wsteth_two_hop",
            "--twohop-reth-out-wei",
            "500000000000000000",
            "--twohop-max-eth-owed-wei",
            "700000000000000000",
            "--twohop-univ4-fee",
            "2500",
            "--twohop-univ4-tick-spacing",
            "25",
            "--twohop-ekubo-pool-config",
            DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
            "--wsteth-address",
            WSTETH_ADDRESS,
            "--fund-reth-collateral-wei",
            "0",
            "--out",
            "twohop_custom.json",
        ]
    )
    assert override_args.twohop_reth_out_wei == 500_000_000_000_000_000
    assert override_args.twohop_max_eth_owed_wei == 700_000_000_000_000_000
    assert override_args.twohop_univ4_fee == 2500
    assert override_args.twohop_univ4_tick_spacing == 25
    assert override_args.fund_reth_collateral_wei == 0

    # Artifact loader enforces two-hop functions when require_wsteth_two_hop=True.
    bad_art_dir = tmp_path / "bad_twohop_out"
    bad_art_path = bad_art_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    bad_art_path.parent.mkdir(parents=True, exist_ok=True)
    bad_art_path.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeAtomicBurnEkubo"},
                    {"type": "function", "name": "executeAtomicBurnUniV4"},
                    {"type": "function", "name": "locked_6416899205"},
                    {"type": "function", "name": "unlockCallback"},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="executeAtomicBurnWstethTwoHop"):
        load_atomic_executor_artifact(bad_art_dir, require_wsteth_two_hop=True)
    with pytest.raises(ValueError, match="require_wsteth_two_hop"):
        load_atomic_executor_artifact(bad_art_dir, require_wsteth_two_hop=1)  # type: ignore[arg-type]

    # Fail-closed validation runs BEFORE checking local anvil/docker binaries.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    out = tmp_path / "twohop.json"
    mode = "atomic_wsteth_two_hop"
    zero = "0x" + "00" * 20
    with pytest.raises(ValueError, match="wsteth_address"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, wsteth_address=zero)
    with pytest.raises(ValueError, match="extension"):
        run_pbs_bundle_fork_drill(
            out_path=out,
            executor=mode,
            twohop_ekubo_pool_config=(
                "0x0000000000000000000000000000000000000001000346dc5d63886680000064"
            ),
        )
    with pytest.raises(ValueError, match="skip_ahead"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, skip_ahead=(1 << 31))
    with pytest.raises(ValueError, match="twohop_univ4_fee"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, twohop_univ4_fee=1_000_001)
    with pytest.raises(ValueError, match="twohop_univ4_tick_spacing"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, twohop_univ4_tick_spacing=0)
    with pytest.raises(ValueError, match="twohop_reth_out_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, twohop_reth_out_wei=0)
    with pytest.raises(ValueError, match="twohop_reth_out_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, twohop_reth_out_wei=(1 << 127))
    with pytest.raises(ValueError, match="twohop_max_eth_owed_wei"):
        run_pbs_bundle_fork_drill(out_path=out, executor=mode, twohop_max_eth_owed_wei=0)
    assert not out.exists()

    # Event extraction for Ekubo expected_pool_id & direct ERC-20 wstETH Transfer.
    sender = "0x" + "55" * 20
    ekubo_data = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(EKUBO_ETH_WSTETH_POOL_ID[2:])
        + _TWOHOP_ETH_OWED.to_bytes(16, "big", signed=True)
        + (-_TWOHOP_WSTETH_AMT).to_bytes(16, "big", signed=True)
        + b"\x00" * 32
    )
    ekubo_log = {"address": EKUBO_CORE_ADDRESS, "topics": [], "data": "0x" + ekubo_data.hex()}
    decoded_ekubo = extract_ekubo_swap_event(
        [ekubo_log],
        expected_ekubo_address=EKUBO_CORE_ADDRESS,
        expected_sender=sender,
        expected_pool_id=EKUBO_ETH_WSTETH_POOL_ID,
    )
    assert decoded_ekubo is not None
    assert decoded_ekubo["pool_id_matches"] is True
    assert decoded_ekubo["is_known_eth_wsteth_pool"] is True
    assert (
        extract_ekubo_swap_event(
            [ekubo_log],
            expected_ekubo_address=EKUBO_CORE_ADDRESS,
            expected_sender=sender,
            expected_pool_id=EKUBO_ETH_RETH_POOL_ID,
        )
        is None
    )

    topic_ekubo = "0x" + ("0" * 24) + EKUBO_CORE_ADDRESS[2:]
    topic_v4 = "0x" + ("0" * 24) + UNIV4_POOL_MANAGER_ADDRESS[2:]
    transfer_log = {
        "address": WSTETH_ADDRESS,
        "topics": [ERC20_TRANSFER_TOPIC0, topic_ekubo, topic_v4],
        "data": "0x" + encode(["uint256"], [_TWOHOP_WSTETH_AMT]).hex(),
    }
    decoded_transfer = extract_erc20_transfer_event(
        [transfer_log],
        expected_token_address=WSTETH_ADDRESS,
        expected_from=EKUBO_CORE_ADDRESS,
        expected_to=UNIV4_POOL_MANAGER_ADDRESS,
    )
    assert decoded_transfer == {
        "token": WSTETH_ADDRESS.lower(),
        "from": EKUBO_CORE_ADDRESS.lower(),
        "to": UNIV4_POOL_MANAGER_ADDRESS.lower(),
        "amount_wei": _TWOHOP_WSTETH_AMT,
    }
    with pytest.raises(ValueError, match="Transfer data length"):
        extract_erc20_transfer_event(
            [{**transfer_log, "data": "0x" + "00" * 64}],
            expected_token_address=WSTETH_ADDRESS,
            expected_from=EKUBO_CORE_ADDRESS,
            expected_to=UNIV4_POOL_MANAGER_ADDRESS,
        )

    # Report gating for atomic_wsteth_two_hop.
    def _twohop_exec(**overrides: Any) -> dict[str, Any]:
        ex: dict[str, Any] = {
            "status": 1,
            "coinbase_residual_wei": "0",
            "zero_wei_coinbase_residual": True,
            "zero_inventory_start": True,
            "zero_reth_residual": True,
            "zero_wsteth_residual": True,
            "zero_wei_atomic_residual": True,
            "zero_wei_residual": True,
            "tokens_burned_event_verified": True,
            "swap_event_verified": True,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "ekubo_swap_event_verified": True,
            "univ4_swap_event_verified": True,
            "wsteth_transfer_event_verified": True,
            "wsteth_conservation_verified": True,
        }
        ex.update(overrides)
        return ex

    def _report(
        execution: dict[str, Any],
        *,
        synthetic_wei: int = 200_000_000_000_000_000,
        neg_c_onchain_ok: bool = True,
        include_neg_d: bool = True,
    ) -> dict[str, Any]:
        neg_d = (
            {
                "execution": {
                    "status": 0,
                    "coinbase_diff_wei": "0",
                    "executor_reth_unchanged": True,
                    "executor_eth_unchanged": True,
                    "executor_wsteth_unchanged": True,
                },
                "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
            }
            if include_neg_d
            else None
        )
        return assemble_drill_report(
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            fork_block_number=26_715_160,
            fork_block_hash=_SYNTHETIC_HASH_1,
            fork_block_timestamp=1_760_000_000,
            fork_base_fee_wei=_TWOHOP_NEXT_BASE_FEE,
            state_block_number=26_715_165,
            target_block=26_715_166,
            next_base_fee_wei=_TWOHOP_NEXT_BASE_FEE,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            reth_code_sha256="ab" * 32,
            reth_donor=None,
            executor_address=sender,
            minipools=(),
            reth_burn_wei=0,
            bribe_wei=_TWOHOP_BRIBE,
            policy=PbsBundlePolicy(),
            admitted_scenario={
                "pre_sim_validation": {"admitted": True, "rejection_reasons": []},
                "simulation_verdict": {"admitted": True, "rejection_reasons": []},
                "execution": execution,
            },
            negative_control_a={
                "validation": {
                    "admitted": False,
                    "rejection_reasons": ["fee_cap_exceeds_multiplier"],
                },
                "executed_on_fork": False,
                "blocked_before_simulation": True,
            },
            negative_control_b={
                "execution": {
                    "status": 0,
                    "coinbase_diff_wei": "0",
                    "executor_reth_unchanged": True,
                    "executor_eth_unchanged": True,
                    "executor_wsteth_unchanged": True,
                },
                "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
            },
            negative_control_c={
                "validation": {"admitted": False, "rejection_reasons": ["bribe_exceeds_cap"]},
                "executed_on_fork": False,
                "blocked_before_simulation": True,
                "onchain_bribe_cap_revert_verified": neg_c_onchain_ok,
            },
            negative_control_d=neg_d,
            executor="atomic_wsteth_two_hop",
            hardfork="osaka",
            synthetic_backrun_collateral_wei=synthetic_wei,
            wsteth_address=WSTETH_ADDRESS,
            wsteth_code_sha256="ef" * 32,
            atomic_inputs={"wsteth_address": WSTETH_ADDRESS.lower()},
            redacted_raw_txs=(_SYNTHETIC_TX_1,),
            retrieved_at="2026-12-29T00:00:00+00:00",
        )

    ok_syn = _report(_twohop_exec(), synthetic_wei=200_000_000_000_000_000)
    assert ok_syn["executor"] == "atomic_wsteth_two_hop"
    assert ok_syn["execution_eligible"] is False
    assert ok_syn["release_permitted"] is False
    assert ok_syn["real_state_only"] is False
    assert ok_syn["synthetic_backrun_collateral_wei"] == "200000000000000000"
    assert ok_syn["fork_provenance"]["wsteth_address"] == WSTETH_ADDRESS.lower()
    assert ok_syn["summary"]["all_invariants_passed"] is True
    assert ok_syn["summary"]["all_scenarios_passed"] is True
    assert ok_syn["summary"]["two_hop_swap_events_verified"] is True
    assert ok_syn["summary"]["negative_control_d_rejected"] is True
    _assert_no_floats(ok_syn)
    body = {k: v for k, v in ok_syn.items() if k != "report_sha256"}
    assert ok_syn["report_sha256"] == sha256_hex(canonical_json(body))

    ok_real = _report(_twohop_exec(), synthetic_wei=0)
    assert ok_real["real_state_only"] is True
    assert ok_real["synthetic_backrun_collateral_wei"] == "0"
    assert ok_real["summary"]["all_scenarios_passed"] is True

    for bad in (
        {"tokens_burned_event_count": 2},
        {"single_burn_verified": False},
        {"ekubo_swap_event_verified": False},
        {"univ4_swap_event_verified": False},
        {"wsteth_transfer_event_verified": False},
        {"wsteth_conservation_verified": False},
        {"zero_wsteth_residual": False},
        {"zero_wei_residual": False},
    ):
        bad_report = _report(_twohop_exec(**bad))
        assert bad_report["summary"]["admitted_scenario_passed"] is False, bad
        assert bad_report["summary"]["all_scenarios_passed"] is False, bad

    assert _report(_twohop_exec(), include_neg_d=False)["summary"]["all_scenarios_passed"] is False
    assert (
        _report(_twohop_exec(), neg_c_onchain_ok=False)["summary"]["all_scenarios_passed"] is False
    )


@pytest.mark.skipif(
    not _has_local_anvil_and_twohop_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + MockWstETH",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_anvil_atomic_wsteth_two_hop_e2e() -> None:
    """Exercise all PBS + adversarial two-hop scenarios offline on Osaka Anvil."""
    artifacts_dir = Path("contracts/out")
    proc, rpc_url = _start_offline_local_anvil(hardfork="osaka")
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

        # Etch MockAtomicRocketTokenRETH and MockWstETH onto canonical mainnet addresses so
        # pool IDs match `0xb89fdd4f...31a1` and `0xf24af07c...4f4d` bit-for-bit.
        reth_impl = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        wsteth_impl = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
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
        _send_test_call(
            w3, deployer, mock_reth.functions.setExchangeRateWad(1_178_000_000_000_000_000)
        )

        mock_ekubo = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_000_000_000_000_000,
        )
        _send_test_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_test_contract(
            w3, deployer, artifacts_dir, "PoolManager.sol/PoolManager.json", deployer.address
        )
        v4_helper = _deploy_test_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            100,
            1,
            "0x0000000000000000000000000000000000000000",
        )
        _send_test_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_test_call(w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_test_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_test_call(w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_test_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])
        synthetic_deposit = 2_000_000_000_000_000_000  # 2 ETH synthetic collateral
        twohop_bribe = 100_000_000_000_000  # 0.0001 ETH

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_wsteth_two_hop",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            minipools=(),
            twohop_ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
            twohop_univ4_fee=100,
            twohop_univ4_tick_spacing=1,
            twohop_reth_out_wei=1_000_000_000_000_000_000,
            twohop_max_eth_owed_wei=2_000_000_000_000_000_000,
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=twohop_bribe,
        )
        assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
        assert report["executor"] == "atomic_wsteth_two_hop"
        assert report["hardfork"] == "osaka"
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is False
        assert report["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report["fork_provenance"]["wsteth_address"] == wsteth_cs.lower()

        summary = report["summary"]
        assert summary["all_invariants_passed"] is True
        assert summary["all_scenarios_passed"] is True
        assert summary["zero_inventory_atomic_start"] is True
        assert summary["zero_wei_atomic_residual"] is True
        assert summary["single_burn_verified"] is True
        assert summary["wsteth_transfer_event_verified"] is True
        assert summary["wsteth_conservation_verified"] is True
        assert summary["zero_wsteth_residual"] is True
        assert summary["two_hop_swap_events_verified"] is True
        assert summary["negative_control_a_blocked"] is True
        assert summary["negative_control_b_rejected"] is True
        assert summary["negative_control_c_blocked"] is True
        assert summary["negative_control_d_rejected"] is True

        # Scenario 1: Admitted profitable two-hop bundle.
        s1 = report["scenarios"]["admitted_pbs_bundle"]
        ex = s1["execution"]
        assert s1["path"] == "executeAtomicBurnWstethTwoHop"
        assert s1["pre_sim_validation"]["admitted"] is True
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["simulation_verdict"]["rejection_reasons"] == []
        assert ex["status"] == 1
        assert ex["executor_eth_before_wei"] == "0"
        assert ex["executor_reth_before_wei"] == "0"
        assert ex["executor_wsteth_before_wei"] == "0"
        assert ex["executor_reth_after_wei"] == "0"
        assert ex["executor_wsteth_after_wei"] == "0"
        assert ex["coinbase_residual_wei"] == "0"
        assert ex["bribe_paid_wei"] == str(twohop_bribe)
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["ekubo_pool_id"] == EKUBO_ETH_WSTETH_POOL_ID
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ4_pool_id"] == UNIV4_WSTETH_RETH_POOL_ID
        assert ex["wsteth_amount_unit"] == "wstETH_wei"
        assert ex["wsteth_transfer_event_verified"] is True
        assert ex["wsteth_transfer_from"] == mock_ekubo.address.lower()
        assert ex["wsteth_transfer_to"] == v4_manager.address.lower()
        assert ex["wsteth_conservation_verified"] is True
        assert ex["ekubo_wsteth_out_wei"] == ex["wsteth_transfer_wei"] == ex["univ4_wsteth_in_wei"]
        assert ex["eth_owed_wei"] == ex["ekubo_eth_owed_wei"]
        assert ex["reth_burned_wei"] == "1000000000000000000"
        assert ex["univ4_reth_swapped_wei"] == "1000000000000000000"
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wsteth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["zero_wei_atomic_residual"] is True
        assert ex["log_eth_residual_wei"] == "0"
        assert ex["log_reth_residual_wei"] == "0"
        assert int(ex["gross_profit_wei"]) > twohop_bribe
        for proto in ("eth_callBundle", "mev_simBundle"):
            payload = s1["simulation_payloads"][proto]
            assert payload["raw_txs_redacted"] is True
            assert len(payload["payload_sha256"]) == 64

        # Scenario 2: 10x bid explosion guard blocked pre-simulation.
        s2 = report["scenarios"]["negative_control_a_bid_explosion"]
        assert s2["validation"]["admitted"] is False
        assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
        assert s2["executed_on_fork"] is False
        assert s2["state_block_unchanged"] is True

        # Scenario 3: Zero-profit / unattainable minNetEthAfterBribe revert.
        s3 = report["scenarios"]["negative_control_b_zero_revert"]
        assert s3["fault_injected"] == "impossible_min_net_eth_after_bribe"
        assert s3["execution"]["status"] == 0
        assert s3["execution"]["coinbase_diff_wei"] == "0"
        assert s3["execution"]["executor_reth_unchanged"] is True
        assert s3["execution"]["executor_eth_unchanged"] is True
        assert s3["execution"]["executor_wsteth_unchanged"] is True
        assert s3["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

        # Scenario 4: Excess bribe cap guard (pre-sim + on-chain BribeExceedsCap selector).
        s4 = report["scenarios"]["negative_control_c_bribe_cap"]
        assert s4["validation"]["admitted"] is False
        assert "bribe_exceeds_cap" in s4["validation"]["rejection_reasons"]
        assert s4["executed_on_fork"] is False
        assert s4["blocked_before_simulation"] is True
        assert s4["state_block_unchanged"] is True
        assert s4["onchain_bribe_cap_revert_verified"] is True
        assert s4["onchain_bribe_cap_revert_selector"] == ERR_BRIBE_EXCEEDS_CAP_SELECTOR

        # Scenario 5: Adversarial slippage / impossible tight maxEthOwed cap revert.
        s5 = report["scenarios"]["negative_control_d_max_eth_owed_revert"]
        assert s5["fault_injected"] == "impossible_max_eth_owed"
        assert s5["impossible_max_eth_owed_wei"] == "1"
        assert s5["revert_selector_verified"] is True
        assert s5["observed_revert_selector"] == ERR_TWO_HOP_ETH_OWED_EXCEEDS_MAX_SELECTOR
        assert s5["execution"]["status"] == 0
        assert s5["execution"]["coinbase_diff_wei"] == "0"
        assert s5["execution"]["executor_reth_unchanged"] is True
        assert s5["execution"]["executor_eth_unchanged"] is True
        assert s5["execution"]["executor_wsteth_unchanged"] is True
        assert s5["simulation_verdict"]["admitted"] is False
        assert "tx_reverted" in s5["simulation_verdict"]["rejection_reasons"]
        for proto in ("eth_callBundle", "mev_simBundle"):
            assert s5["simulation_payloads"][proto]["raw_txs_redacted"] is True

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))

        # Case 2: Pure real-state (fund_reth_collateral_wei=0) marks real_state_only=True.
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(10 * 10**18)])
        report_real = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            executor="atomic_wsteth_two_hop",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            minipools=(),
            twohop_ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
            twohop_univ4_fee=100,
            twohop_univ4_tick_spacing=1,
            twohop_reth_out_wei=1_000_000_000_000_000_000,
            twohop_max_eth_owed_wei=2_000_000_000_000_000_000,
            fund_reth_collateral_wei=0,
            bribe_wei=twohop_bribe,
        )
        assert report_real["real_state_only"] is True
        assert report_real["synthetic_backrun_collateral_wei"] == "0"
        assert report_real["summary"]["all_invariants_passed"] is True
        assert report_real["summary"]["all_scenarios_passed"] is True
        assert report_real["execution_eligible"] is False
        assert report_real["release_permitted"] is False
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def _sample_inventory_packed_intent(**overrides: Any) -> InventoryBurnPackedIntent:
    kwargs: dict[str, Any] = {
        "deadline": 1_760_000_024,
        "reth_burn_amount_wei": 100_000_000_000_000_000,  # 0.1 rETH
        "min_eth_out_wei": 117_000_000_000_000_000,  # 0.117 ETH
        "bribe_wei": 100_000_000_000_000,  # 0.0001 ETH
        "min_net_eth_after_bribe_wei": 116_900_000_000_000_000,
        "minipool": None,
    }
    kwargs.update(overrides)
    return InventoryBurnPackedIntent(**kwargs)


def test_inventory_burn_packed_constants_intent_bounds_and_calldata_abi_parity() -> None:
    """Packed inventory primitives match OasisInventoryBurnExecutor.sol bit-for-bit."""
    assert INVENTORY_PACKED_0D_SIGNATURE == "executeInventoryBurnPacked(uint256,uint256)"
    assert INVENTORY_PACKED_1D_SIGNATURE == "executeInventoryBurnPacked1(uint256,uint256,address)"
    assert bytes.fromhex("03bc8054") == INVENTORY_PACKED_0D_SELECTOR
    assert bytes.fromhex("63a44ce1") == INVENTORY_PACKED_1D_SELECTOR
    assert keccak(INVENTORY_PACKED_0D_SIGNATURE.encode("ascii"))[:4] == INVENTORY_PACKED_0D_SELECTOR
    assert keccak(INVENTORY_PACKED_1D_SIGNATURE.encode("ascii"))[:4] == INVENTORY_PACKED_1D_SELECTOR
    assert INVENTORY_PACKED_MAX_UINT64 == (1 << 64) - 1
    assert INVENTORY_PACKED_MAX_UINT96 == (1 << 96) - 1
    assert INVENTORY_PACKED_0D_CALLDATA_BYTES == 68
    assert INVENTORY_PACKED_1D_CALLDATA_BYTES == 100

    # 0-minipool (68B) packing, unpacking, and exact ABI parity.
    intent_0d = _sample_inventory_packed_intent()
    assert intent_0d.minipool is None
    assert intent_0d.shadow_only is True
    assert intent_0d.execution_eligible is False
    assert intent_0d.release_permitted is False
    assert intent_0d.counts_toward_direct_5bps_gate is False

    word0, word1 = pack_inventory_burn_words(intent_0d)
    assert type(word0) is int and type(word1) is int
    assert (word0 & INVENTORY_PACKED_MAX_UINT96) == intent_0d.reth_burn_amount_wei
    assert ((word0 >> 96) & INVENTORY_PACKED_MAX_UINT96) == intent_0d.min_eth_out_wei
    assert (word0 >> 192) == intent_0d.bribe_wei
    assert (word1 & INVENTORY_PACKED_MAX_UINT96) == intent_0d.min_net_eth_after_bribe_wei
    assert ((word1 >> 96) & INVENTORY_PACKED_MAX_UINT64) == intent_0d.deadline
    assert (word1 >> 160) == 0

    calldata_0d = encode_inventory_burn_packed_calldata(intent_0d)
    assert type(calldata_0d) is bytes
    assert len(calldata_0d) == 68
    assert calldata_0d[:4] == INVENTORY_PACKED_0D_SELECTOR
    assert calldata_0d == INVENTORY_PACKED_0D_SELECTOR + encode(
        ["uint256", "uint256"], [word0, word1]
    )

    # 1-minipool (100B) normalization, packing, and exact ABI parity.
    mixed_minipool = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    intent_1d = _sample_inventory_packed_intent(minipool=mixed_minipool)
    assert intent_1d.minipool == mixed_minipool.lower()
    calldata_1d = encode_inventory_burn_packed_calldata(intent_1d)
    assert type(calldata_1d) is bytes
    assert len(calldata_1d) == 100
    assert calldata_1d[:4] == INVENTORY_PACKED_1D_SELECTOR
    assert calldata_1d == INVENTORY_PACKED_1D_SELECTOR + encode(
        ["uint256", "uint256", "address"],
        [word0, word1, Web3.to_checksum_address(mixed_minipool)],
    )

    # Exact bit-width boundary values (min + max uint64/uint96 + independent min_eth_out == 0).
    min_intent = InventoryBurnPackedIntent(
        deadline=0,
        reth_burn_amount_wei=1,
        min_eth_out_wei=0,
        bribe_wei=0,
        min_net_eth_after_bribe_wei=0,
    )
    min_w0, min_w1 = pack_inventory_burn_words(min_intent)
    assert min_w0 == 1
    assert min_w1 == 0
    assert len(encode_inventory_burn_packed_calldata(min_intent)) == 68

    independent_min_intent = InventoryBurnPackedIntent(
        deadline=1_760_000_024,
        reth_burn_amount_wei=10**17,
        min_eth_out_wei=0,
        bribe_wei=10**14,
        min_net_eth_after_bribe_wei=10**16,
    )
    ind_w0, ind_w1 = pack_inventory_burn_words(independent_min_intent)
    assert ((ind_w0 >> 96) & INVENTORY_PACKED_MAX_UINT96) == 0
    assert (ind_w0 >> 192) == 10**14
    assert (ind_w1 & INVENTORY_PACKED_MAX_UINT96) == 10**16
    assert (ind_w1 >> 160) == 0

    max_intent = InventoryBurnPackedIntent(
        deadline=INVENTORY_PACKED_MAX_UINT64,
        reth_burn_amount_wei=INVENTORY_PACKED_MAX_UINT96,
        min_eth_out_wei=INVENTORY_PACKED_MAX_UINT96,
        bribe_wei=INVENTORY_PACKED_MAX_UINT64,
        min_net_eth_after_bribe_wei=INVENTORY_PACKED_MAX_UINT96,
        minipool=mixed_minipool,
    )
    max_w0, max_w1 = pack_inventory_burn_words(max_intent)
    assert max_w0 == (1 << 256) - 1
    assert max_w1 == (1 << 160) - 1
    assert (max_w1 >> 160) == 0
    assert len(encode_inventory_burn_packed_calldata(max_intent)) == 100

    # Exact parity with Wave 39 drill packed encoder for both 0d (68B) and 1d (100B).
    assert "0x" + calldata_0d.hex() == drill_encode_packed(
        deadline=intent_0d.deadline,
        reth_burn_wei=intent_0d.reth_burn_amount_wei,
        min_eth_out_wei=intent_0d.min_eth_out_wei,
        bribe_wei=intent_0d.bribe_wei,
        min_net_eth_after_bribe_wei=intent_0d.min_net_eth_after_bribe_wei,
        minipools=(),
    )
    assert "0x" + calldata_1d.hex() == drill_encode_packed(
        deadline=intent_1d.deadline,
        reth_burn_wei=intent_1d.reth_burn_amount_wei,
        min_eth_out_wei=intent_1d.min_eth_out_wei,
        bribe_wei=intent_1d.bribe_wei,
        min_net_eth_after_bribe_wei=intent_1d.min_net_eth_after_bribe_wei,
        minipools=(mixed_minipool,),
    )

    # Parity against compiled Foundry OasisInventoryBurnExecutor.json ABI if present.
    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    artifacts_dir = Path(env_out) if env_out else Path("contracts/out")
    inv_artifact = artifacts_dir / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
    if inv_artifact.is_file():
        abi = json.loads(inv_artifact.read_text(encoding="utf-8"))["abi"]
        w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
        contract = w3.eth.contract(address=Web3.to_checksum_address("0x" + "33" * 20), abi=abi)
        fn_0d = contract.functions.executeInventoryBurnPacked(word0, word1)
        fn_1d = contract.functions.executeInventoryBurnPacked1(
            word0, word1, Web3.to_checksum_address(mixed_minipool)
        )
        assert _encode_calldata(fn_0d).lower() == "0x" + calldata_0d.hex()
        assert _encode_calldata(fn_1d).lower() == "0x" + calldata_1d.hex()

    # Exhaustive fail-closed bounds checks.
    zero_addr = "0x" + "00" * 20
    bad_value_cases: list[tuple[str, dict[str, Any]]] = [
        ("deadline", {"deadline": -1}),
        ("deadline", {"deadline": 1 << 64}),
        ("reth_burn_amount_wei", {"reth_burn_amount_wei": 0}),
        ("reth_burn_amount_wei", {"reth_burn_amount_wei": -1}),
        ("reth_burn_amount_wei", {"reth_burn_amount_wei": 1 << 96}),
        ("min_eth_out_wei", {"min_eth_out_wei": -1}),
        ("min_eth_out_wei", {"min_eth_out_wei": 1 << 96}),
        ("bribe_wei", {"bribe_wei": -1}),
        ("bribe_wei", {"bribe_wei": 1 << 64}),
        ("max_bribe_wei", {"bribe_wei": 100, "max_bribe_wei": 99}),
        ("max_bribe_wei", {"max_bribe_wei": -1}),
        ("max_bribe_wei", {"max_bribe_wei": 1 << 64}),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": -1}),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": 1 << 96}),
        ("zero address", {"minipool": zero_addr}),
        ("minipool", {"minipool": ""}),
        ("address", {"minipool": "0x1234"}),
        ("minipool", {"minipool": 12345}),
        ("shadow_only", {"shadow_only": False}),
        ("execution_eligible", {"execution_eligible": True}),
        ("release_permitted", {"release_permitted": True}),
        ("counts_toward_direct_5bps_gate", {"counts_toward_direct_5bps_gate": True}),
    ]
    for pattern, override in bad_value_cases:
        with pytest.raises(ValueError, match=pattern):
            _sample_inventory_packed_intent(**override)

    # Strict int/bool rejection (no bools, floats, or numeric strings).
    for override in (
        {"deadline": True},
        {"deadline": 1.5},
        {"deadline": "1760000024"},
        {"reth_burn_amount_wei": True},
        {"reth_burn_amount_wei": 100.0},
        {"min_eth_out_wei": False},
        {"min_eth_out_wei": 0.0},
        {"bribe_wei": True},
        {"bribe_wei": 1.0},
        {"min_net_eth_after_bribe_wei": True},
        {"min_net_eth_after_bribe_wei": 2.5},
        {"shadow_only": 1},
        {"execution_eligible": 0},
        {"release_permitted": 0},
        {"counts_toward_direct_5bps_gate": 0},
    ):
        with pytest.raises(TypeError):
            _sample_inventory_packed_intent(**override)

    # Defense-in-depth against forged object.__new__(InventoryBurnPackedIntent).
    for forged_field, forged_val, pattern in (
        ("execution_eligible", True, "execution_eligible"),
        ("counts_toward_direct_5bps_gate", True, "counts_toward_direct_5bps_gate"),
        ("deadline", 1 << 64, "deadline"),
        ("minipool", zero_addr, "zero address"),
        ("minipools", (zero_addr,), "zero address"),
        (
            "minipools",
            (mixed_minipool, mixed_minipool.lower()),
            "duplicate",
        ),
        (
            "minipools",
            (
                "0x0000000000000000000000000000000000000001",
                "0x0000000000000000000000000000000000000002",
                "0x0000000000000000000000000000000000000003",
            ),
            "at most 2 minipools",
        ),
    ):
        forged = object.__new__(InventoryBurnPackedIntent)
        for field_name in (
            "deadline",
            "reth_burn_amount_wei",
            "min_eth_out_wei",
            "bribe_wei",
            "min_net_eth_after_bribe_wei",
            "minipool",
            "minipools",
            "max_bribe_wei",
            "shadow_only",
            "execution_eligible",
            "release_permitted",
            "counts_toward_direct_5bps_gate",
        ):
            object.__setattr__(forged, field_name, getattr(intent_0d, field_name))
        object.__setattr__(forged, forged_field, forged_val)
        with pytest.raises(ValueError, match=pattern):
            pack_inventory_burn_words(forged)
        with pytest.raises(ValueError, match=pattern):
            encode_inventory_burn_packed_calldata(forged)
        with pytest.raises(ValueError, match=pattern):
            build_inventory_packed_bundle_envelope(
                forged,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=1_000_000_000_000_000,
                max_fee_per_gas_wei=2_250_000_000,
            )


def test_inventory_burn_packed_bundle_envelope_redaction_policy_and_forbidden_methods() -> None:
    """build_inventory_packed_bundle_envelope enforces inventory mode, redaction, and non-submit."""
    policy = PbsBundlePolicy()
    next_base_fee = 2_000_000_000  # 2 Gwei
    max_fee = 2_250_000_000  # 1.125x base fee
    gross_wei = 1_000_000_000_000_000

    for minipool in (None, "0x4444444444444444444444444444444444444444"):
        intent = _sample_inventory_packed_intent(minipool=minipool)
        env = build_inventory_packed_bundle_envelope(
            intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
            simulation_method="eth_callBundle",
        )
        assert env.executor_mode == "inventory"
        assert env.expected_bribe_wei == intent.bribe_wei
        assert env.reverting_tx_hashes == ()
        assert env.shadow_only is True
        assert env.execution_eligible is False
        assert env.release_permitted is False

        pre = validate_pbs_bundle_envelope(env, next_base_fee, policy, executor_mode="inventory")
        assert pre.admitted is True
        assert pre.rejection_reasons == ()
        assert pre.execution_eligible is False
        assert pre.release_permitted is False

        wrong_mode = validate_pbs_bundle_envelope(
            env, next_base_fee, policy, executor_mode="atomic_ekubo"
        )
        assert wrong_mode.admitted is False
        assert "executor_mode_mismatch" in wrong_mode.rejection_reasons

        call_payload = build_eth_call_bundle_payload(env, request_id=21)
        sim_payload = build_mev_sim_bundle_payload(env, request_id=22)
        call_redacted = summarize_simulation_payload_redacted(call_payload)
        sim_redacted = summarize_simulation_payload_redacted(sim_payload)
        assert call_redacted["method"] == "eth_callBundle"
        assert sim_redacted["method"] == "mev_simBundle"
        assert call_redacted["raw_txs_redacted"] is True
        assert sim_redacted["raw_txs_redacted"] is True
        assert call_redacted["payload_sha256"] == sha256_hex(canonical_json(call_payload))
        assert sim_redacted["payload_sha256"] == sha256_hex(canonical_json(sim_payload))
        serialized = canonical_json({"call": call_redacted, "sim": sim_redacted}).decode("utf-8")
        assert _SYNTHETIC_TX_1 not in serialized
        assert _SYNTHETIC_TX_1[2:] not in serialized
        _assert_no_floats(call_redacted)
        _assert_no_floats(sim_redacted)

    # mev_simBundle explicitly accepted too.
    intent_ok = _sample_inventory_packed_intent()
    env_mev = build_inventory_packed_bundle_envelope(
        intent_ok,
        raw_txs=(_SYNTHETIC_TX_2,),
        target_block=26_735_503,
        state_block_number=26_735_502,
        min_timestamp=1_760_000_000,
        max_timestamp=1_760_000_024,
        expected_gross_wei=gross_wei,
        max_fee_per_gas_wei=max_fee,
        simulation_method="mev_simBundle",
    )
    assert env_mev.executor_mode == "inventory"

    # eth_sendBundle / mev_sendBundle / all submission methods strictly forbidden.
    for forbidden_method in (*sorted(FORBIDDEN_SUBMISSION_METHODS), "eth_unknownMethod"):
        with pytest.raises(ValueError, match="simulation_method"):
            build_inventory_packed_bundle_envelope(
                intent_ok,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                simulation_method=forbidden_method,  # type: ignore[arg-type]
            )

    # Authority flags locked fail-closed.
    for flag_override in (
        {"shadow_only": False},
        {"execution_eligible": True},
        {"release_permitted": True},
        {"counts_toward_direct_5bps_gate": True},
    ):
        with pytest.raises(ValueError):
            build_inventory_packed_bundle_envelope(
                intent_ok,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                **flag_override,
            )

    # Policy bribe cap enforced fail-closed.
    over_bribe_intent = _sample_inventory_packed_intent(bribe_wei=policy.max_bribe_wei + 1)
    with pytest.raises(ValueError, match=r"policy\.max_bribe_wei"):
        build_inventory_packed_bundle_envelope(
            over_bribe_intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
        )

    # Float rejection on numeric envelope arguments.
    with pytest.raises(TypeError):
        build_inventory_packed_bundle_envelope(
            intent_ok,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=1.5,  # type: ignore[arg-type]
            max_fee_per_gas_wei=max_fee,
        )


_DIRECT_EKUBO_POOL_CONFIG_SAMPLE = (
    "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
)
_SAMPLE_EKUBO_SQRT_RATIO_LIMIT = int("0x00000000400065a8177fae27", 16)


def _sample_atomic_ekubo_packed_intent(**overrides: Any) -> AtomicEkuboBurnPackedIntent:
    kwargs: dict[str, Any] = {
        "pool_config": _DIRECT_EKUBO_POOL_CONFIG_SAMPLE,
        "abs_swap_amount_wei": 100_000_000_000_000_000,  # 0.1 rETH
        "sqrt_ratio_limit": _SAMPLE_EKUBO_SQRT_RATIO_LIMIT,
        "bribe_wei": 100_000_000_000_000,  # 0.0001 ETH
        "min_reth_out_wei": 100_000_000_000_000_000,
        "deadline": 1_760_000_024,
        "min_net_eth_after_bribe_wei": 1,
        "skip_ahead": 0,
    }
    kwargs.update(overrides)
    return AtomicEkuboBurnPackedIntent(**kwargs)


def _sample_atomic_wsteth_two_hop_packed_intent(
    **overrides: Any,
) -> AtomicWstethTwoHopBurnPackedIntent:
    kwargs: dict[str, Any] = {
        "ekubo_pool_config": DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        "univ4_fee": DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        "univ4_tick_spacing": DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        "reth_out_wei": 100_000_000_000_000_000,
        "ekubo_sqrt_ratio_limit": _SAMPLE_EKUBO_SQRT_RATIO_LIMIT,
        "bribe_wei": 100_000_000_000_000,
        "max_eth_owed_wei": 117_000_000_000_000_000,
        "min_reth_out_wei": 100_000_000_000_000_000,
        "deadline": 1_760_000_024,
        "univ4_sqrt_price_limit_x96": ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96 + 1,
        "min_net_eth_after_bribe_wei": 1,
        "ekubo_skip_ahead": 0,
        "intermediate_token": WSTETH_ADDRESS,
        "reth_address": ROCKET_TOKEN_RETH_ADDRESS,
    }
    kwargs.update(overrides)
    return AtomicWstethTwoHopBurnPackedIntent(**kwargs)


def test_atomic_ekubo_burn_packed_constants_intent_bounds_and_calldata_abi_parity() -> None:
    """100B packed Ekubo primitives match OasisAtomicRethBurnExecutor.sol bit-for-bit."""
    assert ATOMIC_EKUBO_PACKED_SIGNATURE == "executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)"
    assert bytes.fromhex("f5b95b7c") == ATOMIC_EKUBO_PACKED_SELECTOR
    assert keccak(ATOMIC_EKUBO_PACKED_SIGNATURE.encode("ascii"))[:4] == ATOMIC_EKUBO_PACKED_SELECTOR
    assert ATOMIC_EKUBO_PACKED_CALLDATA_BYTES == 100
    assert ATOMIC_EKUBO_PACKED_MAX_UINT64 == (1 << 64) - 1
    assert ATOMIC_EKUBO_PACKED_MAX_UINT96 == (1 << 96) - 1
    assert ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD == 0x7FFF_FFFF

    # Realistic, min-boundary, and max-boundary bit-packing & 100B ABI roundtrip.
    realistic = _sample_atomic_ekubo_packed_intent()
    assert realistic.minipools == ()
    assert realistic.shadow_only is True
    assert realistic.execution_eligible is False
    assert realistic.release_permitted is False
    assert realistic.counts_toward_direct_5bps_gate is False

    min_intent = _sample_atomic_ekubo_packed_intent(
        abs_swap_amount_wei=1,
        sqrt_ratio_limit=1,
        bribe_wei=0,
        min_reth_out_wei=1,
        deadline=0,
        min_net_eth_after_bribe_wei=0,
        skip_ahead=0,
    )
    max_intent = _sample_atomic_ekubo_packed_intent(
        abs_swap_amount_wei=ATOMIC_EKUBO_PACKED_MAX_UINT96,
        sqrt_ratio_limit=ATOMIC_EKUBO_PACKED_MAX_UINT96,
        bribe_wei=ATOMIC_EKUBO_PACKED_MAX_UINT64,
        min_reth_out_wei=ATOMIC_EKUBO_PACKED_MAX_UINT96,
        deadline=ATOMIC_EKUBO_PACKED_MAX_UINT64,
        min_net_eth_after_bribe_wei=ATOMIC_EKUBO_PACKED_MAX_UINT64,
        skip_ahead=ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD,
    )

    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    artifacts_dir = Path(env_out) if env_out else Path("contracts/out")
    atomic_artifact = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    )
    compiled_contract = None
    if atomic_artifact.is_file():
        artifact_json = json.loads(atomic_artifact.read_text(encoding="utf-8"))
        assert (
            artifact_json["methodIdentifiers"][ATOMIC_EKUBO_PACKED_SIGNATURE]
            == ATOMIC_EKUBO_PACKED_SELECTOR.hex()
        )
        w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
        compiled_contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x" + "44" * 20),
            abi=artifact_json["abi"],
        )

    for intent in (realistic, min_intent, max_intent):
        word0, word1 = pack_atomic_ekubo_burn_words(intent)
        assert type(word0) is int and type(word1) is int
        assert (word0 & ATOMIC_EKUBO_PACKED_MAX_UINT96) == intent.abs_swap_amount_wei
        assert ((word0 >> 96) & ATOMIC_EKUBO_PACKED_MAX_UINT96) == intent.sqrt_ratio_limit
        assert (word0 >> 192) == intent.bribe_wei
        assert (word1 & ATOMIC_EKUBO_PACKED_MAX_UINT96) == intent.min_reth_out_wei
        assert ((word1 >> 96) & ATOMIC_EKUBO_PACKED_MAX_UINT64) == intent.deadline
        assert (
            (word1 >> 160) & ATOMIC_EKUBO_PACKED_MAX_UINT64
        ) == intent.min_net_eth_after_bribe_wei
        assert (word1 >> 224) == intent.skip_ahead
        assert (word1 >> 255) == 0

        calldata = encode_atomic_ekubo_burn_packed_calldata(intent)
        assert type(calldata) is bytes
        assert len(calldata) == 100
        assert calldata[:4] == ATOMIC_EKUBO_PACKED_SELECTOR
        pool_cfg_bytes = bytes.fromhex(intent.pool_config[2:])
        assert calldata == ATOMIC_EKUBO_PACKED_SELECTOR + encode(
            ["bytes32", "uint256", "uint256"],
            [pool_cfg_bytes, word0, word1],
        )

        # Exact parity with drill encoder.
        assert "0x" + calldata.hex() == drill_encode_atomic_ekubo_packed(
            pool_config=intent.pool_config,
            abs_swap_amount_wei=intent.abs_swap_amount_wei,
            sqrt_ratio_limit=intent.sqrt_ratio_limit,
            bribe_wei=intent.bribe_wei,
            min_reth_out_wei=intent.min_reth_out_wei,
            deadline=intent.deadline,
            min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
            skip_ahead=intent.skip_ahead,
        )

        # Byte-for-byte parity against compiled OasisAtomicRethBurnExecutor.json ABI.
        if compiled_contract is not None:
            fn = compiled_contract.functions.executeAtomicBurnEkuboPacked(
                pool_cfg_bytes, word0, word1
            )
            assert _encode_calldata(fn).lower() == "0x" + calldata.hex()

    # Max word0 & word1 reserved bit check.
    max_w0, max_w1 = pack_atomic_ekubo_burn_words(max_intent)
    assert max_w0 == (1 << 256) - 1
    assert max_w1 == (1 << 255) - 1
    assert (max_w1 >> 255) == 0

    # Fail-closed bounds, reserved bit, extension address, minipools, and authority checks.
    bad_value_cases: list[tuple[str, dict[str, Any]]] = [
        ("all-zero", {"pool_config": "0x" + "00" * 32}),
        ("extension", {"pool_config": "0x01" + "00" * 31}),
        ("pool_config", {"pool_config": "0x1234"}),
        ("pool_config", {"pool_config": 123}),
        ("abs_swap_amount_wei", {"abs_swap_amount_wei": 0}),
        ("abs_swap_amount_wei", {"abs_swap_amount_wei": -1}),
        ("abs_swap_amount_wei", {"abs_swap_amount_wei": 1 << 96}),
        ("sqrt_ratio_limit", {"sqrt_ratio_limit": 0}),
        ("sqrt_ratio_limit", {"sqrt_ratio_limit": 1 << 96}),
        ("bribe_wei", {"bribe_wei": -1}),
        ("bribe_wei", {"bribe_wei": 1 << 64}),
        ("max_bribe_wei", {"bribe_wei": 100, "max_bribe_wei": 99}),
        ("max_bribe_wei", {"max_bribe_wei": -1}),
        ("max_bribe_wei", {"max_bribe_wei": 1 << 64}),
        ("min_reth_out_wei", {"min_reth_out_wei": 0}),
        ("min_reth_out_wei", {"min_reth_out_wei": 1 << 96}),
        ("deadline", {"deadline": -1}),
        ("deadline", {"deadline": 1 << 64}),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": -1}),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": 1 << 64}),
        ("skip_ahead", {"skip_ahead": -1}),
        ("skip_ahead", {"skip_ahead": 1 << 31}),
        (
            "at most 1 minipool",
            {
                "minipools": (
                    "0x000000000000000000000000000000000000bEEF",
                    "0x000000000000000000000000000000000000CAFE",
                )
            },
        ),
        ("zero address", {"minipools": ("0x" + "00" * 20,)}),
        ("address", {"minipools": ("0x1234",)}),
        ("shadow_only", {"shadow_only": False}),
        ("execution_eligible", {"execution_eligible": True}),
        ("release_permitted", {"release_permitted": True}),
        ("counts_toward_direct_5bps_gate", {"counts_toward_direct_5bps_gate": True}),
    ]
    for pattern, override in bad_value_cases:
        with pytest.raises(ValueError, match=pattern):
            _sample_atomic_ekubo_packed_intent(**override)

    # Strict int/bool/tuple rejection (no bools, floats, numeric strings, or lists).
    for override in (
        {"abs_swap_amount_wei": True},
        {"abs_swap_amount_wei": 1.5},
        {"sqrt_ratio_limit": False},
        {"sqrt_ratio_limit": "100"},
        {"bribe_wei": True},
        {"bribe_wei": 0.5},
        {"min_reth_out_wei": 2.0},
        {"deadline": True},
        {"min_net_eth_after_bribe_wei": 1.0},
        {"skip_ahead": True},
        {"skip_ahead": 0.0},
        {"minipools": []},
        {"minipools": "0x000000000000000000000000000000000000bEEF"},
        {"shadow_only": 1},
        {"execution_eligible": 0},
        {"release_permitted": 0},
        {"counts_toward_direct_5bps_gate": 0},
    ):
        with pytest.raises(TypeError):
            _sample_atomic_ekubo_packed_intent(**override)

    # Defense-in-depth against forged object.__new__(AtomicEkuboBurnPackedIntent).
    for forged_field, forged_val, pattern in (
        ("skip_ahead", 1 << 31, "skip_ahead"),
        ("execution_eligible", True, "execution_eligible"),
        ("counts_toward_direct_5bps_gate", True, "counts_toward_direct_5bps_gate"),
        (
            "minipools",
            (
                "0x000000000000000000000000000000000000bEEF",
                "0x000000000000000000000000000000000000CAFE",
            ),
            "at most 1 minipool",
        ),
        ("minipools", ("0x" + "00" * 20,), "zero address"),
    ):
        forged = object.__new__(AtomicEkuboBurnPackedIntent)
        for field_name in (
            "pool_config",
            "abs_swap_amount_wei",
            "sqrt_ratio_limit",
            "bribe_wei",
            "min_reth_out_wei",
            "deadline",
            "min_net_eth_after_bribe_wei",
            "skip_ahead",
            "minipools",
            "max_bribe_wei",
            "shadow_only",
            "execution_eligible",
            "release_permitted",
            "counts_toward_direct_5bps_gate",
        ):
            object.__setattr__(forged, field_name, getattr(realistic, field_name))
        object.__setattr__(forged, forged_field, forged_val)
        with pytest.raises(ValueError, match=pattern):
            pack_atomic_ekubo_burn_words(forged)
        with pytest.raises(ValueError, match=pattern):
            encode_atomic_ekubo_burn_packed_calldata(forged)
        with pytest.raises(ValueError, match=pattern):
            build_atomic_ekubo_packed_bundle_envelope(
                forged,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=1_000_000_000_000_000,
                max_fee_per_gas_wei=2_250_000_000,
            )


def test_atomic_ekubo_packed_bundle_envelope_redaction_policy_and_forbidden_methods() -> None:
    """build_atomic_ekubo_packed_bundle_envelope enforces atomic_ekubo mode and non-submit."""
    policy = PbsBundlePolicy()
    next_base_fee = 2_000_000_000
    max_fee = 2_250_000_000
    gross_wei = 1_000_000_000_000_000
    intent = _sample_atomic_ekubo_packed_intent()

    for sim_method in ("eth_callBundle", "mev_simBundle"):
        env = build_atomic_ekubo_packed_bundle_envelope(
            intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
            simulation_method=sim_method,
        )
        assert env.executor_mode == "atomic_ekubo"
        assert env.expected_bribe_wei == intent.bribe_wei
        assert env.reverting_tx_hashes == ()
        assert env.shadow_only is True
        assert env.execution_eligible is False
        assert env.release_permitted is False

        pre = validate_pbs_bundle_envelope(
            env,
            next_base_fee,
            policy,
            executor_mode="atomic_ekubo",
            executor_eth_before_wei=0,
            executor_reth_before_wei=0,
        )
        assert pre.admitted is True
        assert pre.rejection_reasons == ()

        wrong_mode = validate_pbs_bundle_envelope(
            env, next_base_fee, policy, executor_mode="inventory"
        )
        assert wrong_mode.admitted is False
        assert "executor_mode_mismatch" in wrong_mode.rejection_reasons

        nonzero_inv = validate_pbs_bundle_envelope(
            env,
            next_base_fee,
            policy,
            executor_mode="atomic_ekubo",
            executor_eth_before_wei=1,
            executor_reth_before_wei=0,
        )
        assert nonzero_inv.admitted is False
        assert "non_zero_atomic_eth_inventory" in nonzero_inv.rejection_reasons

        call_redacted = summarize_simulation_payload_redacted(
            build_eth_call_bundle_payload(env, request_id=31)
        )
        sim_redacted = summarize_simulation_payload_redacted(
            build_mev_sim_bundle_payload(env, request_id=32)
        )
        serialized = canonical_json({"call": call_redacted, "sim": sim_redacted}).decode("utf-8")
        assert _SYNTHETIC_TX_1 not in serialized
        assert _SYNTHETIC_TX_1[2:] not in serialized
        _assert_no_floats(call_redacted)
        _assert_no_floats(sim_redacted)

    # All submission methods strictly forbidden.
    for forbidden_method in (*sorted(FORBIDDEN_SUBMISSION_METHODS), "eth_unknownMethod"):
        with pytest.raises(ValueError, match="simulation_method"):
            build_atomic_ekubo_packed_bundle_envelope(
                intent,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                simulation_method=forbidden_method,  # type: ignore[arg-type]
            )

    # Authority flags locked fail-closed.
    for flag_override in (
        {"shadow_only": False},
        {"execution_eligible": True},
        {"release_permitted": True},
        {"counts_toward_direct_5bps_gate": True},
    ):
        with pytest.raises(ValueError):
            build_atomic_ekubo_packed_bundle_envelope(
                intent,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                **flag_override,
            )

    # Policy bribe cap enforced fail-closed.
    over_bribe = _sample_atomic_ekubo_packed_intent(bribe_wei=policy.max_bribe_wei + 1)
    with pytest.raises(ValueError, match=r"policy\.max_bribe_wei"):
        build_atomic_ekubo_packed_bundle_envelope(
            over_bribe,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
        )

    # Float rejection on numeric envelope arguments.
    with pytest.raises(TypeError):
        build_atomic_ekubo_packed_bundle_envelope(
            intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=1.5,  # type: ignore[arg-type]
            max_fee_per_gas_wei=max_fee,
        )


def test_atomic_wsteth_two_hop_packed_constants_intent_bounds_and_calldata_abi_parity() -> None:
    """164B packed wstETH two-hop primitives match OasisAtomicRethBurnExecutor.sol bit-for-bit."""
    assert (
        ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE
        == "executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)"
    )
    assert bytes.fromhex("6556e2e1") == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR
    assert (
        keccak(ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE.encode("ascii"))[:4]
        == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR
    )
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES == 164
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64 == (1 << 64) - 1
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96 == (1 << 96) - 1
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD == 0x7FFF_FFFF
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE == 1_000_000
    assert ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING == 32_767

    mask160 = (1 << 160) - 1
    mask24 = (1 << 24) - 1

    realistic = _sample_atomic_wsteth_two_hop_packed_intent()
    assert realistic.minipools == ()
    assert realistic.univ4_hooks == "0x" + "00" * 20
    assert realistic.shadow_only is True
    assert realistic.execution_eligible is False
    assert realistic.release_permitted is False
    assert realistic.counts_toward_direct_5bps_gate is False

    min_intent = _sample_atomic_wsteth_two_hop_packed_intent(
        intermediate_token="0x0000000000000000000000000000000000000001",
        univ4_fee=0,
        univ4_tick_spacing=1,
        ekubo_skip_ahead=0,
        reth_out_wei=1,
        ekubo_sqrt_ratio_limit=1,
        bribe_wei=0,
        max_eth_owed_wei=1,
        min_reth_out_wei=1,
        deadline=0,
        univ4_sqrt_price_limit_x96=ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96 + 1,
        min_net_eth_after_bribe_wei=0,
    )
    max_intent = _sample_atomic_wsteth_two_hop_packed_intent(
        univ4_fee=ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE,
        univ4_tick_spacing=ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING,
        ekubo_skip_ahead=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD,
        reth_out_wei=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
        ekubo_sqrt_ratio_limit=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
        bribe_wei=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
        max_eth_owed_wei=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
        min_reth_out_wei=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
        deadline=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
        univ4_sqrt_price_limit_x96=ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96 - 1,
        min_net_eth_after_bribe_wei=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    )

    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    artifacts_dir = Path(env_out) if env_out else Path("contracts/out")
    atomic_artifact = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    )
    compiled_contract = None
    if atomic_artifact.is_file():
        artifact_json = json.loads(atomic_artifact.read_text(encoding="utf-8"))
        assert (
            artifact_json["methodIdentifiers"][ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE]
            == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR.hex()
        )
        w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))
        compiled_contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x" + "55" * 20),
            abi=artifact_json["abi"],
        )

    for intent in (realistic, min_intent, max_intent):
        w0, w1, w2, w3_word = pack_atomic_wsteth_two_hop_words(intent)
        assert all(type(w) is int for w in (w0, w1, w2, w3_word))
        assert (w0 & mask160) == int(intent.intermediate_token, 16)
        assert ((w0 >> 160) & mask24) == intent.univ4_fee
        assert ((w0 >> 184) & mask24) == intent.univ4_tick_spacing
        assert (w0 >> 208) == intent.ekubo_skip_ahead
        assert (w0 >> 239) == 0
        assert (w1 & ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96) == intent.reth_out_wei
        assert (
            (w1 >> 96) & ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96
        ) == intent.ekubo_sqrt_ratio_limit
        assert (w1 >> 192) == intent.bribe_wei
        assert (w2 & ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96) == intent.max_eth_owed_wei
        assert ((w2 >> 96) & ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96) == intent.min_reth_out_wei
        assert (w2 >> 192) == intent.deadline
        assert (w3_word & mask160) == intent.univ4_sqrt_price_limit_x96
        assert (
            (w3_word >> 160) & ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
        ) == intent.min_net_eth_after_bribe_wei
        assert (w3_word >> 224) == 0

        calldata = encode_atomic_wsteth_two_hop_packed_calldata(intent)
        assert type(calldata) is bytes
        assert len(calldata) == 164
        assert calldata[:4] == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR
        pool_cfg_bytes = bytes.fromhex(intent.ekubo_pool_config[2:])
        assert calldata == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR + encode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"],
            [pool_cfg_bytes, w0, w1, w2, w3_word],
        )

        # Exact parity with drill encoder.
        assert "0x" + calldata.hex() == drill_encode_twohop_packed(
            ekubo_pool_config=intent.ekubo_pool_config,
            intermediate_token=intent.intermediate_token,
            univ4_fee=intent.univ4_fee,
            univ4_tick_spacing=intent.univ4_tick_spacing,
            ekubo_skip_ahead=intent.ekubo_skip_ahead,
            reth_out_wei=intent.reth_out_wei,
            ekubo_sqrt_ratio_limit=intent.ekubo_sqrt_ratio_limit,
            bribe_wei=intent.bribe_wei,
            max_eth_owed_wei=intent.max_eth_owed_wei,
            min_reth_out_wei=intent.min_reth_out_wei,
            deadline=intent.deadline,
            univ4_sqrt_price_limit_x96=intent.univ4_sqrt_price_limit_x96,
            min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
            reth_address=intent.reth_address,
        )

        # Byte-for-byte parity against compiled OasisAtomicRethBurnExecutor.json ABI.
        if compiled_contract is not None:
            fn = compiled_contract.functions.executeAtomicBurnWstethTwoHopPacked(
                pool_cfg_bytes, w0, w1, w2, w3_word
            )
            assert _encode_calldata(fn).lower() == "0x" + calldata.hex()

    # Fail-closed bounds, reserved bits, tick spacing, hooks, minipools, and authority checks.
    higher_than_reth = f"0x{(int(ROCKET_TOKEN_RETH_ADDRESS, 16) + 1):040x}"
    bad_value_cases: list[tuple[str, dict[str, Any]]] = [
        ("all-zero", {"ekubo_pool_config": "0x" + "00" * 32}),
        ("extension", {"ekubo_pool_config": "0x01" + "00" * 31}),
        ("ekubo_pool_config", {"ekubo_pool_config": "0x1234"}),
        ("zero address", {"intermediate_token": "0x" + "00" * 20}),
        ("differ", {"intermediate_token": ROCKET_TOKEN_RETH_ADDRESS}),
        ("strictly less", {"intermediate_token": higher_than_reth}),
        ("hookless", {"univ4_hooks": "0x000000000000000000000000000000000000bEEF"}),
        ("univ4_fee", {"univ4_fee": -1}),
        ("univ4_fee", {"univ4_fee": 1_000_001}),
        ("univ4_tick_spacing", {"univ4_tick_spacing": 0}),
        ("univ4_tick_spacing", {"univ4_tick_spacing": -1}),
        ("univ4_tick_spacing", {"univ4_tick_spacing": 32_768}),
        ("ekubo_skip_ahead", {"ekubo_skip_ahead": -1}),
        ("ekubo_skip_ahead", {"ekubo_skip_ahead": 1 << 31}),
        ("reth_out_wei", {"reth_out_wei": 0}),
        ("reth_out_wei", {"reth_out_wei": 1 << 96}),
        ("ekubo_sqrt_ratio_limit", {"ekubo_sqrt_ratio_limit": 0}),
        ("ekubo_sqrt_ratio_limit", {"ekubo_sqrt_ratio_limit": 1 << 96}),
        ("bribe_wei", {"bribe_wei": -1}),
        ("bribe_wei", {"bribe_wei": 1 << 64}),
        ("max_bribe_wei", {"bribe_wei": 100, "max_bribe_wei": 99}),
        ("max_eth_owed_wei", {"max_eth_owed_wei": 0}),
        ("max_eth_owed_wei", {"max_eth_owed_wei": 1 << 96}),
        ("min_reth_out_wei", {"min_reth_out_wei": 0}),
        ("min_reth_out_wei", {"min_reth_out_wei": 1 << 96}),
        ("deadline", {"deadline": -1}),
        ("deadline", {"deadline": 1 << 64}),
        (
            "univ4_sqrt_price_limit_x96",
            {"univ4_sqrt_price_limit_x96": ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96},
        ),
        (
            "univ4_sqrt_price_limit_x96",
            {"univ4_sqrt_price_limit_x96": ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96},
        ),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": -1}),
        ("min_net_eth_after_bribe_wei", {"min_net_eth_after_bribe_wei": 1 << 64}),
        (
            "at most 1 minipool",
            {
                "minipools": (
                    "0x000000000000000000000000000000000000bEEF",
                    "0x000000000000000000000000000000000000CAFE",
                )
            },
        ),
        ("zero address", {"minipools": ("0x" + "00" * 20,)}),
        ("address", {"minipools": ("0x1234",)}),
        ("shadow_only", {"shadow_only": False}),
        ("execution_eligible", {"execution_eligible": True}),
        ("release_permitted", {"release_permitted": True}),
        ("counts_toward_direct_5bps_gate", {"counts_toward_direct_5bps_gate": True}),
    ]
    for pattern, override in bad_value_cases:
        with pytest.raises(ValueError, match=pattern):
            _sample_atomic_wsteth_two_hop_packed_intent(**override)

    # Strict int/bool/tuple rejection.
    for override in (
        {"univ4_fee": True},
        {"univ4_tick_spacing": 1.0},
        {"ekubo_skip_ahead": "0"},
        {"reth_out_wei": True},
        {"ekubo_sqrt_ratio_limit": 2.5},
        {"bribe_wei": 1.5},
        {"max_eth_owed_wei": False},
        {"min_reth_out_wei": 1.0},
        {"deadline": True},
        {"univ4_sqrt_price_limit_x96": 4295128740.0},
        {"min_net_eth_after_bribe_wei": True},
        {"minipools": []},
        {"shadow_only": 1},
        {"execution_eligible": 0},
        {"release_permitted": 0},
        {"counts_toward_direct_5bps_gate": 0},
    ):
        with pytest.raises(TypeError):
            _sample_atomic_wsteth_two_hop_packed_intent(**override)

    # Defense-in-depth against forged object.__new__(AtomicWstethTwoHopBurnPackedIntent).
    for forged_field, forged_val, pattern in (
        ("ekubo_skip_ahead", 1 << 31, "ekubo_skip_ahead"),
        ("min_net_eth_after_bribe_wei", 1 << 64, "min_net_eth_after_bribe_wei"),
        ("univ4_hooks", "0x000000000000000000000000000000000000bEEF", "hookless"),
        ("execution_eligible", True, "execution_eligible"),
    ):
        forged = object.__new__(AtomicWstethTwoHopBurnPackedIntent)
        for field_name in (
            "ekubo_pool_config",
            "univ4_fee",
            "univ4_tick_spacing",
            "reth_out_wei",
            "ekubo_sqrt_ratio_limit",
            "bribe_wei",
            "max_eth_owed_wei",
            "min_reth_out_wei",
            "deadline",
            "univ4_sqrt_price_limit_x96",
            "min_net_eth_after_bribe_wei",
            "ekubo_skip_ahead",
            "intermediate_token",
            "univ4_hooks",
            "minipools",
            "reth_address",
            "max_bribe_wei",
            "shadow_only",
            "execution_eligible",
            "release_permitted",
            "counts_toward_direct_5bps_gate",
        ):
            object.__setattr__(forged, field_name, getattr(realistic, field_name))
        object.__setattr__(forged, forged_field, forged_val)
        with pytest.raises(ValueError, match=pattern):
            pack_atomic_wsteth_two_hop_words(forged)
        with pytest.raises(ValueError, match=pattern):
            encode_atomic_wsteth_two_hop_packed_calldata(forged)
        with pytest.raises(ValueError, match=pattern):
            build_atomic_wsteth_two_hop_packed_bundle_envelope(
                forged,
                raw_txs=(_SYNTHETIC_TX_1,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=1_000_000_000_000_000,
                max_fee_per_gas_wei=2_250_000_000,
            )


def test_atomic_wsteth_two_hop_packed_bundle_envelope_redaction_policy_and_forbidden_methods() -> (
    None
):
    """build_atomic_wsteth_two_hop_packed_bundle_envelope enforces two-hop mode and non-submit."""
    policy = PbsBundlePolicy()
    next_base_fee = 2_000_000_000
    max_fee = 2_250_000_000
    gross_wei = 1_000_000_000_000_000
    intent = _sample_atomic_wsteth_two_hop_packed_intent()

    for sim_method in ("eth_callBundle", "mev_simBundle"):
        env = build_atomic_wsteth_two_hop_packed_bundle_envelope(
            intent,
            raw_txs=(_SYNTHETIC_TX_2,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
            simulation_method=sim_method,
        )
        assert env.executor_mode == "atomic_wsteth_two_hop"
        assert env.expected_bribe_wei == intent.bribe_wei
        assert env.reverting_tx_hashes == ()
        assert env.shadow_only is True
        assert env.execution_eligible is False
        assert env.release_permitted is False

        pre = validate_pbs_bundle_envelope(
            env,
            next_base_fee,
            policy,
            executor_mode="atomic_wsteth_two_hop",
            executor_eth_before_wei=0,
            executor_reth_before_wei=0,
            executor_wsteth_before_wei=0,
        )
        assert pre.admitted is True
        assert pre.rejection_reasons == ()

        nonzero_wsteth = validate_pbs_bundle_envelope(
            env,
            next_base_fee,
            policy,
            executor_mode="atomic_wsteth_two_hop",
            executor_eth_before_wei=0,
            executor_reth_before_wei=0,
            executor_wsteth_before_wei=1,
        )
        assert nonzero_wsteth.admitted is False
        assert "non_zero_atomic_wsteth_inventory" in nonzero_wsteth.rejection_reasons

        call_redacted = summarize_simulation_payload_redacted(
            build_eth_call_bundle_payload(env, request_id=41)
        )
        sim_redacted = summarize_simulation_payload_redacted(
            build_mev_sim_bundle_payload(env, request_id=42)
        )
        serialized = canonical_json({"call": call_redacted, "sim": sim_redacted}).decode("utf-8")
        assert _SYNTHETIC_TX_2 not in serialized
        assert _SYNTHETIC_TX_2[2:] not in serialized
        _assert_no_floats(call_redacted)
        _assert_no_floats(sim_redacted)

    # All submission methods strictly forbidden.
    for forbidden_method in (*sorted(FORBIDDEN_SUBMISSION_METHODS), "eth_unknownMethod"):
        with pytest.raises(ValueError, match="simulation_method"):
            build_atomic_wsteth_two_hop_packed_bundle_envelope(
                intent,
                raw_txs=(_SYNTHETIC_TX_2,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                simulation_method=forbidden_method,  # type: ignore[arg-type]
            )

    # Authority flags locked fail-closed.
    for flag_override in (
        {"shadow_only": False},
        {"execution_eligible": True},
        {"release_permitted": True},
        {"counts_toward_direct_5bps_gate": True},
    ):
        with pytest.raises(ValueError):
            build_atomic_wsteth_two_hop_packed_bundle_envelope(
                intent,
                raw_txs=(_SYNTHETIC_TX_2,),
                target_block=26_735_503,
                state_block_number=26_735_502,
                min_timestamp=1_760_000_000,
                max_timestamp=1_760_000_024,
                expected_gross_wei=gross_wei,
                max_fee_per_gas_wei=max_fee,
                **flag_override,
            )

    # Policy bribe cap enforced fail-closed.
    over_bribe = _sample_atomic_wsteth_two_hop_packed_intent(bribe_wei=policy.max_bribe_wei + 1)
    with pytest.raises(ValueError, match=r"policy\.max_bribe_wei"):
        build_atomic_wsteth_two_hop_packed_bundle_envelope(
            over_bribe,
            raw_txs=(_SYNTHETIC_TX_2,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            policy=policy,
        )

    # Float rejection on numeric envelope arguments.
    with pytest.raises(TypeError):
        build_atomic_wsteth_two_hop_packed_bundle_envelope(
            intent,
            raw_txs=(_SYNTHETIC_TX_2,),
            target_block=26_735_503,
            state_block_number=26_735_502,
            min_timestamp=1_760_000_000,
            max_timestamp=1_760_000_024,
            expected_gross_wei=1.5,  # type: ignore[arg-type]
            max_fee_per_gas_wei=max_fee,
        )


def test_packed_1d_2d_selectors_calldata_layouts_rejections_and_dynamic_abi_parity() -> None:
    """Verify 2d inventory (132B), 1d Ekubo (132B), and 1d wstETH two-hop (196B) packed API."""
    # 1. Canonical selectors, sizes, and __all__ exports.
    assert (
        INVENTORY_BURN_PACKED2_SIGNATURE
        == INVENTORY_PACKED_2D_SIGNATURE
        == "executeInventoryBurnPacked2(uint256,uint256,address,address)"
    )
    assert (
        bytes.fromhex("ab51cbcb") == INVENTORY_BURN_PACKED2_SELECTOR == INVENTORY_PACKED_2D_SELECTOR
    )
    assert (
        keccak(INVENTORY_BURN_PACKED2_SIGNATURE.encode("ascii"))[:4]
        == INVENTORY_BURN_PACKED2_SELECTOR
    )
    assert INVENTORY_BURN_PACKED2_CALLDATA_BYTES == INVENTORY_PACKED_2D_CALLDATA_BYTES == 132

    assert (
        ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE
        == ATOMIC_EKUBO_PACKED_1D_SIGNATURE
        == "executeAtomicBurnEkuboPacked1(bytes32,address,uint256,uint256)"
    )
    assert (
        bytes.fromhex("e2ca5f76")
        == ATOMIC_EKUBO_BURN_PACKED1_SELECTOR
        == ATOMIC_EKUBO_PACKED_1D_SELECTOR
    )
    assert (
        keccak(ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE.encode("ascii"))[:4]
        == ATOMIC_EKUBO_BURN_PACKED1_SELECTOR
    )
    assert ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES == ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES == 132

    assert (
        ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE
        == ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SIGNATURE
        == "executeAtomicBurnWstethTwoHopPacked1(bytes32,address,uint256,uint256,uint256,uint256)"
    )
    assert (
        bytes.fromhex("1c477bc1")
        == ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
        == ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SELECTOR
    )
    assert (
        keccak(ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE.encode("ascii"))[:4]
        == ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
    )
    assert (
        ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES
        == ATOMIC_WSTETH_TWO_HOP_PACKED_1D_CALLDATA_BYTES
        == 196
    )

    for exported_name in (
        "INVENTORY_BURN_PACKED2_SELECTOR",
        "INVENTORY_BURN_PACKED2_CALLDATA_BYTES",
        "INVENTORY_BURN_PACKED2_SIGNATURE",
        "INVENTORY_PACKED_2D_SELECTOR",
        "INVENTORY_PACKED_2D_CALLDATA_BYTES",
        "INVENTORY_PACKED_2D_SIGNATURE",
        "ATOMIC_EKUBO_BURN_PACKED1_SELECTOR",
        "ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES",
        "ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE",
        "ATOMIC_EKUBO_PACKED_1D_SELECTOR",
        "ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES",
        "ATOMIC_EKUBO_PACKED_1D_SIGNATURE",
        "ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR",
        "ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES",
        "ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE",
        "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SELECTOR",
        "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_CALLDATA_BYTES",
        "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SIGNATURE",
    ):
        assert exported_name in pbs_bundle_mod.__all__

    mp0_mixed = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    mp1_mixed = "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2"
    mp2_mixed = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"
    zero_addr = "0x" + "00" * 20

    # 2. Inventory 0d/1d/2d intent normalization, exact 132B byte layout, and envelope build.
    inv_1d_via_tuple = _sample_inventory_packed_intent(minipool=None, minipools=(mp0_mixed,))
    assert inv_1d_via_tuple.minipool == mp0_mixed.lower()
    assert inv_1d_via_tuple.minipools == (mp0_mixed.lower(),)
    assert encode_inventory_burn_packed_calldata(
        inv_1d_via_tuple
    ) == encode_inventory_burn_packed_calldata(_sample_inventory_packed_intent(minipool=mp0_mixed))

    inv_2d = _sample_inventory_packed_intent(minipool=None, minipools=(mp0_mixed, mp1_mixed))
    assert inv_2d.minipool is None
    assert inv_2d.minipools == (mp0_mixed.lower(), mp1_mixed.lower())
    inv_w0, inv_w1 = pack_inventory_burn_words(inv_2d)
    inv_cd_2d = encode_inventory_burn_packed_calldata(inv_2d)
    assert len(inv_cd_2d) == 132
    assert inv_cd_2d[:4] == INVENTORY_BURN_PACKED2_SELECTOR
    assert inv_cd_2d[4:36] == inv_w0.to_bytes(32, "big")
    assert inv_cd_2d[36:68] == inv_w1.to_bytes(32, "big")
    assert inv_cd_2d[68:100] == b"\x00" * 12 + bytes.fromhex(mp0_mixed[2:])
    assert inv_cd_2d[100:132] == b"\x00" * 12 + bytes.fromhex(mp1_mixed[2:])
    assert inv_cd_2d == INVENTORY_BURN_PACKED2_SELECTOR + encode(
        ["uint256", "uint256", "address", "address"],
        [
            inv_w0,
            inv_w1,
            Web3.to_checksum_address(mp0_mixed),
            Web3.to_checksum_address(mp1_mixed),
        ],
    )
    assert "0x" + inv_cd_2d.hex() == drill_encode_packed(
        deadline=inv_2d.deadline,
        reth_burn_wei=inv_2d.reth_burn_amount_wei,
        min_eth_out_wei=inv_2d.min_eth_out_wei,
        bribe_wei=inv_2d.bribe_wei,
        min_net_eth_after_bribe_wei=inv_2d.min_net_eth_after_bribe_wei,
        minipools=(mp0_mixed, mp1_mixed),
    )

    policy = PbsBundlePolicy()
    inv_env_2d = build_inventory_packed_bundle_envelope(
        inv_2d,
        raw_txs=(_SYNTHETIC_TX_1,),
        target_block=26_735_503,
        state_block_number=26_735_502,
        min_timestamp=1_760_000_000,
        max_timestamp=1_760_000_024,
        expected_gross_wei=1_000_000_000_000_000,
        max_fee_per_gas_wei=2_250_000_000,
        policy=policy,
        simulation_method="eth_callBundle",
    )
    assert inv_env_2d.executor_mode == "inventory"
    assert inv_env_2d.shadow_only is True
    assert inv_env_2d.execution_eligible is False
    assert inv_env_2d.release_permitted is False

    # Fail-closed inventory 2d rejections: duplicates (case-insensitive), >2, zero, conflicts, type.
    for pattern, override in (
        ("duplicate", {"minipool": None, "minipools": (mp0_mixed, mp0_mixed.lower())}),
        (
            "duplicate",
            {"minipool": None, "minipools": (mp0_mixed.lower(), "0x" + mp0_mixed[2:].upper())},
        ),
        (
            "at most 2 minipools",
            {"minipool": None, "minipools": (mp0_mixed, mp1_mixed, mp2_mixed)},
        ),
        ("zero address", {"minipool": None, "minipools": (zero_addr, mp1_mixed)}),
        ("zero address", {"minipool": None, "minipools": (mp0_mixed, zero_addr)}),
        ("address", {"minipool": None, "minipools": ("0x1234", mp1_mixed)}),
        ("conflicting", {"minipool": mp0_mixed, "minipools": (mp1_mixed,)}),
        ("conflicting", {"minipool": mp0_mixed, "minipools": (mp0_mixed, mp1_mixed)}),
    ):
        with pytest.raises(ValueError, match=pattern):
            _sample_inventory_packed_intent(**override)
    for bad_mps in ([mp0_mixed], mp0_mixed, [mp0_mixed, mp1_mixed]):
        with pytest.raises(TypeError, match="tuple"):
            _sample_inventory_packed_intent(minipool=None, minipools=bad_mps)

    # 3. Atomic Ekubo 1d (132B): exact byte layout (`poolConfig`, `minipool`, `word0`, `word1`).
    ek_1d = _sample_atomic_ekubo_packed_intent(minipools=(mp0_mixed,))
    assert ek_1d.minipools == (mp0_mixed.lower(),)
    ek_w0, ek_w1 = pack_atomic_ekubo_burn_words(ek_1d)
    ek_cfg_bytes = bytes.fromhex(ek_1d.pool_config[2:])
    ek_cd_1d = encode_atomic_ekubo_burn_packed_calldata(ek_1d)
    assert len(ek_cd_1d) == 132
    assert ek_cd_1d[:4] == ATOMIC_EKUBO_BURN_PACKED1_SELECTOR
    assert ek_cd_1d[4:36] == ek_cfg_bytes
    assert ek_cd_1d[36:68] == b"\x00" * 12 + bytes.fromhex(mp0_mixed[2:])
    assert ek_cd_1d[68:100] == ek_w0.to_bytes(32, "big")
    assert ek_cd_1d[100:132] == ek_w1.to_bytes(32, "big")
    assert ek_cd_1d == ATOMIC_EKUBO_BURN_PACKED1_SELECTOR + encode(
        ["bytes32", "address", "uint256", "uint256"],
        [ek_cfg_bytes, Web3.to_checksum_address(mp0_mixed), ek_w0, ek_w1],
    )
    assert "0x" + ek_cd_1d.hex() == drill_encode_atomic_ekubo_packed(
        pool_config=ek_1d.pool_config,
        abs_swap_amount_wei=ek_1d.abs_swap_amount_wei,
        sqrt_ratio_limit=ek_1d.sqrt_ratio_limit,
        bribe_wei=ek_1d.bribe_wei,
        min_reth_out_wei=ek_1d.min_reth_out_wei,
        deadline=ek_1d.deadline,
        min_net_eth_after_bribe_wei=ek_1d.min_net_eth_after_bribe_wei,
        skip_ahead=ek_1d.skip_ahead,
        minipools=(mp0_mixed,),
    )
    ek_env_1d = build_atomic_ekubo_packed_bundle_envelope(
        ek_1d,
        raw_txs=(_SYNTHETIC_TX_1,),
        target_block=26_735_503,
        state_block_number=26_735_502,
        min_timestamp=1_760_000_000,
        max_timestamp=1_760_000_024,
        expected_gross_wei=1_000_000_000_000_000,
        max_fee_per_gas_wei=2_250_000_000,
        policy=policy,
        simulation_method="mev_simBundle",
    )
    assert ek_env_1d.executor_mode == "atomic_ekubo"
    assert ek_env_1d.shadow_only is True
    assert ek_env_1d.execution_eligible is False
    assert ek_env_1d.release_permitted is False

    # 4. Atomic wstETH 2-hop 1d (196B): exact byte layout (`ekuboPoolConfig`, `minipool`, `w0..w3`).
    th_1d = _sample_atomic_wsteth_two_hop_packed_intent(minipools=(mp1_mixed,))
    assert th_1d.minipools == (mp1_mixed.lower(),)
    th_w0, th_w1, th_w2, th_w3 = pack_atomic_wsteth_two_hop_words(th_1d)
    th_cfg_bytes = bytes.fromhex(th_1d.ekubo_pool_config[2:])
    th_cd_1d = encode_atomic_wsteth_two_hop_packed_calldata(th_1d)
    assert len(th_cd_1d) == 196
    assert th_cd_1d[:4] == ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
    assert th_cd_1d[4:36] == th_cfg_bytes
    assert th_cd_1d[36:68] == b"\x00" * 12 + bytes.fromhex(mp1_mixed[2:])
    assert th_cd_1d[68:100] == th_w0.to_bytes(32, "big")
    assert th_cd_1d[100:132] == th_w1.to_bytes(32, "big")
    assert th_cd_1d[132:164] == th_w2.to_bytes(32, "big")
    assert th_cd_1d[164:196] == th_w3.to_bytes(32, "big")
    assert th_cd_1d == ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR + encode(
        ["bytes32", "address", "uint256", "uint256", "uint256", "uint256"],
        [th_cfg_bytes, Web3.to_checksum_address(mp1_mixed), th_w0, th_w1, th_w2, th_w3],
    )
    assert "0x" + th_cd_1d.hex() == drill_encode_twohop_packed(
        ekubo_pool_config=th_1d.ekubo_pool_config,
        intermediate_token=th_1d.intermediate_token,
        univ4_fee=th_1d.univ4_fee,
        univ4_tick_spacing=th_1d.univ4_tick_spacing,
        ekubo_skip_ahead=th_1d.ekubo_skip_ahead,
        reth_out_wei=th_1d.reth_out_wei,
        ekubo_sqrt_ratio_limit=th_1d.ekubo_sqrt_ratio_limit,
        bribe_wei=th_1d.bribe_wei,
        max_eth_owed_wei=th_1d.max_eth_owed_wei,
        min_reth_out_wei=th_1d.min_reth_out_wei,
        deadline=th_1d.deadline,
        univ4_sqrt_price_limit_x96=th_1d.univ4_sqrt_price_limit_x96,
        min_net_eth_after_bribe_wei=th_1d.min_net_eth_after_bribe_wei,
        minipools=(mp1_mixed,),
        reth_address=th_1d.reth_address,
    )
    th_env_1d = build_atomic_wsteth_two_hop_packed_bundle_envelope(
        th_1d,
        raw_txs=(_SYNTHETIC_TX_2,),
        target_block=26_735_503,
        state_block_number=26_735_502,
        min_timestamp=1_760_000_000,
        max_timestamp=1_760_000_024,
        expected_gross_wei=1_000_000_000_000_000,
        max_fee_per_gas_wei=2_250_000_000,
        policy=policy,
        simulation_method="eth_callBundle",
    )
    assert th_env_1d.executor_mode == "atomic_wsteth_two_hop"
    assert th_env_1d.shadow_only is True
    assert th_env_1d.execution_eligible is False
    assert th_env_1d.release_permitted is False

    # 5. Dynamic compiled ABI parity against contracts/out/*.json whenever Packed1/Packed2 exist.
    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    artifacts_dir = Path(env_out) if env_out else Path("contracts/out")
    w3 = Web3(Web3.HTTPProvider("http://127.0.0.1:9"))

    inv_artifact = artifacts_dir / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
    if inv_artifact.is_file():
        inv_json = json.loads(inv_artifact.read_text(encoding="utf-8"))
        inv_ids: dict[str, str] = inv_json.get("methodIdentifiers", {})
        assert inv_ids[INVENTORY_PACKED_0D_SIGNATURE] == INVENTORY_PACKED_0D_SELECTOR.hex()
        assert inv_ids[INVENTORY_PACKED_1D_SIGNATURE] == INVENTORY_PACKED_1D_SELECTOR.hex()
        if INVENTORY_BURN_PACKED2_SIGNATURE in inv_ids:
            assert (
                inv_ids[INVENTORY_BURN_PACKED2_SIGNATURE] == INVENTORY_BURN_PACKED2_SELECTOR.hex()
            )
            inv_contract = w3.eth.contract(
                address=Web3.to_checksum_address("0x" + "33" * 20),
                abi=inv_json["abi"],
            )
            fn_2d = inv_contract.functions.executeInventoryBurnPacked2(
                inv_w0,
                inv_w1,
                Web3.to_checksum_address(mp0_mixed),
                Web3.to_checksum_address(mp1_mixed),
            )
            assert _encode_calldata(fn_2d).lower() == "0x" + inv_cd_2d.hex()

    atomic_artifact = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    )
    if atomic_artifact.is_file():
        atomic_json = json.loads(atomic_artifact.read_text(encoding="utf-8"))
        atomic_ids: dict[str, str] = atomic_json.get("methodIdentifiers", {})
        assert atomic_ids[ATOMIC_EKUBO_PACKED_SIGNATURE] == ATOMIC_EKUBO_PACKED_SELECTOR.hex()
        assert (
            atomic_ids[ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE]
            == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR.hex()
        )
        atomic_contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x" + "44" * 20),
            abi=atomic_json["abi"],
        )
        if ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE in atomic_ids:
            assert (
                atomic_ids[ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE]
                == ATOMIC_EKUBO_BURN_PACKED1_SELECTOR.hex()
            )
            fn_ek_1d = atomic_contract.functions.executeAtomicBurnEkuboPacked1(
                ek_cfg_bytes,
                Web3.to_checksum_address(mp0_mixed),
                ek_w0,
                ek_w1,
            )
            assert _encode_calldata(fn_ek_1d).lower() == "0x" + ek_cd_1d.hex()
        if ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE in atomic_ids:
            assert (
                atomic_ids[ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE]
                == ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR.hex()
            )
            fn_th_1d = atomic_contract.functions.executeAtomicBurnWstethTwoHopPacked1(
                th_cfg_bytes,
                Web3.to_checksum_address(mp1_mixed),
                th_w0,
                th_w1,
                th_w2,
                th_w3,
            )
            assert _encode_calldata(fn_th_1d).lower() == "0x" + th_cd_1d.hex()


# ---------------------------------------------------------------------------
# Wave 61: Non-Splitting 2-tx Sequential PBS Bundle Spec (BuilderNet/Titan/Beaver)
# ---------------------------------------------------------------------------


def _reseal_unsigned_seq_2tx_spec(spec_dict: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in spec_dict.items() if k != "spec_sha256"}
    return {**body, "spec_sha256": sha256_hex(canonical_json(body))}


def test_unsigned_sequential_2tx_pbs_bundle_spec_construction_refund_alignment_and_isolation() -> (
    None
):
    """Non-splitting 2-tx spec enforces BuilderNet/Titan/Beaver invariants & signed isolation."""
    assert DUAL_DEEP_SEQUENTIAL_2TX_EXECUTOR_MODE == "dual_deep_sequential_2tx"
    assert DUAL_DEEP_SEQUENTIAL_2TX_EXECUTOR_MODE in ALLOWED_EXECUTOR_MODES
    assert DUAL_DEEP_SEQUENTIAL_2TX_EXECUTOR_MODE in ATOMIC_EXECUTOR_MODES
    assert frozenset({"eth_callBundle", "mev_simBundle"}) == ALLOWED_SIMULATION_METHODS
    assert {"eth_sendBundle", "mev_sendBundle"}.issubset(FORBIDDEN_SUBMISSION_METHODS)
    assert DEFAULT_PBS_BUILDERS_BY_NAME["buildernet"] == PbsBuilderEndpoint(
        name="buildernet",
        rpc_url="https://rpc.buildernet.org",
        protocol="mev_simBundle",
    )

    sha1 = "a" * 64
    sha2 = "b" * 64
    state_blk = 26_759_050
    ts = 1_767_500_000

    # 1. Full final-tx bribe back-loading (Titan refundIndex / Beaverbuild default final-tx).
    spec_final = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=state_blk,
        timestamp=ts,
        tx1_calldata_sha256=sha1,
        tx2_calldata_sha256=sha2,
        tx1_bribe_wei=0,
        tx2_bribe_wei=12_500_000_000_000_000,
    )
    assert isinstance(spec_final, UnsignedSequential2TxPbsBundleSpec)
    assert not isinstance(spec_final, PbsBundleEnvelope)
    d_final = spec_final.to_dict()
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(d_final) is True

    # Deterministic bit-exact self-hash.
    spec_final_2 = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=state_blk,
        timestamp=ts,
        tx1_calldata_sha256=sha1,
        tx2_calldata_sha256=sha2,
        tx1_bribe_wei=0,
        tx2_bribe_wei=12_500_000_000_000_000,
    )
    assert spec_final.spec_sha256 == spec_final_2.spec_sha256
    assert canonical_json(d_final) == canonical_json(spec_final_2.to_dict())

    assert d_final["schema"] == UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA
    assert d_final["executor_mode"] == "dual_deep_sequential_2tx"
    assert d_final["tx_count"] == 2
    assert (
        d_final["tx_order"] == list(SEQUENTIAL_2TX_TX_ORDER) == ["ekubo_direct", "wsteth_two_hop"]
    )
    assert d_final["nonce_offsets"] == list(SEQUENTIAL_2TX_NONCE_OFFSETS) == [0, 1]
    assert d_final["reverting_tx_hashes"] == []
    assert d_final["dropping_tx_hashes"] == []
    assert d_final["can_revert_flags"] == [False, False]
    assert d_final["allow_partial_inclusion"] is False
    assert d_final["strict_sequential_nonce_order"] is True
    assert d_final["shadow_only"] is True
    assert d_final["unsigned_only"] is True
    assert d_final["raw_signed_tx_present"] is False
    assert d_final["broadcast_attempted"] is False
    assert d_final["execution_eligible"] is False
    assert d_final["release_permitted"] is False
    assert d_final["promotion_evaluated"] is False
    assert d_final["counts_toward_direct_5bps_gate"] is False
    assert d_final["combined_bribe_wei"] == 12_500_000_000_000_000
    assert d_final["final_tx_bribe_share_bps"] == 10_000
    assert d_final["bribe_concentrated_on_final_tx"] is True
    assert d_final["builder_refund_alignment_note"] == REFUND_ALIGNMENT_FINAL_TX

    eth_prev = d_final["eth_call_bundle_preview"]
    assert eth_prev == {
        "method": "eth_callBundle",
        "tx_placeholders": [f"unsigned_tx0:{sha1}", f"unsigned_tx1:{sha2}"],
        "blockNumber": hex(state_blk + 1),
        "stateBlockNumber": hex(state_blk),
        "timestamp": ts,
        "revertingTxHashes": [],
        "droppingTxHashes": [],
    }
    mev_prev = d_final["mev_sim_bundle_preview"]
    assert mev_prev == {
        "method": "mev_simBundle",
        "version": "v0.1",
        "inclusion": {"block": hex(state_blk + 1), "maxBlock": hex(state_blk + 1)},
        "body": [
            {"tx_placeholder": f"unsigned_tx0:{sha1}", "canRevert": False},
            {"tx_placeholder": f"unsigned_tx1:{sha2}", "canRevert": False},
        ],
        "privacy": {
            "hints": [],
            "builders": list(DEFAULT_SEQUENTIAL_2TX_PBS_BUILDERS),
        },
    }
    assert mev_prev["privacy"]["builders"] == ["buildernet", "titan", "beaverbuild", "flashbots"]

    # 2. Solvent split bribe telemetry.
    spec_split = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=state_blk,
        timestamp=ts,
        tx1_calldata_sha256=sha1,
        tx2_calldata_sha256=sha2,
        tx1_bribe_wei=3_000,
        tx2_bribe_wei=7_000,
    )
    assert spec_split.combined_bribe_wei == 10_000
    assert spec_split.final_tx_bribe_share_bps == 7_000
    assert spec_split.bribe_concentrated_on_final_tx is False
    assert spec_split.builder_refund_alignment_note == REFUND_ALIGNMENT_SOLVENT_SPLIT
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(spec_split.to_dict()) is True

    # 3. Zero-bribe telemetry.
    spec_zero = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=state_blk,
        timestamp=ts,
        tx1_calldata_sha256=sha1,
        tx2_calldata_sha256=sha2,
        tx1_bribe_wei=0,
        tx2_bribe_wei=0,
    )
    assert spec_zero.combined_bribe_wei == 0
    assert spec_zero.final_tx_bribe_share_bps == 0
    assert spec_zero.bribe_concentrated_on_final_tx is False
    assert spec_zero.builder_refund_alignment_note == REFUND_ALIGNMENT_ZERO_BRIBE
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(spec_zero.to_dict()) is True

    # 4. Signed PbsBundleEnvelope validators & payload builders NEVER accept unsigned specs.
    policy = PbsBundlePolicy()
    with pytest.raises(TypeError, match="PbsBundleEnvelope"):
        validate_pbs_bundle_envelope(spec_final, 200_000_000, policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PbsBundleEnvelope"):
        build_eth_call_bundle_payload(spec_final)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PbsBundleEnvelope"):
        build_mev_sim_bundle_payload(spec_final)  # type: ignore[arg-type]
    sim_dummy = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=0,
        gas_used=500_000,
        eth_received_wei=10**15,
        bribe_wei=0,
        tx_gas_fee_wei=10**14,
    )
    with pytest.raises(TypeError, match="PbsBundleEnvelope"):
        reconcile_bundle_simulation(spec_final, sim_dummy)  # type: ignore[arg-type]

    # 5. Constructor & dataclass fail-closed rejections.
    with pytest.raises(ValueError, match="target_block_number"):
        build_unsigned_sequential_2tx_pbs_bundle_spec(
            state_block_number=state_blk,
            target_block_number=state_blk + 2,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=0,
            tx2_bribe_wei=100,
        )
    with pytest.raises(ValueError, match="reverting_tx_hashes"):
        UnsignedSequential2TxPbsBundleSpec(
            state_block_number=state_blk,
            target_block_number=state_blk + 1,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=0,
            tx2_bribe_wei=100,
            combined_bribe_wei=100,
            final_tx_bribe_share_bps=10_000,
            bribe_concentrated_on_final_tx=True,
            builder_refund_alignment_note=REFUND_ALIGNMENT_FINAL_TX,
            reverting_tx_hashes=("0x" + "11" * 32,),
        )
    with pytest.raises(ValueError, match="dropping_tx_hashes"):
        UnsignedSequential2TxPbsBundleSpec(
            state_block_number=state_blk,
            target_block_number=state_blk + 1,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=0,
            tx2_bribe_wei=100,
            combined_bribe_wei=100,
            final_tx_bribe_share_bps=10_000,
            bribe_concentrated_on_final_tx=True,
            builder_refund_alignment_note=REFUND_ALIGNMENT_FINAL_TX,
            dropping_tx_hashes=("0x" + "22" * 32,),
        )
    with pytest.raises(ValueError, match="can_revert_flags"):
        UnsignedSequential2TxPbsBundleSpec(
            state_block_number=state_blk,
            target_block_number=state_blk + 1,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=0,
            tx2_bribe_wei=100,
            combined_bribe_wei=100,
            final_tx_bribe_share_bps=10_000,
            bribe_concentrated_on_final_tx=True,
            builder_refund_alignment_note=REFUND_ALIGNMENT_FINAL_TX,
            can_revert_flags=(False, True),
        )
    with pytest.raises(ValueError, match="allow_partial_inclusion"):
        UnsignedSequential2TxPbsBundleSpec(
            state_block_number=state_blk,
            target_block_number=state_blk + 1,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=0,
            tx2_bribe_wei=100,
            combined_bribe_wei=100,
            final_tx_bribe_share_bps=10_000,
            bribe_concentrated_on_final_tx=True,
            builder_refund_alignment_note=REFUND_ALIGNMENT_FINAL_TX,
            allow_partial_inclusion=True,
        )
    with pytest.raises(TypeError, match="strict int"):
        build_unsigned_sequential_2tx_pbs_bundle_spec(
            state_block_number=state_blk,
            timestamp=ts,
            tx1_calldata_sha256=sha1,
            tx2_calldata_sha256=sha2,
            tx1_bribe_wei=False,
            tx2_bribe_wei=100,
        )


def test_verify_unsigned_sequential_2tx_pbs_bundle_spec_tamper_matrix() -> None:
    """Fail-closed tamper matrix rejects raw and resealed non-splitting or safety violations."""
    base = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=26_759_050,
        timestamp=1_767_500_000,
        tx1_calldata_sha256="c" * 64,
        tx2_calldata_sha256="d" * 64,
        tx1_bribe_wei=0,
        tx2_bribe_wei=5_000_000_000_000_000,
    ).to_dict()
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(base) is True

    # Non-mapping & raw digest mismatch.
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(None) is False
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec([]) is False
    bad_digest = copy.deepcopy(base)
    bad_digest["spec_sha256"] = "0" * 64
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(bad_digest) is False

    def _mut(fn: Any) -> dict[str, Any]:
        doc = copy.deepcopy(base)
        fn(doc)
        return _reseal_unsigned_seq_2tx_spec(doc)

    tamper_cases: list[tuple[str, dict[str, Any]]] = [
        ("extra_key", _mut(lambda d: d.update({"extra": 1}))),
        ("missing_key", _mut(lambda d: d.pop("dropping_tx_hashes"))),
        ("float_value", _mut(lambda d: d.update({"tx1_bribe_wei": 0.0}))),
        ("bad_schema", _mut(lambda d: d.update({"schema": "oasis.pbs.v99"}))),
        ("bad_chain_id", _mut(lambda d: d.update({"chain_id": 8453}))),
        ("bad_executor_mode", _mut(lambda d: d.update({"executor_mode": "atomic_ekubo"}))),
        ("bad_tx_count", _mut(lambda d: d.update({"tx_count": 1}))),
        (
            "swapped_tx_order",
            _mut(lambda d: d.update({"tx_order": ["wsteth_two_hop", "ekubo_direct"]})),
        ),
        ("bool_nonce_offsets", _mut(lambda d: d.update({"nonce_offsets": [False, True]}))),
        ("non_contiguous_nonce", _mut(lambda d: d.update({"nonce_offsets": [0, 2]}))),
        (
            "target_block_gap",
            _mut(lambda d: d.update({"target_block_number": d["state_block_number"] + 2})),
        ),
        (
            "non_empty_reverting_hashes",
            _mut(lambda d: d.update({"reverting_tx_hashes": ["0x" + "11" * 32]})),
        ),
        (
            "non_empty_dropping_hashes",
            _mut(lambda d: d.update({"dropping_tx_hashes": ["0x" + "22" * 32]})),
        ),
        ("can_revert_tx0_true", _mut(lambda d: d.update({"can_revert_flags": [True, False]}))),
        ("can_revert_tx1_true", _mut(lambda d: d.update({"can_revert_flags": [False, True]}))),
        ("allow_partial_true", _mut(lambda d: d.update({"allow_partial_inclusion": True}))),
        ("strict_order_false", _mut(lambda d: d.update({"strict_sequential_nonce_order": False}))),
        ("shadow_only_false", _mut(lambda d: d.update({"shadow_only": False}))),
        ("unsigned_only_false", _mut(lambda d: d.update({"unsigned_only": False}))),
        ("raw_signed_present", _mut(lambda d: d.update({"raw_signed_tx_present": True}))),
        ("broadcast_attempted", _mut(lambda d: d.update({"broadcast_attempted": True}))),
        ("execution_eligible", _mut(lambda d: d.update({"execution_eligible": True}))),
        ("release_permitted", _mut(lambda d: d.update({"release_permitted": True}))),
        ("promotion_evaluated", _mut(lambda d: d.update({"promotion_evaluated": True}))),
        ("direct_5bps_gate", _mut(lambda d: d.update({"counts_toward_direct_5bps_gate": True}))),
        ("combined_bribe_mismatch", _mut(lambda d: d.update({"combined_bribe_wei": 1}))),
        ("share_bps_mismatch", _mut(lambda d: d.update({"final_tx_bribe_share_bps": 9_999}))),
        (
            "concentrated_flag_flip",
            _mut(lambda d: d.update({"bribe_concentrated_on_final_tx": False})),
        ),
        (
            "refund_note_tampered",
            _mut(lambda d: d.update({"builder_refund_alignment_note": "custom"})),
        ),
        (
            "eth_call_send_bundle_method",
            _mut(lambda d: d["eth_call_bundle_preview"].update({"method": "eth_sendBundle"})),
        ),
        (
            "eth_call_non_empty_reverting",
            _mut(
                lambda d: d["eth_call_bundle_preview"].update(
                    {"revertingTxHashes": ["0x" + "aa" * 32]}
                )
            ),
        ),
        (
            "eth_call_non_empty_dropping",
            _mut(
                lambda d: d["eth_call_bundle_preview"].update(
                    {"droppingTxHashes": ["0x" + "bb" * 32]}
                )
            ),
        ),
        (
            "eth_call_tx_placeholder_mismatch",
            _mut(
                lambda d: d["eth_call_bundle_preview"].update(
                    {"tx_placeholders": ["unsigned_tx0:" + "e" * 64, "unsigned_tx1:" + "d" * 64]}
                )
            ),
        ),
        (
            "eth_call_raw_txs_injected",
            _mut(lambda d: d["eth_call_bundle_preview"].update({"txs": ["0xdeadbeef"]})),
        ),
        (
            "mev_sim_send_bundle_method",
            _mut(lambda d: d["mev_sim_bundle_preview"].update({"method": "mev_sendBundle"})),
        ),
        (
            "mev_sim_can_revert_tx0_true",
            _mut(lambda d: d["mev_sim_bundle_preview"]["body"][0].update({"canRevert": True})),
        ),
        (
            "mev_sim_can_revert_tx1_true",
            _mut(lambda d: d["mev_sim_bundle_preview"]["body"][1].update({"canRevert": True})),
        ),
        (
            "mev_sim_max_block_drift",
            _mut(
                lambda d: d["mev_sim_bundle_preview"]["inclusion"].update(
                    {"maxBlock": hex(d["target_block_number"] + 1)}
                )
            ),
        ),
        (
            "mev_sim_non_empty_hints",
            _mut(lambda d: d["mev_sim_bundle_preview"]["privacy"].update({"hints": ["calldata"]})),
        ),
        (
            "mev_sim_builders_mismatch",
            _mut(lambda d: d["mev_sim_bundle_preview"]["privacy"].update({"builders": ["titan"]})),
        ),
    ]
    for label, mutated in tamper_cases:
        assert verify_unsigned_sequential_2tx_pbs_bundle_spec(mutated) is False, (
            f"tamper case {label!r} unexpectedly passed verification"
        )
