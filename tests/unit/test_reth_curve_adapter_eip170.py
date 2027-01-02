"""Deterministic unit tests for Wave 66 Track 3 Curve EIP-170 Bytecode Audit & Packed Codec."""

import ast
import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from eth_hash.auto import keccak

from oasis_agent.fastpath import pbs_bundle
from oasis_agent.fastpath import reth_curve_adapter_spec as spec_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_disjoint as eval_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_monitor as mon_mod
from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.reth_saturn_unlock_calendar import strict_json_loads
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_FEE_U64,
    EKUBO_ETH_WSTETH_POOL_CONFIG,
    EKUBO_ETH_WSTETH_TICK_SPACING,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import audit_reth_curve_adapter_eip170 as audit_cli

WAD = 10**18
INCUMBENT_RUNTIME_BYTES = 22_147
INCUMBENT_CREATION_BYTES = 22_980
REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE_ARTIFACT_PATH = REPO_ROOT.joinpath(
    "contracts",
    "out",
    "OasisAtomicRethBurnExecutor.sol",
    "OasisAtomicRethBurnExecutor.json",
)
EXECUTOR_SOL_PATH = REPO_ROOT.joinpath("contracts", "src", "OasisAtomicRethBurnExecutor.sol")


# ---------------------------------------------------------------------------
# Deterministic synthetic fixtures (100% pure-integer, zero secret-like literals)
# ---------------------------------------------------------------------------


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _make_synthetic_artifact(
    *,
    runtime_size: int = INCUMBENT_RUNTIME_BYTES,
    creation_size: int = INCUMBENT_CREATION_BYTES,
    include_method_ids: bool = True,
    link_refs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    runtime_hex = "0x" + ("60" * runtime_size)
    creation_hex = "0x" + ("61" * creation_size)
    artifact: dict[str, Any] = {
        "bytecode": {
            "object": creation_hex,
            "linkReferences": {} if link_refs is None else link_refs,
        },
        "deployedBytecode": {
            "object": runtime_hex,
            "linkReferences": {} if link_refs is None else link_refs,
        },
    }
    if include_method_ids:
        artifact["methodIdentifiers"] = {
            sig: sel[2:] for sel, sig in spec_mod.EXISTING_EXECUTOR_AND_PBS_SELECTORS.items()
        }
    return artifact


def _make_verified_monitor_report(
    *,
    verdicts: tuple[str, ...],
    hit_tick_caps: tuple[bool, ...] | None = None,
    same_block_flags: tuple[bool, ...] | None = None,
    min_samples_for_recommendation: int = mon_mod.DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION,
) -> dict[str, Any]:
    """Construct a genuine canonically sealed ``oasis.reth-tri-deep-fluid-disjoint-monitor.v1``."""
    n = len(verdicts)
    caps = (False,) * n if hit_tick_caps is None else hit_tick_caps
    sbs = (True,) * n if same_block_flags is None else same_block_flags
    assert len(caps) == n and len(sbs) == n

    rows: list[dict[str, Any]] = []
    base_block = 26_761_807
    for idx in range(n):
        blk = base_block + idx * 100
        blk_hash = f"0x{(blk + 1):064x}"
        rep_sha = sha256_hex(f"synthetic-eval-report-{blk}-{verdicts[idx]}".encode())
        drift = 0 if sbs[idx] else 2
        d_beats = (
            6
            if verdicts[idx] == eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
            else 0
        )
        rows.append(
            {
                "block_number": blk,
                "block_hash": blk_hash,
                "report_sha256": rep_sha,
                "file_sha256": None,
                "sample_source": mon_mod.SAMPLE_SOURCE_OFFLINE,
                "eval_capture_mode": eval_mod.CAPTURE_MODE_OFFLINE,
                "eval_rpc_requests_used": 0,
                "same_block_all_four": sbs[idx],
                "max_block_drift": drift,
                "ekubo_eth_wsteth_capacity_wsteth_wei": str((61 if caps[idx] else 132) * WAD),
                "ekubo_hit_tick_cap": caps[idx],
                "fluid_available_wsteth_wei": str(9_940 * WAD),
                "curve_reth_reserve_wei": str(46 * WAD),
                "max_candidate_c_gain_wei": str(118_000_000_000_000_000),
                "max_candidate_d_gain_wei": str(
                    132_000_000_000_000_000 if d_beats > 0 else 117_000_000_000_000_000
                ),
                "max_candidate_d_vs_c_gain_wei": str(
                    14_000_000_000_000_000 if d_beats > 0 else -1_000_000_000_000_000
                ),
                "max_shared_first_hop_slippage_wei": str(
                    14_000_000_000_000_000 if caps[idx] else 923_000_000_000_000
                ),
                "candidate_d_beats_c_cells": d_beats,
                "total_cells": 30,
                "candidate_d_disjoint_pools_verified": True,
                "eip170_architecture_verdict": verdicts[idx],
            }
        )

    same_block_rows = [r for r in rows if r["same_block_all_four"] is True]
    same_block_count = len(same_block_rows)
    cross_block_count = n - same_block_count

    all_bucket = mon_mod._compute_verdict_bucket(rows)
    sb_bucket = mon_mod._compute_verdict_bucket(same_block_rows)
    dists = mon_mod._compute_distributions(rows)
    rolling_dec = mon_mod._compute_rolling_decision_section(
        same_block_bucket=sb_bucket,
        cross_block_sample_count=cross_block_count,
        min_samples_for_recommendation=min_samples_for_recommendation,
        companion_majority_threshold_bps=mon_mod.DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
        ekubo_tick_cap_cliff_threshold_bps=mon_mod.DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
        monolithic_curve_majority_threshold_bps=(
            mon_mod.DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS
        ),
    )

    rep_shas = [str(r["report_sha256"]) for r in rows]
    blk_nums = [int(r["block_number"]) for r in rows]
    blk_hashes = [str(r["block_hash"]) for r in rows]
    sources = [str(r["sample_source"]) for r in rows]

    binding_sha = mon_mod.compute_monitor_binding_sha256(
        chain_id=MAINNET_CHAIN_ID,
        monitor_capture_mode=mon_mod.MONITOR_CAPTURE_MODE_OFFLINE,
        source_eval_report_sha256s=rep_shas,
        block_numbers=blk_nums,
        block_hashes=blk_hashes,
        sample_sources=sources,
        min_samples_for_recommendation=min_samples_for_recommendation,
        companion_majority_threshold_bps=mon_mod.DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
        ekubo_tick_cap_cliff_threshold_bps=mon_mod.DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
        monolithic_curve_majority_threshold_bps=(
            mon_mod.DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS
        ),
        live_sample_offsets=None,
        live_head_block_number=None,
    )

    non_auth = {
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unsealed: dict[str, Any] = {
        "schema": mon_mod.TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "disclaimer": mon_mod.DISCLAIMER,
        **non_auth,
        "provenance": {
            "chain_id": MAINNET_CHAIN_ID,
            "monitor_capture_mode": mon_mod.MONITOR_CAPTURE_MODE_OFFLINE,
            "monitor_rpc_url_redacted": None,
            "source_eval_schema": mon_mod.SOURCE_EVAL_SCHEMA,
            "source_eval_count": n,
            "existing_eval_count": n,
            "live_captured_eval_count": 0,
            "head_query_requests_used": 0,
            "live_capture_requests_used": 0,
            "total_monitor_rpc_requests_used": 0,
            "source_eval_report_sha256s": rep_shas,
            "source_eval_file_sha256s": None,
            "source_evals_digest_sha256": sha256_hex(canonical_json(rep_shas)),
            "median_formula": mon_mod.MEDIAN_FORMULA,
            "rate_bps_formula": mon_mod.RATE_BPS_FORMULA,
            "recommendation_cohort": mon_mod.RECOMMENDATION_COHORT,
            "monitor_binding_sha256": binding_sha,
        },
        "parameters": {
            "min_samples_for_recommendation": min_samples_for_recommendation,
            "companion_majority_threshold_bps": mon_mod.DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
            "ekubo_tick_cap_cliff_threshold_bps": (
                mon_mod.DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS
            ),
            "monolithic_curve_majority_threshold_bps": (
                mon_mod.DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS
            ),
            "live_sample_offsets": None,
            "live_head_block_number": None,
        },
        "window_summary": {
            "sample_count": n,
            "same_block_sample_count": same_block_count,
            "cross_block_sample_count": cross_block_count,
            "same_block_rate_bps": mon_mod.compute_rate_bps(same_block_count, n),
            "first_block_number": blk_nums[0],
            "last_block_number": blk_nums[-1],
            "block_span": blk_nums[-1] - blk_nums[0],
            "strictly_increasing_blocks": True,
            "max_observed_block_drift": max(int(r["max_block_drift"]) for r in rows),
            "rolling_architecture_recommendation": str(
                rolling_dec["rolling_architecture_recommendation"]
            ),
            **non_auth,
        },
        "depth_and_regime_distributions": dists,
        "verdict_breakdown": {
            "all_samples": all_bucket,
            "same_block_only": sb_bucket,
        },
        "rolling_architecture_decision": rolling_dec,
        "safety_invariants": {
            "all_inputs_verified": True,
            "all_candidate_d_disjoint_pools_verified": True,
            "all_same_block_all_four": cross_block_count == 0,
            "all_live_samples_zero_drift": True,
            "unique_report_sha256s_verified": True,
            "unique_block_bindings_verified": True,
            "chronological_order_verified": True,
            "strictly_increasing_live_blocks_verified": True,
            "zero_paid_rpc_verified": True,
            "all_non_authority_flags_locked": True,
        },
        "per_block_samples": rows,
    }
    sealed = mon_mod.seal_reth_tri_deep_fluid_monitor_report(unsealed)
    assert mon_mod.verify_reth_tri_deep_fluid_monitor_report(sealed) is True
    return sealed


@pytest.fixture(scope="module")
def baseline_ready_report() -> dict[str, Any]:
    artifact = _make_synthetic_artifact()
    monitor = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        )
    )
    report = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        artifact,
        monitor_report=monitor,
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(report) is True
    return report


