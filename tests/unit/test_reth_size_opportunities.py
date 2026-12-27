"""Synthetic burn quantities, independently scored against the preceding block."""

from typing import Any

import pytest

from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI, STANDARD_SIZES_WEI
from scripts.reth_size_opportunities import burn_size_opportunities


def _burn(
    n: int, pos: int, amount: int, collateral: int | None = 11, rate: int = 12 * 10**17
) -> dict[str, Any]:
    return {
        "tx_hash": f"0x{n * 100 + pos:064x}",
        "block_number": n,
        "tx_index": pos,
        "tx_reth_burned_wei": str(amount),
        "parent_collateral_wei": None if collateral is None else str(collateral),
        "parent_exchange_rate_wad": None if collateral is None else str(rate),
    }


def test_fixed_sizes_use_the_transaction_sum_and_all_burn_transactions() -> None:
    rows = [
        _burn(101, 1, 5 * 10**15, None),
        _burn(102, 3, 6 * 10**15),
        _burn(102, 5, 6 * 10**15 + 1),
    ]
    before = [dict(row) for row in rows]
    result = burn_size_opportunities(rows, NATURAL_SIZES_WEI)
    assert rows == before
    assert result["transactions"] == 3 and result["blocks"] == 2
    assert result["standard_19"]["amount_hits"] == 1
    assert result["natural_32"]["amount_hits"] == 2
    assert result["published"] == result["natural_32"]
    assert result["published"]["amount_hits_bps"] == 6_666
    assert result["comparisons"][-1]["natural_32"]["relative_gap"] == {
        "numerator": 1,
        "denominator": 6 * 10**15 + 1,
    }
    assert result["counts_toward_threshold"] is result["counts_toward_direct_5bps_gate"] is False
    assert "within_threshold" not in result and "execution_eligible" not in result
    other = burn_size_opportunities(rows, STANDARD_SIZES_WEI)
    assert other["published"] == result["standard_19"]
    assert other["natural_32"] == result["natural_32"]


def test_first_observed_block_preceding_window_and_shared_balance() -> None:
    # With C=12 wei and a rate of 1.3, 9 and 9 both fit. C=11 and R=1.3
    # gives floor 8, while redemption of 9 floors to 11.
    rows = [
        _burn(101, 2, 9, None),
        _burn(102, 3, 9, 11, 13 * 10**17) | {"parent_source": "same_window"},
        _burn(102, 4, 8, 11, 13 * 10**17) | {"parent_source": "same_window"},
        _burn(201, 1, 9, 12, 13 * 10**17) | {"parent_source": "preceding_window"},
        _burn(204, 0, 9, None),
    ]
    result = burn_size_opportunities(rows, (8, 10))
    missing, first, later, boundary, gap = result["comparisons"]
    assert result["missing_parent_transactions"] == 2
    assert result["shared_balance_transactions"] == 1
    assert missing["parent_floor"] is gap["parent_upper"] is None
    assert first["parent_floor"]["nearest_reth_wei"] == "8"
    assert first["parent_upper"]["nearest_reth_wei"] == "9"
    assert first["parent_upper"]["exact"] and not first["parent_floor"]["exact"]
    assert first["published"]["nearest_reth_wei"] == "8"  # lower on tie
    assert later["parent_status"] == "shared_parent_balance"
    assert later["parent_floor"] is later["parent_upper"] is None
    assert boundary["parent_source"] == "preceding_window" and boundary["parent_floor"]["exact"]
    assert result["parent_upper"]["observations"] == 2
    assert result["parent_upper"]["amount_hits"] == 2
    assert result["parent_floor"]["amount_hits"] == 1
    assert result["parent_floor"]["median_nearest_quantity_gap"] == {
        "numerator": 1,
        "denominator": 18,
    }
    assert burn_size_opportunities(rows[:2], (8, 10))["comparisons"] == [missing, first]


def test_empty_and_zero_parent_collateral_are_distinct() -> None:
    empty = burn_size_opportunities([], NATURAL_SIZES_WEI)
    for model in ("standard_19", "natural_32", "published", "parent_floor", "parent_upper"):
        assert empty[model]["observations"] == 0
        assert (
            empty[model]["amount_hits_bps"] is empty[model]["median_nearest_quantity_gap"] is None
        )
    rows = [_burn(9, 0, 5, 0), _burn(10, 2, 6, None)]
    result = burn_size_opportunities(rows, (1, 2))
    assert result["parent_upper"]["observations"] == 1
    assert result["parent_upper"]["amount_hits_bps"] == 0
    assert result["comparisons"][0]["parent_upper"]["nearest_reth_wei"] == "0"
    assert result["comparisons"][1]["parent_status"] == "missing_parent"


def test_parent_bounds_ignore_realized_amount_and_exhaust_integer_capacity() -> None:
    wad = 10**18
    for rate in (wad, wad + 1, 1178288154107529568):
        for collateral in (0, 1, 10**18 - 1, 10**24 + 1, (1 << 256) - 1):
            rows = [_burn(9, 2, 1, collateral, rate), _burn(11, 7, 9 * wad, collateral, rate)]
            a, b = burn_size_opportunities(rows, STANDARD_SIZES_WEI)["comparisons"]
            floor = int(a["parent_floor"]["nearest_reth_wei"])
            upper = int(a["parent_upper"]["nearest_reth_wei"])
            assert floor == int(b["parent_floor"]["nearest_reth_wei"])
            assert upper == int(b["parent_upper"]["nearest_reth_wei"])
            assert floor * rate <= collateral * wad < (floor + 1) * rate
            assert upper * rate // wad <= collateral < (upper + 1) * rate // wad


@pytest.mark.parametrize(
    "override",
    [
        {"tx_hash": "0x1"},
        {"tx_index": 0.0},
        {"block_number": True},
        {"parent_source": "same_block"},
        {"parent_source": "missing"},
        {"parent_collateral_wei": "01"},
        {"parent_collateral_wei": None},
        {"parent_exchange_rate_wad": None},
        {"parent_exchange_rate_wad": "0"},
        {"tx_reth_burned_wei": 1},
        {"tx_reth_burned_wei": "0"},
        {"tx_reth_burned_wei": str(1 << 256)},
        {"parent_collateral_wei": str((1 << 256) - 1), "parent_exchange_rate_wad": "1"},
    ],
)
def test_reject_invalid_burn_or_parent(override: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        burn_size_opportunities([_burn(101, 0, 10) | override], STANDARD_SIZES_WEI)


def test_reject_reused_or_conflicting_positions_parents_and_amounts() -> None:
    first = _burn(101, 2, 5)
    for second in (
        _burn(101, 1, 5),
        _burn(100, 9, 5),
        _burn(101, 2, 6) | {"tx_hash": "0x" + "a" * 64},
        _burn(101, 3, 6) | {"tx_hash": first["tx_hash"]},
        _burn(101, 3, 6, 12),
        _burn(101, 3, 6, None),
    ):
        with pytest.raises(ValueError):
            burn_size_opportunities([first, second], NATURAL_SIZES_WEI)
    for sizes in ((), (1,), (0, 1), (1, 1), (2, 1), (True, 2), (2, 1 << 127), tuple(range(1, 34))):
        with pytest.raises(ValueError):
            burn_size_opportunities([], sizes)
