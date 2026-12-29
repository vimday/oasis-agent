"""Differential 0-wei + exact ``model_sha256`` parity, fail-closed, and release-latency tests
for the compiled Rust checked-integer ``opportunity_lifecycle`` kernel
(``oasis_calibrate_opportunity_lifecycle_json`` /
``FastpathBridge.calibrate_opportunity_lifecycle``).
"""

import copy
import ctypes
import json
import statistics
import time
from collections.abc import Mapping
from typing import Any

import pydantic_core
import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_opportunity_lifecycle_result,
    _decode_opportunity_lifecycle_result_fast,
    _pack_opportunity_lifecycle_compact_wire,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.opportunity_lifecycle import (
    LIFECYCLE_MODEL_SCHEMA,
    LifecycleRouteFamily,
    PoolBlockObservation,
    apply_lifecycle_to_candidate,
    calibrate_pool_lifecycle,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_DIRECT_EKUBO_GAS,
    RethBurnRouteCandidate,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._calibrate_opportunity_lifecycle_fn is None:
        pytest.skip("liboasis_core is missing oasis_calibrate_opportunity_lifecycle_json export")
    return instance


def _assert_no_floats(obj: object, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked at {path}: {obj!r}")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, float):
                raise AssertionError(f"float key leaked at {path}: {k!r}")
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, list | tuple):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


def _assert_locked_flags(record: Mapping[str, Any]) -> None:
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False
    assert record["counts_toward_direct_5bps_gate"] is False


def _call_raw_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._calibrate_opportunity_lifecycle_fn
    assert raw_fn is not None
    ptr = raw_fn(raw_bytes)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    decoded = pydantic_core.from_json(out_bytes, allow_inf_nan=False, cache_strings="all")
    assert isinstance(decoded, dict)
    _assert_no_floats(decoded)
    return decoded


def _make_series(
    *,
    pool_id: str,
    venue: str,
    route_family: LifecycleRouteFamily,
    net_pattern: list[int],
    price_change_flags: list[bool],
    start_block: int = 1_000,
    liquidity_base: int = 50_000_000_000_000_000_000_000,
    burn_every: int = 0,
) -> list[PoolBlockObservation]:
    assert len(price_change_flags) == len(net_pattern) - 1
    price = 1_000_000_000_000_000_000
    rows: list[PoolBlockObservation] = []
    for idx, net in enumerate(net_pattern):
        if idx > 0 and price_change_flags[idx - 1]:
            price += 1_000_000_000_000_000
        rows.append(
            PoolBlockObservation(
                block_number=start_block + idx,
                pool_id=pool_id,
                venue=venue,
                route_family=route_family,
                price_wad=price,
                liquidity=liquidity_base + (idx % 3) * 1_000,
                gross_spread_wei=net + 100,
                net_before_bribe_wei=net,
                observed_at_ms=1_798_500_000_000 + (start_block + idx) * 12_000,
                burn_observed=(burn_every > 0 and idx % burn_every == 0),
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 1. Multi-Pool Gap Non-Interpolation & Direct Raw C-ABI Seal Parity
# ---------------------------------------------------------------------------


def test_multipool_gaps_scrambled_order_and_raw_c_abi_seal_parity(
    bridge: FastpathBridge,
) -> None:
    """Prove zero gap interpolation, exact medians/p95, exact Fractions, and bit-for-bit SHA-256."""
    pool_gap = "0x" + "aa" * 32
    pool_sparse = "0x" + "bb" * 32
    obs_py = [
        # Pool 1: scrambled two islands [100, 101, 102] and [110, 111, 112] with mixed-case pool_id
        PoolBlockObservation(
            block_number=112,
            pool_id=pool_gap.upper().replace("0X", "0x"),
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_000_000_000_000_000_000,
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=-10,
            observed_at_ms=1_798_500_112_000,
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=110,
            pool_id=pool_gap,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_000_000_000_000_000_000,
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=100,
            observed_at_ms=1_798_500_110_000,
            burn_observed=True,
        ),
        PoolBlockObservation(
            block_number=111,
            pool_id=pool_gap.upper().replace("0X", "0x"),
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_020_000_000_000_000_000,
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=50,
            observed_at_ms=1_798_500_111_000,
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=101,
            pool_id=pool_gap,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_000_000_000_000_000_000,
            liquidity=1_000,
            gross_spread_wei=200,
            net_before_bribe_wei=200,
            observed_at_ms=1_798_500_101_000,
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=100,
            pool_id=pool_gap,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_000_000_000_000_000_000,
            liquidity=1_000,
            gross_spread_wei=100,
            net_before_bribe_wei=100,
            observed_at_ms=1_798_500_100_000,
            burn_observed=True,
        ),
        PoolBlockObservation(
            block_number=102,
            pool_id=pool_gap,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_050_000_000_000_000_000,
            liquidity=1_500,
            gross_spread_wei=-50,
            net_before_bribe_wei=-100,
            observed_at_ms=1_798_500_102_000,
            burn_observed=False,
        ),
        # Pool 2: single missing block gap [200, 202] -> 0 contiguous pairs, 1 exact lag-2 pair
        PoolBlockObservation(
            block_number=200,
            pool_id=pool_sparse,
            venue="sparse_pool",
            route_family="other",
            price_wad=10**18,
            liquidity=500,
            gross_spread_wei=100,
            net_before_bribe_wei=80,
            observed_at_ms=None,
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=202,
            pool_id=pool_sparse,
            venue="sparse_pool",
            route_family="other",
            price_wad=10**18,
            liquidity=500,
            gross_spread_wei=100,
            net_before_bribe_wei=40,
            observed_at_ms=None,
            burn_observed=False,
        ),
    ]

    # Deliberately mix uppercase pool_id in dict payload to test Rust normalization parity.
    obs_dicts = [o.to_dict() for o in obs_py]
    obs_dicts[0]["pool_id"] = pool_gap.upper().replace("0X", "0x")
    req: dict[str, Any] = {
        "observations": obs_dicts,
        "lags": [1, 2, 3, 5],
        "min_samples": 10,
    }

    py_model = calibrate_pool_lifecycle(obs_py, lags=(1, 2, 3, 5), min_samples=10).to_dict()
    rust_model = bridge.calibrate_opportunity_lifecycle(req)

    _assert_no_floats(rust_model)
    _assert_locked_flags(rust_model)
    assert rust_model["schema"] == LIFECYCLE_MODEL_SCHEMA
    assert rust_model == py_model
    assert rust_model["model_sha256"] == py_model["model_sha256"]
    assert verify_lifecycle_model_seal(rust_model) is True

    # Direct raw C-ABI call (standard dict JSON) also passes verify_lifecycle_model_seal!
    raw_resp = _call_raw_c_abi(bridge, pydantic_core.to_json(req))
    assert raw_resp["ok"] is True
    assert raw_resp["result"] == py_model
    assert verify_lifecycle_model_seal(raw_resp["result"]) is True

    # Verify gap non-interpolation invariants explicitly.
    p_gap = rust_model["pools"][pool_gap]
    assert p_gap["block_gaps_count"] == 1
    assert p_gap["contiguous_step_pairs"] == 4
    assert p_gap["price_change_count"] == 3
    assert p_gap["price_change_rate_bps"] == 7_500
    assert p_gap["price_change_rate_exact"] == {"numerator": 3, "denominator": 4}
    assert p_gap["liquidity_change_count"] == 1
    assert p_gap["liquidity_change_rate_bps"] == 2_500
    assert p_gap["median_abs_price_delta_bps"] == 100
    assert p_gap["p95_abs_price_delta_bps"] == 500
    assert p_gap["lag_metrics"]["3"]["total_lag_pairs"] == 0
    assert p_gap["lag_metrics"]["5"]["total_lag_pairs"] == 0

    p_sparse = rust_model["pools"][pool_sparse]
    assert p_sparse["contiguous_step_pairs"] == 0
    assert p_sparse["price_change_rate_bps"] is None
    assert p_sparse["median_abs_price_delta_bps"] is None
    assert p_sparse["lag_metrics"]["1"]["total_lag_pairs"] == 0
    assert p_sparse["lag_metrics"]["2"]["total_lag_pairs"] == 1
    assert p_sparse["lag_metrics"]["2"]["median_residual_net_retention_bps"] == 5_000


# ---------------------------------------------------------------------------
# 2. All 4 Scheduling Tiers, All 7 Reasons, Exact Threshold Boundaries & Lags
# ---------------------------------------------------------------------------


def test_all_four_scheduling_tiers_all_seven_reasons_and_special_lags_parity(
    bridge: FastpathBridge,
) -> None:
    """Bit-for-bit parity across all 4 tiers, all 7 reasons, omitted lag-1, and multi-digit lags."""
    low_surv_pat = [
        100,
        100,
        100,
        100,
        100,
        100,
        -10,
        100,
        -10,
        100,
        -10,
        100,
        -10,
        100,
        -10,
    ]
    mod_surv_pat = [100, 100, 100, 100, 100, 100, 100, 100, -10, 100, -10, 100, -10]
    mod_surv_flags = [True] + [False] * (len(mod_surv_pat) - 2)

    all_obs: list[PoolBlockObservation] = []
    # 1. insufficient_evidence
    all_obs.extend(
        _make_series(
            pool_id="0x" + "01" * 32,
            venue="pool_insuff",
            route_family="direct_single",
            net_pattern=[100] * 10,
            price_change_flags=[False] * 9,
        )
    )
    # 2. fast_only (low_lag1_net_survival)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "02" * 32,
            venue="pool_fast_low_surv",
            route_family="wsteth_two_hop",
            net_pattern=low_surv_pat,
            price_change_flags=[False] * (len(low_surv_pat) - 1),
            burn_every=3,
        )
    )
    # 3. fast_only (high_price_churn at exact 5000 bps boundary)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "03" * 32,
            venue="pool_fast_high_churn",
            route_family="direct_split",
            net_pattern=[100] * 11,
            price_change_flags=[True, False] * 5,
        )
    )
    # 4. fast_only (low_lag1_net_survival_and_high_price_churn)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "04" * 32,
            venue="pool_fast_both",
            route_family="other",
            net_pattern=low_surv_pat,
            price_change_flags=[True] * (len(low_surv_pat) - 1),
        )
    )
    # 5. bounded_combo (moderate_lag1_net_survival)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "05" * 32,
            venue="pool_bounded_mod_surv",
            route_family="direct_single",
            net_pattern=mod_surv_pat,
            price_change_flags=mod_surv_flags,
        )
    )
    # 6. bounded_combo (high_lag1_net_survival_with_moderate_price_churn)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "06" * 32,
            venue="pool_bounded_mod_churn",
            route_family="wsteth_two_hop",
            net_pattern=[100] * 11,
            price_change_flags=[True] * 3 + [False] * 7,
        )
    )
    # 7. deep_combo (high_lag1_net_survival_and_low_price_churn)
    all_obs.extend(
        _make_series(
            pool_id="0x" + "07" * 32,
            venue="pool_deep_combo",
            route_family="direct_single",
            net_pattern=[100] * 11,
            price_change_flags=[True, True] + [False] * 8,
            burn_every=5,
        )
    )

    obs_dicts = [o.to_dict() for o in all_obs]
    # Test standard lags, omitted lag-1, and multi-digit lags (lexicographic "10" < "2" in seal!).
    for lags in ([1, 2, 3, 5], [2, 5], [1, 2, 10]):
        py_model = calibrate_pool_lifecycle(all_obs, lags=lags, min_samples=10).to_dict()
        rust_model = bridge.calibrate_opportunity_lifecycle(
            {"observations": obs_dicts, "lags": lags, "min_samples": 10}
        )
        assert rust_model == py_model
        assert verify_lifecycle_model_seal(rust_model) is True
        assert rust_model["tier_counts"] == {
            "fast_only": 3,
            "bounded_combo": 2,
            "deep_combo": 1,
            "insufficient_evidence": 1,
        }

    # Verify downstream apply_lifecycle_to_candidate matches identically using rust_model dict!
    rust_std = bridge.calibrate_opportunity_lifecycle(
        {"observations": obs_dicts, "lags": [1, 2], "min_samples": 10}
    )
    py_std = calibrate_pool_lifecycle(all_obs, lags=(1, 2), min_samples=10)
    cand = RethBurnRouteCandidate(
        route_id="direct_single:ekubo",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=10**17,
        eth_in_wei=115_000_000_000_000_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    for tag in ("01", "02", "05", "07"):
        pid = "0x" + tag * 32
        py_adapted = apply_lifecycle_to_candidate(cand, py_std.pools[pid], 1)
        rust_adapted = apply_lifecycle_to_candidate(cand, rust_std["pools"][pid], 1)
        assert rust_adapted == py_adapted


# ---------------------------------------------------------------------------
# 3. Wide >u128 Wei Spreads, Clamped Retention, Mixed Key Shapes & P95 Edges
# ---------------------------------------------------------------------------


def test_wide_gt_u128_wei_spreads_clamped_retention_and_mixed_shapes_parity(
    bridge: FastpathBridge,
) -> None:
    """Verify exact U256/SignedU512 parity for >u128 values, retention clamping, and mixed keys."""
    pool_whale = "0x" + "fe" * 32
    base_wide = (1 << 130) + 123_456_789_012_345_678_901
    # 22 blocks so price deltas hit exact n=20 and n=21 p95 nearest-rank boundaries.
    wide_obs: list[PoolBlockObservation] = []
    price = 10**40
    for idx in range(22):
        # Mix positive, zero, negative, huge growth (>100% -> clamped 10_000), and partial decay.
        mod = idx % 5
        if mod == 0:
            gross = base_wide
            net = base_wide
        elif mod == 1:
            gross = base_wide // 3
            net = base_wide // 3  # ~3333 bps retention
        elif mod == 2:
            gross = base_wide * 4
            net = base_wide * 4  # clamped to 10_000 bps retention!
        elif mod == 3:
            gross = 0
            net = 0  # clamped to 0 bps retention
        else:
            gross = -base_wide * 2
            net = -base_wide * 3  # negative spread -> clamped to 0 bps retention

        if idx > 0:
            price += (idx * 7) * (10**36)  # varying positive deltas for median & p95 check
        wide_obs.append(
            PoolBlockObservation(
                block_number=50_000 + idx,
                pool_id=pool_whale,
                venue="whale_pool",
                route_family="wsteth_two_hop",
                price_wad=price,
                liquidity=(1 << 140) + idx if idx % 2 == 0 else 0,
                gross_spread_wei=gross,
                net_before_bribe_wei=net,
                observed_at_ms=(1_798_500_000_000 + idx) if idx % 2 == 0 else None,
                burn_observed=(idx % 4 == 0),
            )
        )

    py_model = calibrate_pool_lifecycle(wide_obs, lags=(1, 2, 3, 5), min_samples=5).to_dict()

    # 3a. Standard 10-key dicts (hits compact_columns fast path).
    rust_10 = bridge.calibrate_opportunity_lifecycle(
        {"observations": [o.to_dict() for o in wide_obs], "lags": [1, 2, 3, 5], "min_samples": 5}
    )
    assert rust_10 == py_model
    assert verify_lifecycle_model_seal(rust_10) is True

    # 3b. Mixed 8/9/10-key dicts (exercises non-compact standard dict fallback path!).
    mixed_dicts: list[dict[str, Any]] = []
    for idx, obs in enumerate(wide_obs):
        d = obs.to_dict()
        if idx % 3 == 0 and d["observed_at_ms"] is None and d["burn_observed"] is False:
            del d["observed_at_ms"]
            del d["burn_observed"]
        elif idx % 3 == 1 and d["observed_at_ms"] is None:
            del d["observed_at_ms"]
        mixed_dicts.append(d)
    rust_mixed = bridge.calibrate_opportunity_lifecycle(
        {"observations": mixed_dicts, "lags": [1, 2, 3, 5], "min_samples": 5}
    )
    assert rust_mixed == py_model
    assert verify_lifecycle_model_seal(rust_mixed) is True

    # 3c. Pure 8-key dicts (omitting both optional fields -> exercises 8-key compact path).
    obs_8 = [
        PoolBlockObservation(
            block_number=100 + idx,
            pool_id=pool_whale,
            venue="whale_pool",
            route_family="direct_single",
            price_wad=10**18 + idx * 10**15,
            liquidity=0,
            gross_spread_wei=100,
            net_before_bribe_wei=50,
        )
        for idx in range(5)
    ]
    dicts_8 = [
        {k: v for k, v in o.to_dict().items() if k not in ("observed_at_ms", "burn_observed")}
        for o in obs_8
    ]
    assert _pack_opportunity_lifecycle_compact_wire({"observations": dicts_8}) is not None
    rust_8 = bridge.calibrate_opportunity_lifecycle({"observations": dicts_8})
    py_8 = calibrate_pool_lifecycle(obs_8).to_dict()
    assert rust_8 == py_8
    assert verify_lifecycle_model_seal(rust_8) is True


# ---------------------------------------------------------------------------
# 4. Hostile Fail-Closed Bridge, Serde, C-ABI & Tampered Seal Tests
# ---------------------------------------------------------------------------


def test_hostile_fail_closed_bridge_ffi_and_response_decoder(
    bridge: FastpathBridge,
) -> None:
    """Every float, bool, duplicate, unknown key, tampered flag, and tampered seal fails closed."""
    base_obs: dict[str, Any] = {
        "block_number": 26_760_000,
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "venue": EKUBO_ETH_RETH_VENUE,
        "route_family": "direct_single",
        "price_wad": 1_158_000_000_000_000_000,
        "liquidity": 50_000_000_000_000_000_000_000,
        "gross_spread_wei": 100_000_000_000_000,
        "net_before_bribe_wei": 80_000_000_000_000,
        "observed_at_ms": 1_798_500_000_250,
        "burn_observed": False,
    }
    valid_req: dict[str, Any] = {
        "observations": [base_obs, {**base_obs, "block_number": 26_760_001}],
        "lags": [1, 2, 3, 5],
        "min_samples": 10,
    }

    # 4a. Raw C-ABI null / empty / invalid UTF-8 / malformed JSON / float / bool / unknown field.
    assert _call_raw_c_abi(bridge, None)["ok"] is False
    assert _call_raw_c_abi(bridge, b"")["ok"] is False
    assert _call_raw_c_abi(bridge, b"\xff\xfe")["ok"] is False
    assert _call_raw_c_abi(bridge, b"{not json")["ok"] is False
    assert (
        _call_raw_c_abi(
            bridge,
            json.dumps({**valid_req, "min_samples": 1.5}).encode(),
        )["ok"]
        is False
    )
    assert (
        _call_raw_c_abi(
            bridge,
            json.dumps({**valid_req, "min_samples": True}).encode(),
        )["ok"]
        is False
    )
    assert _call_raw_c_abi(bridge, json.dumps({**valid_req, "rogue": 1}).encode())["ok"] is False
    assert (
        _call_raw_c_abi(
            bridge,
            json.dumps({**valid_req, "observations": [{**base_obs, "price_wad": "0100"}]}).encode(),
        )["ok"]
        is False
    )
    assert (
        _call_raw_c_abi(
            bridge,
            json.dumps(
                {**valid_req, "observations": [{**base_obs, "gross_spread_wei": "-0"}]}
            ).encode(),
        )["ok"]
        is False
    )

    # 4b. Bridge rejects non-mapping, caller-supplied compact_columns, floats, and disallowed bools.
    with pytest.raises(TypeError, match="mapping"):
        bridge.calibrate_opportunity_lifecycle("not_a_mapping")  # type: ignore[arg-type]

    with pytest.raises(FastpathCallError, match="compact_columns"):
        bridge.calibrate_opportunity_lifecycle({**valid_req, "compact_columns": []})

    for top_num in ("min_samples",):
        with pytest.raises(TypeError, match="float"):
            bridge.calibrate_opportunity_lifecycle({**valid_req, top_num: 1.5})
        with pytest.raises(TypeError, match="boolean"):
            bridge.calibrate_opportunity_lifecycle({**valid_req, top_num: True})

    with pytest.raises(TypeError, match="float"):
        bridge.calibrate_opportunity_lifecycle({**valid_req, "lags": [1, 2.5]})
    with pytest.raises(TypeError, match="boolean"):
        bridge.calibrate_opportunity_lifecycle({**valid_req, "lags": [True, 2]})

    for obs_num in (
        "block_number",
        "price_wad",
        "liquidity",
        "gross_spread_wei",
        "net_before_bribe_wei",
        "observed_at_ms",
    ):
        with pytest.raises(TypeError, match="float"):
            bridge.calibrate_opportunity_lifecycle(
                {**valid_req, "observations": [{**base_obs, obs_num: 1.5}]}
            )
        with pytest.raises(TypeError, match="float"):
            bridge.calibrate_opportunity_lifecycle(
                {**valid_req, "observations": [{**base_obs, obs_num: float("nan")}]}
            )
        with pytest.raises(TypeError, match="boolean"):
            bridge.calibrate_opportunity_lifecycle(
                {**valid_req, "observations": [{**base_obs, obs_num: True}]}
            )

    with pytest.raises(FastpathCallError, match="control"):
        bridge.calibrate_opportunity_lifecycle(
            {**valid_req, "observations": [{**base_obs, "venue": "bad\x00venue"}]}
        )

    # 4c. Domain validation failures in Rust kernel.
    bad_requests: list[tuple[dict[str, Any], str]] = [
        ({**valid_req, "observations": []}, "non-empty"),
        ({**valid_req, "rogue_root": 1}, "unknown field"),
        ({**valid_req, "observations": [{**base_obs, "rogue_obs": 1}]}, "unknown field"),
        ({**valid_req, "lags": []}, "lags must be non-empty"),
        ({**valid_req, "lags": [0, 1]}, "must be >= 1"),
        ({**valid_req, "lags": [1, 1]}, "duplicate lag"),
        ({**valid_req, "lags": [3, 1]}, "sorted strictly ascending"),
        ({**valid_req, "min_samples": 0}, "min_samples must be >= 1"),
        ({**valid_req, "observations": [{**base_obs, "block_number": 0}]}, "block_number"),
        ({**valid_req, "observations": [{**base_obs, "price_wad": 0}]}, "price_wad"),
        ({**valid_req, "observations": [{**base_obs, "liquidity": -1}]}, "negative"),
        ({**valid_req, "observations": [{**base_obs, "observed_at_ms": 0}]}, "observed_at_ms"),
        (
            {**valid_req, "observations": [{**base_obs, "observed_at_ms": 1 << 64}]},
            "overflows u64",
        ),
        ({**valid_req, "observations": [{**base_obs, "burn_observed": 1}]}, "strict boolean"),
        ({**valid_req, "observations": [{**base_obs, "route_family": "bad"}]}, "route_family"),
        ({**valid_req, "observations": [{**base_obs, "pool_id": " 0x11 "}]}, "whitespace"),
        ({**valid_req, "observations": [{**base_obs, "venue": "v\n1"}]}, "control"),
        (
            {
                **valid_req,
                "observations": [
                    base_obs,
                    {**base_obs, "pool_id": EKUBO_ETH_RETH_POOL_ID.upper().replace("0X", "0x")},
                ],
            },
            "duplicate observation",
        ),
        (
            {
                **valid_req,
                "observations": [
                    base_obs,
                    {**base_obs, "block_number": 26_760_001, "venue": "other_venue"},
                ],
            },
            "conflicting venue",
        ),
        (
            {
                **valid_req,
                "observations": [
                    base_obs,
                    {**base_obs, "block_number": 26_760_001, "route_family": "other"},
                ],
            },
            "conflicting route_family",
        ),
    ]
    for bad_req, expected_substr in bad_requests:
        with pytest.raises(FastpathCallError, match=expected_substr):
            bridge.calibrate_opportunity_lifecycle(bad_req)

    # 4d. Response decoder fail-closed checks on tampered authority flags, keys, decimals, & seal!
    good_raw = _call_raw_c_abi(bridge, pydantic_core.to_json(valid_req))["result"]
    decoded_good = _decode_opportunity_lifecycle_result(good_raw)
    assert verify_lifecycle_model_seal(decoded_good) is True

    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        tampered_flag = {**good_raw, flag: True}
        with pytest.raises(FastpathCallError, match=flag):
            _decode_opportunity_lifecycle_result(tampered_flag)
        assert verify_lifecycle_model_seal(tampered_flag) is False

    # Tampered model_sha256 (1-bit hex flip AND malformed digest) MUST fail closed!
    orig_sha = good_raw["model_sha256"]
    flipped_last = "0" if orig_sha[-1] != "0" else "1"
    tampered_sha = {**good_raw, "model_sha256": orig_sha[:-1] + flipped_last}
    with pytest.raises(FastpathCallError, match="model_sha256 verification failed"):
        _decode_opportunity_lifecycle_result(tampered_sha)
    assert verify_lifecycle_model_seal(tampered_sha) is False

    # Fast wire decoder also rejects tampered raw bytes, tampered digest, and tampered flags!
    raw_fn = bridge._calibrate_opportunity_lifecycle_fn
    assert raw_fn is not None
    ptr = raw_fn(pydantic_core.to_json(valid_req))
    assert ptr
    try:
        good_wire_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert good_wire_bytes is not None
    good_parsed: Any = pydantic_core.from_json(
        good_wire_bytes, allow_inf_nan=False, cache_strings="all"
    )
    assert _decode_opportunity_lifecycle_result_fast(good_wire_bytes, good_parsed["result"]) == (
        decoded_good
    )
    tampered_wire = good_wire_bytes.replace(
        b'"execution_eligible":false', b'"execution_eligible":true', 1
    )
    assert (
        _decode_opportunity_lifecycle_result_fast(
            tampered_wire, {**good_parsed["result"], "execution_eligible": True}
        )
        is None
    )
    tampered_sha_wire = good_wire_bytes.replace(
        orig_sha.encode(), (orig_sha[:-1] + flipped_last).encode(), 1
    )
    assert _decode_opportunity_lifecycle_result_fast(tampered_sha_wire, tampered_sha) is None

    with pytest.raises(FastpathCallError, match="invalid model_sha256"):
        _decode_opportunity_lifecycle_result({**good_raw, "model_sha256": "not_hex"})

    # Mutated field with original seal MUST fail closed!
    tampered_field = copy.deepcopy(good_raw)
    tampered_field["min_samples"] = 999
    with pytest.raises(FastpathCallError, match="model_sha256 verification failed"):
        _decode_opportunity_lifecycle_result(tampered_field)

    # Tampered schema, extra key, float leak, zero denominator, malformed decimal str!
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_opportunity_lifecycle_result({**good_raw, "schema": "tampered.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_opportunity_lifecycle_result({**good_raw, "extra": 1})
    bad_dec = copy.deepcopy(good_raw)
    bad_dec["min_samples"] = "010"
    with pytest.raises(FastpathCallError, match="invalid integer string"):
        _decode_opportunity_lifecycle_result(bad_dec)
    bad_den = copy.deepcopy(good_raw)
    bad_den["pools"][EKUBO_ETH_RETH_POOL_ID]["burn_competition_rate_exact"]["denominator"] = 0
    with pytest.raises(FastpathCallError, match="denominator"):
        _decode_opportunity_lifecycle_result(bad_den)

    # 4e. Missing C-ABI symbol fails closed cleanly.
    saved = bridge._calibrate_opportunity_lifecycle_fn
    try:
        bridge._calibrate_opportunity_lifecycle_fn = None
        with pytest.raises(FastpathCallError, match="oasis_calibrate_opportunity_lifecycle_json"):
            bridge.calibrate_opportunity_lifecycle(valid_req)
    finally:
        bridge._calibrate_opportunity_lifecycle_fn = saved


# ---------------------------------------------------------------------------
# 5. Wave 32 Aleph 4-Pool x 345-Block (1,380 Observations) Release Benchmark
# ---------------------------------------------------------------------------


def _build_aleph_4pool_345block_dataset() -> tuple[
    list[PoolBlockObservation], list[dict[str, Any]]
]:
    """Build realistic 4-pool x 345-block (1,380 observations) mainnet calibration dataset."""
    pool_specs: tuple[tuple[str, str, LifecycleRouteFamily, int, int, int], ...] = (
        (
            EKUBO_ETH_RETH_POOL_ID,
            EKUBO_ETH_RETH_VENUE,
            "direct_single",
            1_158_000_000_000_000_000,
            50_000_000_000_000_000_000_000,
            0,
        ),
        (
            UNIV4_C1ACF514_POOL_ID,
            "univ4_eth_reth_c1acf514",
            "direct_single",
            1_158_500_000_000_000_000,
            25_000_000_000_000_000_000_000,
            1,
        ),
        (
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "univ4_wsteth_reth_f24af07c",
            "wsteth_two_hop",
            1_157_800_000_000_000_000,
            100_000_000_000_000_000_000_000,
            2,
        ),
        (
            UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
            "univ4_wsteth_reth_5a28ed79",
            "wsteth_two_hop",
            1_159_000_000_000_000_000,
            6_000_000_000_000_000_000_000,
            3,
        ),
    )

    base_block = 26_760_000
    obs_objs: list[PoolBlockObservation] = []
    obs_dicts: list[dict[str, Any]] = []
    for pool_id, venue, family, base_price, base_liq, mode in pool_specs:
        price = base_price
        liq = base_liq
        for idx in range(345):
            # Include realistic 2-block RPC gaps at idx 120 and 240.
            block_num = base_block + idx + (2 if idx >= 120 else 0) + (3 if idx >= 240 else 0)
            if mode == 0:
                # deep_combo: stable spread, low price churn (~15%)
                if idx % 7 == 0:
                    price += 500_000_000_000_000 if (idx % 14 == 0) else -500_000_000_000_000
                net = 90_000_000_000_000 + (idx % 11) * 1_000_000_000_000
            elif mode == 1:
                # bounded_combo: ~75% survival, ~20% price churn
                if idx % 5 == 0:
                    price += 1_200_000_000_000_000 if (idx % 10 == 0) else -1_200_000_000_000_000
                net = 70_000_000_000_000 if (idx % 4 != 3) else -15_000_000_000_000
            elif mode == 2:
                # fast_only: spikes collapse quickly (~50% survival, high churn)
                if idx % 2 == 0:
                    price += 3_000_000_000_000_000 if (idx % 4 == 0) else -3_000_000_000_000_000
                net = 130_000_000_000_000 if (idx % 4 in (0, 1)) else -20_000_000_000_000
            else:
                # insufficient_evidence: only 6 positive-net opportunities (< min_samples=10)
                net = 40_000_000_000_000 if idx < 7 else -50_000_000_000_000

            if idx % 25 == 0 and idx > 0:
                liq += 10**19
            gross = net + 25_000_000_000_000
            burn = (idx % 37 == 0) and mode in (0, 2)
            obs = PoolBlockObservation(
                block_number=block_num,
                pool_id=pool_id,
                venue=venue,
                route_family=family,
                price_wad=price,
                liquidity=liq,
                gross_spread_wei=gross,
                net_before_bribe_wei=net,
                observed_at_ms=1_798_500_000_000 + block_num * 12_000,
                burn_observed=burn,
            )
            obs_objs.append(obs)
            obs_dicts.append(obs.to_dict())

    assert len(obs_objs) == 1_380
    return obs_objs, obs_dicts


def test_aleph_4pool_345block_parity_and_release_latency(bridge: FastpathBridge) -> None:
    """Verify exact 1,380-observation parity + model_sha256 AND single-FFI p50 < 2.0 ms."""
    obs_objs, obs_dicts = _build_aleph_4pool_345block_dataset()
    req: dict[str, Any] = {
        "observations": obs_dicts,
        "lags": [1, 2, 3, 5],
        "min_samples": 10,
    }

    # Exact 0-wei + model_sha256 parity on all 1,380 observations across all 4 tiers!
    py_model = calibrate_pool_lifecycle(obs_objs, lags=(1, 2, 3, 5), min_samples=10).to_dict()
    rust_model = bridge.calibrate_opportunity_lifecycle(req)
    _assert_no_floats(rust_model)
    _assert_locked_flags(rust_model)
    assert rust_model == py_model
    assert rust_model["model_sha256"] == py_model["model_sha256"]
    assert verify_lifecycle_model_seal(rust_model) is True
    assert rust_model["tier_counts"] == {
        "fast_only": 1,
        "bounded_combo": 1,
        "deep_combo": 1,
        "insufficient_evidence": 1,
    }

    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    # Warmup 10 calls.
    for _ in range(10):
        resp = bridge.calibrate_opportunity_lifecycle(req)
        assert resp["total_observations"] == 1_380

    # Measure 100 end-to-end calls through FastpathBridge.calibrate_opportunity_lifecycle.
    timings_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        resp = bridge.calibrate_opportunity_lifecycle(req)
        timings_ns.append(time.perf_counter_ns() - t0)
        assert resp["release_permitted"] is False

    # Measure phase breakdown (py_enc, ffi, py_dec).
    raw_fn = bridge._calibrate_opportunity_lifecycle_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        wire = _pack_opportunity_lifecycle_compact_wire(req)
        assert wire is not None
        encoded = pydantic_core.to_json(wire)
        t1 = time.perf_counter_ns()
        ptr = raw_fn(encoded)
        assert ptr
        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert raw_bytes is not None
        t2 = time.perf_counter_ns()
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="all")
        decoded = _decode_opportunity_lifecycle_result_fast(raw_bytes, parsed["result"])
        assert decoded is not None
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    # Measure Python reference calibrate_pool_lifecycle on identical 1,380 dicts (end-to-end).
    py_ns: list[int] = []
    for _ in range(20):
        t0 = time.perf_counter_ns()
        py_res = calibrate_pool_lifecycle(
            [PoolBlockObservation(**d) for d in obs_dicts],
            lags=(1, 2, 3, 5),
            min_samples=10,
        ).to_dict()
        py_ns.append(time.perf_counter_ns() - t0)
        assert py_res["total_observations"] == 1_380

    timings_ns.sort()
    total_p50_ms = statistics.median(timings_ns) / 1_000_000.0
    total_p95_ms = timings_ns[94] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    py_p50_ms = statistics.median(py_ns) / 1_000_000.0
    speedup_vs_python = py_p50_ms / total_p50_ms

    print(
        f"opportunity_lifecycle_4pool_345blk_1380obs_release_latency: "
        f"py_enc_ms={py_enc_ms:.4f}ms ffi_ms={ffi_ms:.4f}ms py_dec_ms={py_dec_ms:.4f}ms "
        f"total_p50_ms={total_p50_ms:.4f}ms total_p95_ms={total_p95_ms:.4f}ms "
        f"py_p50_ms={py_p50_ms:.4f}ms speedup_vs_python={speedup_vs_python:.2f}x"
    )
    assert total_p50_ms < 2.0, (
        f"expected release p50 < 2.0ms, got p50={total_p50_ms:.4f}ms p95={total_p95_ms:.4f}ms"
    )