# ---------------------------------------------------------------------------
# Group 1: Foundry Artifact Bytecode Measurement (Synthetic + Live Compiled)
# ---------------------------------------------------------------------------


def test_measure_synthetic_incumbent_artifact_exact_eip170_and_eip3860() -> None:
    artifact = _make_synthetic_artifact()
    bm = spec_mod.measure_executor_bytecode_from_artifact(artifact)
    _assert_no_floats(bm)
    assert bm["contract_name"] == "OasisAtomicRethBurnExecutor"
    assert bm["contract_modified"] is False
    assert bm["runtime_bytecode_bytes"] == 22_147
    assert bm["eip170_limit_bytes"] == 24_576
    assert bm["remaining_eip170_margin_bytes"] == 2_429
    assert bm["within_eip170_limit"] is True
    assert bm["creation_bytecode_bytes"] == 22_980
    assert bm["eip3860_initcode_limit_bytes"] == 49_152
    assert bm["remaining_eip3860_margin_bytes"] == 49_152 - 22_980
    assert bm["within_eip3860_limit"] is True
    raw_rt = bytes.fromhex("60" * 22_147)
    raw_cr = bytes.fromhex("61" * 22_980)
    assert bm["runtime_bytecode_keccak256"] == "0x" + keccak(raw_rt).hex()
    assert bm["runtime_bytecode_sha256"] == sha256_hex(raw_rt)
    assert bm["creation_bytecode_keccak256"] == "0x" + keccak(raw_cr).hex()
    assert bm["creation_bytecode_sha256"] == sha256_hex(raw_cr)
    assert bm["artifact_method_selector_count"] == len(spec_mod.EXISTING_EXECUTOR_AND_PBS_SELECTORS)


def test_measure_artifact_from_file_path_and_sha_check(tmp_path: Path) -> None:
    art_path = tmp_path / "OasisAtomicRethBurnExecutor.json"
    raw = canonical_json(_make_synthetic_artifact())
    art_path.write_bytes(raw)
    fsha = sha256_hex(raw)

    bm_path = spec_mod.measure_executor_bytecode_from_artifact(art_path, artifact_file_sha256=fsha)
    bm_str = spec_mod.measure_executor_bytecode_from_artifact(str(art_path))
    assert bm_path == bm_str

    with pytest.raises(ValueError, match="mismatch"):
        spec_mod.measure_executor_bytecode_from_artifact(art_path, artifact_file_sha256="0" * 64)


def test_measure_exact_eip170_and_eip3860_boundaries_and_overflows() -> None:
    at_limit = spec_mod.measure_executor_bytecode_from_artifact(
        _make_synthetic_artifact(runtime_size=24_576, creation_size=49_152)
    )
    assert at_limit["remaining_eip170_margin_bytes"] == 0
    assert at_limit["within_eip170_limit"] is True
    assert at_limit["remaining_eip3860_margin_bytes"] == 0
    assert at_limit["within_eip3860_limit"] is True

    over_limit = spec_mod.measure_executor_bytecode_from_artifact(
        _make_synthetic_artifact(runtime_size=24_577, creation_size=49_153)
    )
    assert over_limit["remaining_eip170_margin_bytes"] == -1
    assert over_limit["within_eip170_limit"] is False
    assert over_limit["remaining_eip3860_margin_bytes"] == -1
    assert over_limit["within_eip3860_limit"] is False


def test_measure_live_compiled_executor_artifact_when_present() -> None:
    if not LIVE_ARTIFACT_PATH.is_file():
        pytest.skip("compiled OasisAtomicRethBurnExecutor.json not present in isolated worktree")
    bm = spec_mod.measure_executor_bytecode_from_artifact(LIVE_ARTIFACT_PATH)
    _assert_no_floats(bm)
    assert bm["contract_modified"] is False
    assert 1 <= bm["runtime_bytecode_bytes"] <= spec_mod.EIP170_LIMIT_BYTES
    assert bm["runtime_bytecode_bytes"] <= (
        spec_mod.EIP170_LIMIT_BYTES - spec_mod.SAFE_MARGIN_FLOOR_BYTES
    )
    assert bm["remaining_eip170_margin_bytes"] >= spec_mod.SAFE_MARGIN_FLOOR_BYTES
    assert bm["within_eip170_limit"] is True
    assert bm["within_eip3860_limit"] is True
    selectors = spec_mod.extract_artifact_method_selectors(LIVE_ARTIFACT_PATH)
    assert "approvedCurvePools(address)" in selectors.values()
    assert "setApprovedCurvePool(address,address,uint8,uint8)" in selectors.values()
    proof = spec_mod.verify_selector_non_collision(
        spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        artifact_method_identifiers=selectors,
    )
    assert proof["non_colliding"] is True
    report = spec_mod.build_reth_curve_adapter_eip170_audit_report(LIVE_ARTIFACT_PATH)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(report) is True


