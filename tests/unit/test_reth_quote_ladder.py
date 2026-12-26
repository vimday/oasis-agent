"""Synthetic parent states and fixed integer vectors for the rETH quote ladder."""

import json
from itertools import pairwise
from typing import Any

import pytest

from oasis_agent.fastpath import reth_quote_ladder as ladder
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.models.common import canonical_json, sha256_hex
from tests.unit.test_reth_direct_quotes import _pools


def test_standard_plan_commits_probe_order_and_coverage() -> None:
    sizes = ladder.parse_ladder_sizes("standard")
    assert sizes == ladder.STANDARD_SIZES_WEI
    assert sizes[:-1] == tuple(m * 10**n for n in range(14, 20) for m in (1, 2, 5))
    assert sizes[-1] == 10**20
    assert ladder.parse_ladder_sizes("2,5") == (2, 5)
    plan = ladder.ladder_plan(3, (2, 5))
    assert plan["schema"] == "reth_direct_ladder_plan.v2"
    assert plan["depth_limit"]["max_bisections"] == 127
    assert plan["sizes_wei"] == ["2", "3", "5"]
    assert plan["probe_size_reth_wei"] == "3"
    assert plan == ladder.ladder_plan(3, (2, 3, 5))
    assert plan["plan_sha256"] != ladder.ladder_plan(5, (2, 3, 5))["plan_sha256"]
    assert plan.pop("plan_sha256") == sha256_hex(canonical_json(plan))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "standard ",
        "0,1",
        "1",
        "01,2",
        "1,1",
        "3,2",
        "1, 2",
        "+1,2",
        "1,\uff12",
        "1,2,",
        "1,2\n",
        "1,2.0",
        "1,2e3",
        f"1,{2**127}",
        ",".join(map(str, range(1, 34))),
        None,
    ],
)
def test_noncanonical_sizes(text: Any) -> None:
    with pytest.raises(ValueError):
        ladder.parse_ladder_sizes(text)


@pytest.mark.parametrize(
    ("probe", "sizes"),
    [
        (1, ()),
        (1, (2,)),
        (1, (1, 1)),
        (1, (2, 1)),
        (1, (1, 2.0)),
        (1, (True, 2)),
        (1, [1, 2]),
        (1, (0, 1)),
        (True, (1, 2)),
        (1 << 127, (1, 2)),
        (33, tuple(range(1, 33))),
    ],
)
def test_invalid_plan(probe: Any, sizes: Any) -> None:
    with pytest.raises(ValueError):
        ladder.ladder_plan(probe, sizes)


def test_frozen_formula_matches_every_integer_step_without_live_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pools = _pools(v4_protocol_fee=4_097_000, v4_2_protocol_fee=512_125)
    plan = ladder.ladder_plan(10**17, ladder.STANDARD_SIZES_WEI)
    frozen = ladder.build_ladder(pools, plan)
    assert frozen["plan_sha256"] == plan["plan_sha256"]
    assert len(frozen["levels"]) == 19
    for level in frozen["levels"]:
        assert level["quotes"] == direct_quotes_for_size(pools, int(level["reth_out_wei"]))
    frozen = json.loads(canonical_json(frozen))
    sizes = ladder.STANDARD_SIZES_WEI
    probes = [
        (low, high, amount, row)
        for low, high in pairwise(sizes)
        for amount in (low + 1, (low + high) // 2, high - 1)
        for row in direct_quotes_for_size(pools, amount)
    ]
    pools.clear()
    monkeypatch.setattr(ladder, "direct_quotes_for_size", lambda *_: pytest.fail("later requote"))
    for low, high, amount, row in probes:
        result = ladder.curve_quote(frozen, row["pool_id"], amount)
        curve = frozen["curves"][row["pool_id"]]
        if row["status"] == "quoted":
            assert result["status"] == "quoted"
            assert result["eth_in_wei"] == row["eth_in_wei"]
            assert result["lower_reth_wei"] == str(low)
            if high <= int(curve["upper_reth_wei"]):
                assert result["upper_reth_wei"] == str(high)
                assert result["upper_kind"] == "level"
            else:
                assert result["upper_reth_wei"] == curve["depth_limit"]["reth_out_wei"]
                assert result["upper_kind"] == "depth_limit"
        else:
            assert result["eth_in_wei"] is None


def test_equal_rounded_costs_are_monotone_and_v4_rounding_is_preserved() -> None:
    pools = _pools(v4_liq=1 << 100)
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(1, (1, 10)))
    assert ladder.curve_quote(frozen, pools[2]["pool_id"], 2)["eth_in_wei"] == "20"