@pytest.mark.parametrize(
    "bad_artifact",
    [
        {"bytecode": {"object": "0x60"}},  # missing deployedBytecode
        {"deployedBytecode": {"object": "0x60"}},  # missing bytecode
        {"bytecode": {"object": "0x60"}, "deployedBytecode": {"object": "0x"}},  # empty runtime
        {"bytecode": {"object": "0x"}, "deployedBytecode": {"object": "0x60"}},  # empty creation
        {"bytecode": {"object": "0x60"}, "deployedBytecode": {"object": "0x60a"}},  # odd hex
        {"bytecode": {"object": "6060"}, "deployedBytecode": {"object": "0x60"}},  # missing 0x
        {
            "bytecode": {"object": "0x60__$abcd$__"},
            "deployedBytecode": {"object": "0x60"},
        },  # unlinked placeholder
        {
            "bytecode": {"object": "0x60", "linkReferences": {"Lib.sol": {"Lib": []}}},
            "deployedBytecode": {"object": "0x60", "linkReferences": {}},
        },  # non-empty linkReferences
        {
            "bytecode": {"object": "0x60"},
            "deployedBytecode": {"object": "0x60"},
            "methodIdentifiers": {"foo()": "nothex!!"},
        },
        {
            "bytecode": {"object": "0x60"},
            "deployedBytecode": {"object": "0x60"},
            "extra_float": 1.25,
        },
    ],
)
def test_measure_artifact_rejects_malformed_bytecode_and_placeholders(
    bad_artifact: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        spec_mod.measure_executor_bytecode_from_artifact(bad_artifact)


def test_measure_artifact_rejects_symlink_and_wrong_type(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_bytes(canonical_json(_make_synthetic_artifact()))
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        spec_mod.measure_executor_bytecode_from_artifact(link)
    with pytest.raises(TypeError):
        spec_mod.measure_executor_bytecode_from_artifact(12345)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Group 2: Exact Packed Calldata Codec (146 B), Selector Uniqueness & Gas Math
# ---------------------------------------------------------------------------


def test_packed_calldata_field_layout_is_exact_contiguous_146_bytes() -> None:
    offset = 0
    for item in spec_mod.PACKED_CALLDATA_FIELD_LAYOUT:
        assert item["offset_bytes"] == offset
        assert item["size_bytes"] > 0
        offset += item["size_bytes"]
    assert offset == spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES == 146
    assert spec_mod.STANDARD_ABI_EKUBO_WSTETH_CURVE_CALLDATA_BYTES == 356
    assert spec_mod.CALLDATA_BYTES_SAVED_VS_STANDARD_ABI == 210


def test_packed_calldata_encode_decode_roundtrip_and_byte_offsets() -> None:
    intent = spec_mod.build_default_sample_packed_intent()
    encoded = spec_mod.encode_packed_ekubo_wsteth_curve_calldata(intent)
    assert len(encoded) == 146
    assert encoded[0:4] == spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR
    assert "0x" + encoded[4:36].hex() == EKUBO_ETH_WSTETH_POOL_CONFIG
    assert "0x" + encoded[36:56].hex() == spec_mod.PINNED_CURVE_POOL_ADDRESS
    assert encoded[56] == 0
    assert encoded[57] == 1
    assert int.from_bytes(encoded[58:74], "big") == intent.eth_flash_in_wei
    assert int.from_bytes(encoded[74:90], "big") == intent.min_wsteth_out_wei
    assert int.from_bytes(encoded[90:106], "big") == intent.min_reth_out_wei
    assert int.from_bytes(encoded[106:122], "big") == intent.reth_burn_wei
    assert int.from_bytes(encoded[122:130], "big") == intent.coinbase_bribe_wei
    assert int.from_bytes(encoded[130:138], "big") == intent.deadline
    assert int.from_bytes(encoded[138:146], "big") == intent.min_profit_wei

    assert spec_mod.decode_packed_ekubo_wsteth_curve_calldata(encoded) == intent
    assert spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytearray(encoded)) == intent
    assert spec_mod.decode_packed_ekubo_wsteth_curve_calldata("0x" + encoded.hex()) == intent
    assert (
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata("0x" + encoded.hex().upper()) == intent
    )


def test_packed_calldata_extreme_uint_boundaries_roundtrip() -> None:
    intent = spec_mod.EkuboWstethCurvePackedIntent(
        ekubo_pool_config=spec_mod.encode_ekubo_pool_config(spec_mod.UINT64_MAX, 0x7FFF_FFFF),
        curve_pool_address="0x" + spec_mod.PINNED_CURVE_POOL_ADDRESS[2:].upper(),
        i_index=0,
        j_index=1,
        eth_flash_in_wei=spec_mod.UINT128_MAX,
        min_wsteth_out_wei=1,
        min_reth_out_wei=spec_mod.UINT128_MAX,
        reth_burn_wei=1,
        coinbase_bribe_wei=0,
        deadline=spec_mod.UINT64_MAX,
        min_profit_wei=0,
    )
    encoded = spec_mod.encode_packed_ekubo_wsteth_curve_calldata(intent)
    decoded = spec_mod.decode_packed_ekubo_wsteth_curve_calldata(encoded)
    assert decoded == intent
    assert decoded.curve_pool_address == spec_mod.PINNED_CURVE_POOL_ADDRESS


def test_ekubo_pool_config_codec_roundtrip_and_rejections() -> None:
    fee, spacing = spec_mod.decode_ekubo_pool_config(EKUBO_ETH_WSTETH_POOL_CONFIG)
    assert fee == EKUBO_ETH_WSTETH_FEE_U64
    assert spacing == EKUBO_ETH_WSTETH_TICK_SPACING
    assert spec_mod.encode_ekubo_pool_config(fee, spacing) == EKUBO_ETH_WSTETH_POOL_CONFIG

    # Non-zero extension address in top 20 bytes
    bad_ext = "0x" + "11" * 20 + EKUBO_ETH_WSTETH_POOL_CONFIG[42:]
    with pytest.raises(ValueError, match="extension"):
        spec_mod.decode_ekubo_pool_config(bad_ext)
    # Missing concentrated bit 31
    no_conc = "0x" + "00" * 20 + f"{fee:016x}" + f"{spacing:08x}"
    with pytest.raises(ValueError, match="concentrated"):
        spec_mod.decode_ekubo_pool_config(no_conc)
    # Zero tick spacing with concentrated bit
    zero_ts = "0x" + "00" * 20 + f"{fee:016x}" + "80000000"
    with pytest.raises(ValueError, match="tick_spacing"):
        spec_mod.decode_ekubo_pool_config(zero_ts)
    with pytest.raises(ValueError, match="all-zero"):
        spec_mod.decode_ekubo_pool_config("0x" + "00" * 32)


def test_selector_does_not_collide_with_any_sol_or_pbs_bundle_selector() -> None:
    """Independently scan OasisAtomicRethBurnExecutor.sol and pbs_bundle.py for collisions."""
    new_sel = spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX
    assert (
        new_sel
        == "0x"
        + keccak(spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SIGNATURE.encode("ascii"))[:4].hex()
    )
    assert new_sel != "0x00000000"
    assert new_sel != spec_mod.CURVE_EXCHANGE_UINT256_SELECTOR_HEX
    assert new_sel not in spec_mod.EXISTING_EXECUTOR_AND_PBS_SELECTORS

    # Check every *_SELECTOR and *_SIGNATURE attribute exported by pbs_bundle.py.
    pbs_selectors: set[str] = set()
    for attr_name in dir(pbs_bundle):
        val = getattr(pbs_bundle, attr_name)
        if attr_name.endswith("_SELECTOR"):
            if isinstance(val, bytes) and len(val) == 4:
                pbs_selectors.add("0x" + val.hex())
            elif isinstance(val, str) and re.fullmatch(r"0x[0-9a-fA-F]{8}", val):
                pbs_selectors.add(val.lower())
        elif attr_name.endswith("_SIGNATURE") and isinstance(val, str) and "(" in val:
            pbs_selectors.add("0x" + keccak(val.encode("ascii"))[:4].hex())
    assert len(pbs_selectors) >= 7
    assert new_sel not in pbs_selectors

    # Independently check every external/public function name in OasisAtomicRethBurnExecutor.sol
    # is covered by our static registry (zero drift vs live contract source).
    sol_text = EXECUTOR_SOL_PATH.read_text(encoding="utf-8")
    body = sol_text[sol_text.index("contract OasisAtomicRethBurnExecutor") :]
    sol_fn_names = {
        m.group(1)
        for m in re.finditer(r"function\s+(\w+)\s*\([^)]*\)\s*(?:external|public)", body, re.DOTALL)
    }
    registry_fn_names = {
        sig.split("(", 1)[0] for sig in spec_mod.EXISTING_EXECUTOR_AND_PBS_SIGNATURES
    }
    assert sol_fn_names.issubset(registry_fn_names), (
        f"unregistered contract functions: {sorted(sol_fn_names - registry_fn_names)}"
    )


def test_verify_selector_non_collision_rejects_injected_collision() -> None:
    new_sel = spec_mod.ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX
    with pytest.raises(ValueError, match="collides"):
        spec_mod.verify_selector_non_collision(
            new_sel,
            artifact_method_identifiers={"clashFn()": new_sel[2:]},
        )
    with pytest.raises(ValueError, match="collides"):
        spec_mod.verify_selector_non_collision(
            new_sel,
            artifact_method_identifiers={new_sel: "clashFn()"},
        )
    with pytest.raises(ValueError, match="collides"):
        spec_mod.verify_selector_non_collision("0x00000000")


@pytest.mark.parametrize(
    ("overrides", "exc_type"),
    [
        ({"curve_pool_address": "0x0000000000000000000000000000000000000000"}, ValueError),
        ({"curve_pool_address": "0x447ddd4960d9fdbf6af9a790560d0af76795cb08"}, ValueError),
        ({"i_index": 1, "j_index": 0}, ValueError),
        ({"i_index": 0, "j_index": 0}, ValueError),
        ({"i_index": 1, "j_index": 1}, ValueError),
        ({"i_index": 0, "j_index": 2}, ValueError),
        ({"eth_flash_in_wei": 0}, ValueError),
        ({"eth_flash_in_wei": spec_mod.UINT128_MAX + 1}, ValueError),
        ({"min_wsteth_out_wei": 0}, ValueError),
        ({"min_wsteth_out_wei": spec_mod.UINT128_MAX + 1}, ValueError),
        ({"min_reth_out_wei": 0}, ValueError),
        ({"min_reth_out_wei": spec_mod.UINT128_MAX + 1}, ValueError),
        ({"reth_burn_wei": 0}, ValueError),
        ({"reth_burn_wei": spec_mod.UINT128_MAX + 1}, ValueError),
        ({"coinbase_bribe_wei": -1}, ValueError),
        ({"coinbase_bribe_wei": spec_mod.UINT64_MAX + 1}, ValueError),
        ({"deadline": 0}, ValueError),
        ({"deadline": spec_mod.UINT64_MAX + 1}, ValueError),
        ({"min_profit_wei": -1}, ValueError),
        ({"min_profit_wei": spec_mod.UINT64_MAX + 1}, ValueError),
        ({"eth_flash_in_wei": True}, TypeError),
        ({"deadline": False}, TypeError),
        ({"shadow_only": False}, ValueError),
        ({"observation_only": False}, ValueError),
        ({"execution_eligible": True}, ValueError),
        ({"release_permitted": True}, ValueError),
        ({"promotion_evaluated": True}, ValueError),
        ({"counts_toward_direct_5bps_gate": True}, ValueError),
    ],
)
def test_packed_intent_rejects_invalid_bounds_and_authority(
    overrides: dict[str, Any], exc_type: type[Exception]
) -> None:
    base: dict[str, Any] = {
        "ekubo_pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
        "curve_pool_address": spec_mod.PINNED_CURVE_POOL_ADDRESS,
        "i_index": 0,
        "j_index": 1,
        "eth_flash_in_wei": 28 * WAD,
        "min_wsteth_out_wei": 22 * WAD,
        "min_reth_out_wei": 23 * WAD,
        "reth_burn_wei": 23 * WAD,
        "coinbase_bribe_wei": 10**16,
        "deadline": 1_800_000_000,
        "min_profit_wei": 10**15,
    }
    base.update(overrides)
    with pytest.raises(exc_type):
        spec_mod.EkuboWstethCurvePackedIntent(**base)


def test_encode_revalidates_bypassed_object_new_intent() -> None:
    raw_obj = object.__new__(spec_mod.EkuboWstethCurvePackedIntent)
    object.__setattr__(raw_obj, "ekubo_pool_config", EKUBO_ETH_WSTETH_POOL_CONFIG)
    object.__setattr__(raw_obj, "curve_pool_address", "0x" + "22" * 20)
    object.__setattr__(raw_obj, "i_index", 0)
    object.__setattr__(raw_obj, "j_index", 1)
    object.__setattr__(raw_obj, "eth_flash_in_wei", 1)
    object.__setattr__(raw_obj, "min_wsteth_out_wei", 1)
    object.__setattr__(raw_obj, "min_reth_out_wei", 1)
    object.__setattr__(raw_obj, "reth_burn_wei", 1)
    object.__setattr__(raw_obj, "coinbase_bribe_wei", 0)
    object.__setattr__(raw_obj, "deadline", 1)
    object.__setattr__(raw_obj, "min_profit_wei", 0)
    object.__setattr__(raw_obj, "shadow_only", True)
    object.__setattr__(raw_obj, "observation_only", True)
    object.__setattr__(raw_obj, "execution_eligible", False)
    object.__setattr__(raw_obj, "release_permitted", False)
    object.__setattr__(raw_obj, "promotion_evaluated", False)
    object.__setattr__(raw_obj, "counts_toward_direct_5bps_gate", False)
    with pytest.raises(ValueError, match="pinned"):
        spec_mod.encode_packed_ekubo_wsteth_curve_calldata(raw_obj)


def test_decode_rejects_truncated_extra_wrong_selector_and_corrupted_slices() -> None:
    valid = bytearray(
        spec_mod.encode_packed_ekubo_wsteth_curve_calldata(
            spec_mod.build_default_sample_packed_intent()
        )
    )
    # Truncated & extra lengths
    with pytest.raises(ValueError, match="exactly 146"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(valid[:-1]))
    with pytest.raises(ValueError, match="exactly 146"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(valid) + b"\x00")
    with pytest.raises(ValueError, match="exactly 146"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(b"")

    # Wrong selector
    bad_sel = bytearray(valid)
    bad_sel[0] ^= 0xFF
    with pytest.raises(ValueError, match="selector"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(bad_sel))

    # Corrupted Curve pool address inside wire
    bad_pool = bytearray(valid)
    bad_pool[40] ^= 0x01
    with pytest.raises(ValueError, match="pinned"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(bad_pool))

    # Corrupted (i, j) indices inside wire
    bad_ij = bytearray(valid)
    bad_ij[56] = 1
    bad_ij[57] = 0
    with pytest.raises(ValueError, match="indices"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(bad_ij))

    # Zeroed eth_flash_in_wei slice inside wire
    zero_flash = bytearray(valid)
    zero_flash[58:74] = b"\x00" * 16
    with pytest.raises(ValueError, match="eth_flash_in_wei"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(zero_flash))

    # Non-zero Ekubo extension byte inside wire
    bad_ext = bytearray(valid)
    bad_ext[4] = 0x01
    with pytest.raises(ValueError, match="extension"):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(bytes(bad_ext))

    # Malformed string / wrong type
    with pytest.raises(ValueError):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata("not-hex")
    with pytest.raises(TypeError):
        spec_mod.decode_packed_ekubo_wsteth_curve_calldata(123)  # type: ignore[arg-type]


def test_eip2028_and_eip7623_calldata_gas_math_exactness() -> None:
    zero_bribe_intent = spec_mod.EkuboWstethCurvePackedIntent(
        eth_flash_in_wei=28 * WAD,
        min_wsteth_out_wei=22 * WAD,
        min_reth_out_wei=23 * WAD,
        reth_burn_wei=23 * WAD,
        coinbase_bribe_wei=0,
        deadline=1_800_000_000,
        min_profit_wei=0,
    )
    max_bribe_intent = spec_mod.EkuboWstethCurvePackedIntent(
        eth_flash_in_wei=28 * WAD,
        min_wsteth_out_wei=22 * WAD,
        min_reth_out_wei=23 * WAD,
        reth_burn_wei=23 * WAD,
        coinbase_bribe_wei=spec_mod.UINT64_MAX,
        deadline=1_800_000_000,
        min_profit_wei=spec_mod.UINT64_MAX,
    )
    enc_lo = spec_mod.encode_packed_ekubo_wsteth_curve_calldata(zero_bribe_intent)
    enc_hi = spec_mod.encode_packed_ekubo_wsteth_curve_calldata(max_bribe_intent)
    m_lo = spec_mod.compute_calldata_gas_metrics(enc_lo)
    m_hi = spec_mod.compute_calldata_gas_metrics(enc_hi)
    _assert_no_floats(m_lo)
    _assert_no_floats(m_hi)

    for raw, metrics in ((enc_lo, m_lo), (enc_hi, m_hi)):
        z = raw.count(0)
        nz = len(raw) - z
        assert metrics["calldata_bytes"] == 146
        assert metrics["calldata_zero_bytes"] == z
        assert metrics["calldata_non_zero_bytes"] == nz
        assert z + nz == 146
        assert metrics["eip2028_calldata_gas"] == 4 * z + 16 * nz
        assert metrics["eip7623_calldata_tokens"] == z + 4 * nz
        assert metrics["eip7623_calldata_floor_gas"] == 10 * (z + 4 * nz)
        assert metrics["eip7623_tx_gas_floor"] == 21_000 + 10 * (z + 4 * nz)
        assert metrics["encoded_calldata_sha256"] == sha256_hex(raw)

    # Replacing 16 zero bytes (bribe + min_profit) with 16 non-zero bytes adds exactly
    # +192 gas under EIP-2028 (16 * 12) and +480 gas under EIP-7623 (16 * 30).
    assert m_hi["calldata_non_zero_bytes"] - m_lo["calldata_non_zero_bytes"] == 16
    assert m_hi["eip2028_calldata_gas"] - m_lo["eip2028_calldata_gas"] == 16 * 12
    assert m_hi["eip7623_calldata_floor_gas"] - m_lo["eip7623_calldata_floor_gas"] == 16 * 30


# ---------------------------------------------------------------------------
# Group 3: Component Bytecode Budget & All 3 Readiness Outcomes (+ 7 Reasons)
# ---------------------------------------------------------------------------


def test_default_bytecode_budget_and_validation() -> None:
    default_budget = spec_mod.CurveAdapterBytecodeBudget()
    assert default_budget.estimated_curve_adapter_bytes == 1_200

    tight_budget = spec_mod.CurveAdapterBytecodeBudget(
        dispatch_and_decode_bytes=180,
        ekubo_first_hop_reuse_bytes=120,
        curve_approve_and_exchange_bytes=320,
        reth_delta_and_burn_reuse_bytes=100,
        profit_guard_and_bribe_reuse_bytes=70,
        revert_error_selectors_bytes=80,
        compiler_optimizer_contingency_bytes=80,
    )
    assert tight_budget.estimated_curve_adapter_bytes == 950

    with pytest.raises(ValueError, match="exceeds maximum budget"):
        spec_mod.CurveAdapterBytecodeBudget(compiler_optimizer_contingency_bytes=191)
    with pytest.raises(ValueError, match="must be >= 1"):
        spec_mod.CurveAdapterBytecodeBudget(dispatch_and_decode_bytes=0)
    with pytest.raises(TypeError):
        spec_mod.CurveAdapterBytecodeBudget(dispatch_and_decode_bytes=True)  # type: ignore[arg-type]


def test_readiness_ready_for_isolated_anvil_prototype(
    baseline_ready_report: dict[str, Any],
) -> None:
    _assert_no_floats(baseline_ready_report)
    assert baseline_ready_report["schema"] == "oasis.reth-curve-adapter-eip170-audit.v1"
    assert baseline_ready_report["contract_modified"] is False
    assert baseline_ready_report["rpc_requests_used"] == 0
    assert baseline_ready_report["rpc_cost_usd_micros"] == 0
    budget = baseline_ready_report["eip170_bytecode_budget"]
    assert budget["estimated_curve_adapter_bytes"] == 1_200
    assert budget["projected_runtime_bytes"] == 23_347
    assert budget["projected_remaining_margin_bytes"] == 1_229
    assert budget["safe_margin_floor_bytes"] == 1_024
    assert budget["margin_surplus_over_floor_bytes"] == 205
    assert budget["fits_within_eip170_safely"] is True

    rd = baseline_ready_report["readiness_decision"]
    assert rd["contract_prototype_readiness"] == "ready_for_isolated_anvil_prototype"
    assert rd["readiness_reason"] == spec_mod.REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS
    assert rd["fits_within_eip170_safely"] is True
    assert rd["monitor_meets_sample_floor"] is True
    assert rd["monitor_recommends_monolithic_curve_only"] is True
    assert rd["monitor_recommends_companion_tx3"] is False


def test_readiness_defer_when_eip170_margin_breached_even_with_monolithic_monitor() -> None:
    # 22,400 + 1,200 = 23,600 -> remaining 976 < 1,024 floor -> defer!
    bloated_artifact = _make_synthetic_artifact(runtime_size=22_400, creation_size=23_500)
    monitor = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        )
    )
    report = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        bloated_artifact, monitor_report=monitor
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(report) is True
    assert report["eip170_bytecode_budget"]["projected_remaining_margin_bytes"] == 976
    assert report["eip170_bytecode_budget"]["fits_within_eip170_safely"] is False
    assert report["readiness_decision"]["contract_prototype_readiness"] == (
        "defer_to_companion_tx3_design"
    )
    assert report["readiness_decision"]["readiness_reason"] == (
        spec_mod.REASON_DEFER_EIP170_MARGIN_BREACHED
    )

    # Also defers without monitor when EIP-170 floor is breached.
    report_no_mon = spec_mod.build_reth_curve_adapter_eip170_audit_report(bloated_artifact)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(report_no_mon) is True
    assert report_no_mon["readiness_decision"]["contract_prototype_readiness"] == (
        "defer_to_companion_tx3_design"
    )


def test_readiness_defer_when_monitor_recommends_companion_tx3() -> None:
    artifact = _make_synthetic_artifact()
    monitor = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
            eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        ),
        hit_tick_caps=(True, True, False),
    )
    assert (
        monitor["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    report = spec_mod.build_reth_curve_adapter_eip170_audit_report(artifact, monitor_report=monitor)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(report) is True
    assert report["eip170_bytecode_budget"]["fits_within_eip170_safely"] is True
    assert report["readiness_decision"]["contract_prototype_readiness"] == (
        "defer_to_companion_tx3_design"
    )
    assert report["readiness_decision"]["readiness_reason"] == (
        spec_mod.REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3
    )


def test_readiness_hold_when_monitor_absent_or_insufficient_or_incumbent() -> None:
    artifact = _make_synthetic_artifact()

    # 1. Monitor absent
    r_absent = spec_mod.build_reth_curve_adapter_eip170_audit_report(artifact)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(r_absent) is True
    assert r_absent["monitor_gate"]["monitor_provided"] is False
    assert r_absent["readiness_decision"]["contract_prototype_readiness"] == (
        "hold_pending_multiblock_evidence"
    )
    assert r_absent["readiness_decision"]["readiness_reason"] == spec_mod.REASON_HOLD_MONITOR_ABSENT

    # 2. Monitor recommends insufficient_samples_continue_shadow (2 blocks < default 3)
    mon_insuff = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        )
    )
    assert (
        mon_insuff["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW
    )
    r_insuff = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        artifact, monitor_report=mon_insuff
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(r_insuff) is True
    assert r_insuff["readiness_decision"]["contract_prototype_readiness"] == (
        "hold_pending_multiblock_evidence"
    )
    assert r_insuff["readiness_decision"]["readiness_reason"] == (
        spec_mod.REASON_HOLD_MONITOR_INSUFFICIENT_SAMPLES
    )

    # 3. Monitor recommends hold_dual_deep_2tx_incumbent (3 blocks all keep incumbent)
    mon_keep = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
            eval_mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
            eval_mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
        )
    )
    assert (
        mon_keep["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_HOLD_DUAL_DEEP_2TX_INCUMBENT
    )
    r_keep = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        artifact, monitor_report=mon_keep
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(r_keep) is True
    assert r_keep["readiness_decision"]["contract_prototype_readiness"] == (
        "hold_pending_multiblock_evidence"
    )
    assert r_keep["readiness_decision"]["readiness_reason"] == (
        spec_mod.REASON_HOLD_MONITOR_KEEP_INCUMBENT
    )

    # 4. Monitor recommends prioritize_monolithic_curve_only_first with custom min_samples=2
    #    so same_block_sample_count == 2 (< 3 hard floor in audit!).
    mon_low_sb = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        ),
        min_samples_for_recommendation=2,
    )
    assert (
        mon_low_sb["rolling_architecture_decision"]["rolling_architecture_recommendation"]
        == mon_mod.REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    )
    r_low_sb = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        artifact, monitor_report=mon_low_sb
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(r_low_sb) is True
    assert r_low_sb["readiness_decision"]["contract_prototype_readiness"] == (
        "hold_pending_multiblock_evidence"
    )
    assert r_low_sb["readiness_decision"]["readiness_reason"] == (
        spec_mod.REASON_HOLD_MONITOR_SAME_BLOCK_SAMPLES_BELOW_FLOOR
    )