@pytest.mark.parametrize(
    ("index", "cap"),
    [(0, 826_044_464_622_190_664), (1, 19_542_311_022_307_142_213), (2, 13_056_920_320_108_662)],
)
def test_safe_depth_is_frozen_before_fill_and_never_becomes_fixed(index: int, cap: int) -> None:
    pools = _pools()
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(1, (1, 2**127 - 1)))
    assert len(frozen["levels"]) == 2
    assert frozen["levels"][1]["quotes"][index]["status"] == "active_tick_boundary"
    expected = direct_quotes_for_size(pools, cap - 1)[index]
    pid = expected["pool_id"]
    assert frozen["curves"][pid]["depth_limit"] == {
        "reth_out_wei": str(cap - 1),
        "eth_in_wei": expected["eth_in_wei"],
        "next_reth_out_wei": str(cap),
        "next_status": "active_tick_boundary",
    }
    assert direct_quotes_for_size(pools, cap)[index]["status"] == "active_tick_boundary"
    for amount in (cap - 2, cap - 1):
        result = ladder.curve_quote(frozen, pid, amount)
        assert result["status"] == "quoted"
        assert result["eth_in_wei"] == direct_quotes_for_size(pools, amount)[index]["eth_in_wei"]
        assert result["upper_kind"] == "depth_limit"
        assert result["upper_reth_wei"] == str(cap - 1)
    for amount in (cap, cap + 1):
        assert ladder.curve_quote(frozen, pid, amount)["eth_in_wei"] is None


def test_no_dynamic_endpoint_for_empty_pool_or_adjacent_limit() -> None:
    pools = _pools(v4_ok=False)
    cap = 13_056_920_320_108_662
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(cap, (cap - 1, cap)))
    assert frozen["curves"][pools[2]["pool_id"]] is None
    assert frozen["curves"][pools[3]["pool_id"]]["depth_limit"] is None
    assert frozen["curves"][pools[4]["pool_id"]]["depth_limit"] is None


def test_unrelated_failure_aborts_bisection(monkeypatch: pytest.MonkeyPatch) -> None:
    pools = _pools()
    pid = pools[4]["pool_id"]

    def fail_midpoint(state: Any, n: int) -> list[dict[str, Any]]:
        rows = direct_quotes_for_size(state, n)
        if n == 5 * 10**17:
            rows[0].update(status="amount_out_of_range", eth_in_wei=None)
        return rows

    monkeypatch.setattr(ladder, "direct_quotes_for_size", fail_midpoint)
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(1, (1, 10**18)))
    assert frozen["curves"][pid]["depth_limit"] is None
    assert ladder.curve_quote(frozen, pid, 2)["eth_in_wei"] is None


@pytest.mark.parametrize(
    ("field", "bad"),
    [("next_status", "invalid_pool_state"), ("eth_in_wei", "1"), ("next_reth_out_wei", "5")],
)
def test_reject_conflicting_depth_proof(field: str, bad: str) -> None:
    pools = _pools()
    pid = pools[4]["pool_id"]
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(1, (1, 10**18)))
    frozen["curves"][pid]["depth_limit"][field] = bad
    del frozen["ladder_sha256"]
    frozen["ladder_sha256"] = sha256_hex(canonical_json(frozen))
    assert ladder.curve_quote(frozen, pid, 2)["eth_in_wei"] is None


def test_no_exact_level_extrapolation_unknown_pool_or_unusable_pool() -> None:
    pools = _pools(v4_ok=False)
    frozen = ladder.build_ladder(pools, ladder.ladder_plan(10, (2, 20)))
    pid = pools[4]["pool_id"]
    for amount in (2, 10, 20):
        assert ladder.curve_quote(frozen, pid, amount)["status"] == "exact_level"
    for bad in (True, -1, 0, 1, 21, 1 << 127):
        assert ladder.curve_quote(frozen, pid, bad)["eth_in_wei"] is None
    for wrong in ("foreign", pools[2]["pool_id"]):
        assert ladder.curve_quote(frozen, wrong, 3)["eth_in_wei"] is None


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "foreign", "cost", "price", "fee", "bounds", "hash"]
)
def test_reject_broken_ladder_even_with_a_recomputed_digest(defect: str) -> None:
    pools = _pools()
    plan = ladder.ladder_plan(10, (1, 20))
    with pytest.raises(ValueError):
        ladder.build_ladder(pools, plan | {"algorithm": "other"})
    frozen = ladder.build_ladder(pools, plan)
    pid = pools[4]["pool_id"]
    levels = frozen["levels"]
    if defect == "missing":
        levels.pop(1)
    elif defect == "duplicate":
        levels[1] = levels[0]
    elif defect == "foreign":
        levels[1]["quotes"][0] = levels[1]["quotes"][1]
    elif defect == "cost":
        levels[1]["quotes"][0]["eth_in_wei"] = "1"
    elif defect == "price":
        frozen["curves"][pid]["sqrt_price"] = "0"
    elif defect == "fee":
        # A one-unit change in the Q64 fee can leave both tiny endpoint costs intact.
        frozen["curves"][pid]["fee_num"] = "9223372036854774"
    elif defect == "bounds":
        frozen["curves"][pid]["upper_reth_wei"] = "21"
    if defect == "hash":
        frozen["ladder_sha256"] = "00" * 32
    else:
        del frozen["ladder_sha256"]
        frozen["ladder_sha256"] = sha256_hex(canonical_json(frozen))
    assert ladder.curve_quote(frozen, pid, 5)["eth_in_wei"] is None