def test_build_rejects_tampered_monitor_report() -> None:
    artifact = _make_synthetic_artifact()
    monitor = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        )
    )
    tampered = copy.deepcopy(monitor)
    tampered["window_summary"]["same_block_sample_count"] = 99
    with pytest.raises(ValueError, match="verify_reth_tri_deep_fluid_monitor_report"):
        spec_mod.build_reth_curve_adapter_eip170_audit_report(artifact, monitor_report=tampered)


# ---------------------------------------------------------------------------
# Group 4: Fail-Closed Verifier Tamper Matrix (35+ distinct tamper cases)
# ---------------------------------------------------------------------------


def _mutate_and_reseal(report: dict[str, Any], mutator: Any) -> dict[str, Any]:
    doc = copy.deepcopy(report)
    mutator(doc)
    return spec_mod.seal_reth_curve_adapter_eip170_audit_report(doc)


def test_verifier_rejects_non_mapping_and_float_injection(
    baseline_ready_report: dict[str, Any],
) -> None:
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report("not-a-dict") is False
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(None) is False
    with_float = copy.deepcopy(baseline_ready_report)
    with_float["eip170_bytecode_budget"]["safe_margin_floor_bytes"] = 1024.0
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(with_float) is False
    with pytest.raises(ValueError, match="floats"):
        spec_mod.seal_reth_curve_adapter_eip170_audit_report(with_float)


def test_verifier_rejects_unresealed_sha_drift(baseline_ready_report: dict[str, Any]) -> None:
    doc = copy.deepcopy(baseline_ready_report)
    doc["report_sha256"] = "0" * 64
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(doc) is False


@pytest.mark.parametrize(
    ("label", "mutator"),
    [
        ("extra_top_key", lambda d: d.__setitem__("extra", 1)),
        ("missing_top_key", lambda d: d.pop("safety_invariants")),
        ("wrong_schema", lambda d: d.__setitem__("schema", "oasis.wrong.v1")),
        ("wrong_disclaimer", lambda d: d.__setitem__("disclaimer", "altered")),
        ("contract_modified_true", lambda d: d.__setitem__("contract_modified", True)),
        ("rpc_requests_nonzero", lambda d: d.__setitem__("rpc_requests_used", 1)),
        ("rpc_cost_nonzero", lambda d: d.__setitem__("rpc_cost_usd_micros", 1)),
        ("shadow_only_false", lambda d: d.__setitem__("shadow_only", False)),
        ("observation_only_false", lambda d: d.__setitem__("observation_only", False)),
        ("execution_eligible_true", lambda d: d.__setitem__("execution_eligible", True)),
        ("release_permitted_true", lambda d: d.__setitem__("release_permitted", True)),
        ("promotion_evaluated_true", lambda d: d.__setitem__("promotion_evaluated", True)),
        ("direct_gate_true", lambda d: d.__setitem__("counts_toward_direct_5bps_gate", True)),
        (
            "nested_readiness_contract_modified",
            lambda d: d["readiness_decision"].__setitem__("contract_modified", True),
        ),
        (
            "bm_margin_drift",
            lambda d: d["bytecode_measurement"].__setitem__("remaining_eip170_margin_bytes", 2_430),
        ),
        (
            "bm_limit_tamper",
            lambda d: d["bytecode_measurement"].__setitem__("eip170_limit_bytes", 25_000),
        ),
        (
            "bm_within_eip170_lie",
            lambda d: d["bytecode_measurement"].__setitem__("within_eip170_limit", False),
        ),
        (
            "bm_within_eip3860_lie",
            lambda d: d["bytecode_measurement"].__setitem__("within_eip3860_limit", False),
        ),
        (
            "bm_bad_keccak",
            lambda d: d["bytecode_measurement"].__setitem__(
                "runtime_bytecode_keccak256", "not-a-hash"
            ),
        ),
        (
            "codec_wrong_selector",
            lambda d: d["packed_calldata_codec"].__setitem__("selector_hex", "0xdeadbeef"),
        ),
        (
            "codec_wrong_curve_pool",
            lambda d: d["packed_calldata_codec"].__setitem__(
                "pinned_curve_pool_address", "0x" + "11" * 20
            ),
        ),
        (
            "codec_wrong_i_index",
            lambda d: d["packed_calldata_codec"].__setitem__("pinned_i_index", 1),
        ),
        (
            "codec_layout_tamper",
            lambda d: d["packed_calldata_codec"]["field_layout"][0].__setitem__("size_bytes", 8),
        ),
        (
            "sample_hex_tamper",
            lambda d: d["packed_calldata_codec"]["sample_vector"].__setitem__(
                "encoded_calldata_hex",
                "0x" + "ff" * 146,
            ),
        ),
        (
            "sample_eip2028_drift",
            lambda d: d["packed_calldata_codec"]["sample_vector"].__setitem__(
                "eip2028_calldata_gas", 999
            ),
        ),
        (
            "sample_eip7623_floor_drift",
            lambda d: d["packed_calldata_codec"]["sample_vector"].__setitem__(
                "eip7623_calldata_floor_gas", 999
            ),
        ),
        (
            "sample_eip7623_tx_floor_drift",
            lambda d: d["packed_calldata_codec"]["sample_vector"].__setitem__(
                "eip7623_tx_gas_floor", 21_000
            ),
        ),
        (
            "sample_zero_bytes_drift",
            lambda d: d["packed_calldata_codec"]["sample_vector"].__setitem__(
                "calldata_zero_bytes", 0
            ),
        ),
        (
            "budget_component_sum_mismatch",
            lambda d: d["eip170_bytecode_budget"].__setitem__("dispatch_and_decode_bytes", 221),
        ),
        (
            "budget_over_1200_cap",
            lambda d: (
                d["eip170_bytecode_budget"].__setitem__("dispatch_and_decode_bytes", 221),
                d["eip170_bytecode_budget"].__setitem__("estimated_curve_adapter_bytes", 1_201),
                d["eip170_bytecode_budget"].__setitem__("projected_runtime_bytes", 23_348),
                d["eip170_bytecode_budget"].__setitem__("projected_remaining_margin_bytes", 1_228),
                d["eip170_bytecode_budget"].__setitem__("margin_surplus_over_floor_bytes", 204),
                d["eip170_bytecode_budget"].__setitem__("projected_creation_bytes", 24_181),
                d["eip170_bytecode_budget"].__setitem__(
                    "projected_remaining_eip3860_margin_bytes", 49_152 - 24_181
                ),
            ),
        ),
        (
            "budget_fits_lie",
            lambda d: d["eip170_bytecode_budget"].__setitem__("fits_within_eip170_safely", False),
        ),
        (
            "monitor_unverified_claim",
            lambda d: d["monitor_gate"].__setitem__("monitor_verified", False),
        ),
        (
            "readiness_verdict_lie",
            lambda d: d["readiness_decision"].__setitem__(
                "contract_prototype_readiness", "defer_to_companion_tx3_design"
            ),
        ),
        (
            "readiness_reason_lie",
            lambda d: d["readiness_decision"].__setitem__(
                "readiness_reason", spec_mod.REASON_HOLD_MONITOR_ABSENT
            ),
        ),
        (
            "provenance_binding_drift",
            lambda d: d["provenance"].__setitem__("audit_binding_sha256", "a" * 64),
        ),
        (
            "provenance_monitor_sha_mismatch",
            lambda d: d["provenance"].__setitem__("monitor_report_sha256", "b" * 64),
        ),
    ],
)
def test_verifier_tamper_matrix_resealed(
    baseline_ready_report: dict[str, Any],
    label: str,
    mutator: Any,
) -> None:
    tampered = _mutate_and_reseal(baseline_ready_report, mutator)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(tampered) is False, label


@pytest.mark.parametrize("inv_key", sorted(spec_mod._SAFETY_INVARIANTS_KEYS))
def test_verifier_rejects_every_flipped_safety_invariant(
    baseline_ready_report: dict[str, Any],
    inv_key: str,
) -> None:
    tampered = _mutate_and_reseal(
        baseline_ready_report,
        lambda d: d["safety_invariants"].__setitem__(inv_key, False),
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(tampered) is False


# ---------------------------------------------------------------------------
# Group 5: Zero-Float Markdown Renderer & CLI E2E + Symlink/Overwrite Refusals
# ---------------------------------------------------------------------------


def test_markdown_renderer_with_and_without_monitor_and_rejects_unverified(
    baseline_ready_report: dict[str, Any],
) -> None:
    md_ready = spec_mod.render_reth_curve_adapter_eip170_audit_markdown(baseline_ready_report)
    assert "ready_for_isolated_anvil_prototype" in md_ready
    assert "0xbb890557" in md_ready
    assert "0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193" in md_ready
    assert "22,147 B" in md_ready
    assert "1,229 B" in md_ready
    assert "zero_unrestricted_approvals" in md_ready
    assert "exact_allowance_reset_required" in md_ready

    no_mon_report = spec_mod.build_reth_curve_adapter_eip170_audit_report(
        _make_synthetic_artifact()
    )
    md_hold = spec_mod.render_reth_curve_adapter_eip170_audit_markdown(no_mon_report)
    assert "hold_pending_multiblock_evidence" in md_hold
    assert "monitor_provided=False" in md_hold

    tampered = copy.deepcopy(baseline_ready_report)
    tampered["contract_modified"] = True
    with pytest.raises(ValueError, match="unverified"):
        spec_mod.render_reth_curve_adapter_eip170_audit_markdown(tampered)


def test_cli_e2e_ready_with_monitor_and_hold_without_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    art_path = tmp_path / "OasisAtomicRethBurnExecutor.json"
    art_path.write_bytes(canonical_json(_make_synthetic_artifact()))

    mon_path = tmp_path / "wave65_monitor.json"
    mon_doc = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        )
    )
    mon_path.write_bytes(canonical_json(mon_doc))

    out_json = tmp_path / "out_ready.json"
    out_md = tmp_path / "out_ready.md"
    rc = audit_cli.main(
        [
            "--artifact-json",
            str(art_path),
            "--monitor-json",
            str(mon_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_summary = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_summary, dict)
    _assert_no_floats(stdout_summary)
    assert stdout_summary["contract_modified"] is False
    assert stdout_summary["rpc_requests_used"] == 0
    assert stdout_summary["rpc_cost_usd_micros"] == 0
    assert stdout_summary["contract_prototype_readiness"] == "ready_for_isolated_anvil_prototype"
    assert stdout_summary["packed_calldata_bytes"] == 146

    saved = strict_json_loads(out_json.read_bytes())
    assert isinstance(saved, dict)
    _assert_no_floats(saved)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(saved) is True
    assert saved["provenance"]["artifact_file_sha256"] == sha256_hex(art_path.read_bytes())
    assert saved["provenance"]["monitor_file_sha256"] == sha256_hex(mon_path.read_bytes())
    assert "ready_for_isolated_anvil_prototype" in out_md.read_text(encoding="utf-8")

    # Second run without monitor -> hold_pending_multiblock_evidence
    out_hold_json = tmp_path / "out_hold.json"
    rc_hold = audit_cli.main(
        [
            "--artifact-json",
            str(art_path),
            "--output-json",
            str(out_hold_json),
        ]
    )
    assert rc_hold == 0
    hold_doc = strict_json_loads(out_hold_json.read_bytes())
    assert isinstance(hold_doc, dict)
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(hold_doc) is True
    assert hold_doc["readiness_decision"]["contract_prototype_readiness"] == (
        "hold_pending_multiblock_evidence"
    )


def test_cli_refuses_tampered_monitor_overwrite_symlinks_and_aliasing(tmp_path: Path) -> None:
    art_path = tmp_path / "artifact.json"
    art_path.write_bytes(canonical_json(_make_synthetic_artifact()))

    # 1. Tampered monitor JSON -> exit 2, no output written
    bad_mon = _make_verified_monitor_report(
        verdicts=(eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,)
    )
    bad_mon["window_summary"]["same_block_sample_count"] = 5
    bad_mon_path = tmp_path / "bad_monitor.json"
    bad_mon_path.write_bytes(canonical_json(bad_mon))
    out_bad = tmp_path / "should_not_exist.json"
    assert (
        audit_cli.main(
            [
                "--artifact-json",
                str(art_path),
                "--monitor-json",
                str(bad_mon_path),
                "--output-json",
                str(out_bad),
            ]
        )
        == 2
    )
    assert not out_bad.exists()

    # 2. Existing --output-json overwrite refusal
    existing = tmp_path / "existing.json"
    existing.write_text("sentinel", encoding="utf-8")
    assert audit_cli.main(["--artifact-json", str(art_path), "--output-json", str(existing)]) == 2
    assert existing.read_text(encoding="utf-8") == "sentinel"

    # 3. Symlink --output-json refusal
    symlink_out = tmp_path / "sym_out.json"
    symlink_out.symlink_to(tmp_path / "dangling_target.json")
    assert (
        audit_cli.main(["--artifact-json", str(art_path), "--output-json", str(symlink_out)]) == 2
    )

    # 4. Symlink ancestor directory refusal
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    assert (
        audit_cli.main(
            ["--artifact-json", str(art_path), "--output-json", str(sym_dir / "out.json")]
        )
        == 2
    )

    # 5. Symlink --artifact-json refusal
    sym_art = tmp_path / "sym_art.json"
    sym_art.symlink_to(art_path)
    assert (
        audit_cli.main(
            ["--artifact-json", str(sym_art), "--output-json", str(tmp_path / "no1.json")]
        )
        == 2
    )

    # 6. Aliased --output-json == --output-md refusal
    alias_path = tmp_path / "alias.json"
    assert (
        audit_cli.main(
            [
                "--artifact-json",
                str(art_path),
                "--output-json",
                str(alias_path),
                "--output-md",
                str(alias_path),
            ]
        )
        == 2
    )
    assert not alias_path.exists()

    # 7. Float-bearing JSON artifact refusal
    float_art = tmp_path / "float_art.json"
    float_art.write_text(
        json.dumps(
            {
                "bytecode": {"object": "0x60"},
                "deployedBytecode": {"object": "0x60"},
                "float_val": 1.5,
            }
        ),
        encoding="utf-8",
    )
    assert (
        audit_cli.main(
            ["--artifact-json", str(float_art), "--output-json", str(tmp_path / "no2.json")]
        )
        == 2
    )


def test_cli_e2e_defer_companion_monitor_and_eip170_floor_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    art_path = tmp_path / "artifact.json"
    art_path.write_bytes(canonical_json(_make_synthetic_artifact()))

    comp_mon = _make_verified_monitor_report(
        verdicts=(
            eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
            eval_mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
            eval_mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        ),
        hit_tick_caps=(True, True, False),
    )
    comp_mon_path = tmp_path / "comp_monitor.json"
    comp_mon_path.write_bytes(canonical_json(comp_mon))

    out_comp = tmp_path / "out_comp.json"
    rc1 = audit_cli.main(
        [
            "--artifact-json",
            str(art_path),
            "--monitor-json",
            str(comp_mon_path),
            "--output-json",
            str(out_comp),
        ]
    )
    assert rc1 == 0
    s1 = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(s1, dict)
    assert s1["contract_prototype_readiness"] == "defer_to_companion_tx3_design"
    assert s1["readiness_reason"] == spec_mod.REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3

    # Raise --safe-margin-floor-bytes above 1,229 B -> defers even with custom tighter budget?
    # With default 1,200 B adapter -> remaining 1,229 B < 1,500 B floor -> defer.
    out_floor = tmp_path / "out_floor.json"
    rc2 = audit_cli.main(
        [
            "--artifact-json",
            str(art_path),
            "--safe-margin-floor-bytes",
            "1500",
            "--output-json",
            str(out_floor),
        ]
    )
    assert rc2 == 0
    s2 = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(s2, dict)
    assert s2["fits_within_eip170_safely"] is False
    assert s2["contract_prototype_readiness"] == "defer_to_companion_tx3_design"
    assert s2["readiness_reason"] == spec_mod.REASON_DEFER_EIP170_MARGIN_BREACHED


def test_verifier_rejects_monitor_absent_inconsistencies() -> None:
    base = spec_mod.build_reth_curve_adapter_eip170_audit_report(_make_synthetic_artifact())
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(base) is True

    t1 = _mutate_and_reseal(base, lambda d: d["monitor_gate"].__setitem__("monitor_verified", True))
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(t1) is False

    t2 = _mutate_and_reseal(
        base, lambda d: d["monitor_gate"].__setitem__("monitor_report_sha256", "a" * 64)
    )
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(t2) is False

    t3 = _mutate_and_reseal(base, lambda d: d["provenance"].__setitem__("monitor_attached", True))
    assert spec_mod.verify_reth_curve_adapter_eip170_audit_report(t3) is False


# ---------------------------------------------------------------------------
# Group 6: AST Code-Standard & Safety Hygiene Gates
# ---------------------------------------------------------------------------


def test_ast_zero_future_imports_across_all_three_new_files() -> None:
    targets = (
        REPO_ROOT.joinpath("src", "oasis_agent", "fastpath", "reth_curve_adapter_spec.py"),
        REPO_ROOT.joinpath("scripts", "audit_reth_curve_adapter_eip170.py"),
        REPO_ROOT.joinpath("tests", "unit", "test_reth_curve_adapter_eip170.py"),
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"


def test_ast_zero_floats_zero_asserts_zero_truediv_in_src_and_scripts() -> None:
    targets = (
        REPO_ROOT.joinpath("src", "oasis_agent", "fastpath", "reth_curve_adapter_spec.py"),
        REPO_ROOT.joinpath("scripts", "audit_reth_curve_adapter_eip170.py"),
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert found in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), f"true division '/' found in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal in {path}:{node.lineno}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                raise AssertionError(f"float() call in {path}:{node.lineno}")
            if isinstance(node, ast.FunctionDef) and node.name != "_contains_float":
                for child in ast.walk(node):
                    if isinstance(child, ast.Name) and child.id == "float":
                        raise AssertionError(
                            f"float referenced outside _contains_float in {path}:{child.lineno}"
                        )


def test_ast_zero_network_signing_subprocess_or_scripts_in_src() -> None:
    src_path = REPO_ROOT.joinpath("src", "oasis_agent", "fastpath", "reth_curve_adapter_spec.py")
    cli_path = REPO_ROOT.joinpath("scripts", "audit_reth_curve_adapter_eip170.py")

    src_tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    for node in ast.walk(src_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("scripts"), f"src imports scripts in {src_path}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("scripts"), f"src imports scripts in {src_path}"

    banned_modules = {"eth_account", "dotenv", "web3", "httpx", "urllib", "requests", "subprocess"}
    for path in (src_path, cli_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned_modules, (
                    f"banned module {node.module} imported in {path}"
                )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_modules, (
                        f"banned module {alias.name} imported in {path}"
                    )
