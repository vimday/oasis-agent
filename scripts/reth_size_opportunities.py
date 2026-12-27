"""Compare transaction burn quantities with fixed sizes and two parent-only estimates.

The caller verifies parent identity, timing and continuity. A burn is not evidence
of a pool fill. None of these size comparisons measures a price or a return.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from statistics import median
from typing import Any

from oasis_agent.fastpath.cl_depth_quote import WAD
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI, STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_quote_ladder import _checked as _checked_sizes


def _amount(value: object, *, allow_zero: bool = False) -> int:
    if (
        type(value) is not str
        or not re.fullmatch("0|[1-9][0-9]{0,77}", value)
        or (value == "0" and not allow_zero)
        or int(value) >= 1 << 256
    ):
        raise ValueError("invalid wei or WAD amount")
    return int(value)


def _parent(row: Mapping[str, Any]) -> tuple[str, int | None, int | None]:
    if "parent_collateral_wei" not in row or "parent_exchange_rate_wad" not in row:
        raise ValueError("missing parent fields")
    c, r = row["parent_collateral_wei"], row["parent_exchange_rate_wad"]
    if c is None and r is None and row.get("parent_source", "missing") == "missing":
        return "missing", None, None
    source = row.get("parent_source", "verified_parent")
    if source not in ("verified_parent", "same_window", "preceding_window"):
        raise ValueError("invalid parent source")
    return source, _amount(c, allow_zero=True), _amount(r)


def _ratio(q: Fraction) -> dict[str, int]:
    return {"numerator": q.numerator, "denominator": q.denominator}


def _summary(gaps: list[Fraction]) -> dict[str, Any]:
    hits = gaps.count(Fraction(0))
    return {
        "observations": len(gaps),
        "amount_hits": hits,
        "amount_hits_bps": hits * 10_000 // len(gaps) if gaps else None,
        "median_nearest_quantity_gap": _ratio(median(gaps)) if gaps else None,
    }


def burn_size_opportunities(
    rows: Sequence[Mapping[str, Any]], sizes: tuple[int, ...]
) -> dict[str, Any]:
    """Score all transaction sums against the two reference ladders and supplied plan.

    Each parent balance is scored once, against the first burn transaction in
    its child. Never infer that balance from child redemptions or replenish it
    for later transactions. The two integer bounds model a WAD exchange rate.
    """
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes | bytearray):
        raise ValueError("expected ordered burn transactions")
    try:
        _checked_sizes(sizes)
    except ValueError:
        raise ValueError("expected 2..32 increasing positive int128 sizes") from None
    fixed = {"standard_19": STANDARD_SIZES_WEI, "natural_32": NATURAL_SIZES_WEI, "published": sizes}
    gaps: dict[str, list[Fraction]] = {k: [] for k in (*fixed, "parent_floor", "parent_upper")}
    seen: set[str] = set()
    sources: Counter[str] = Counter()
    comparisons = []
    previous = (-1, -1)
    prior_parent = None
    missing = shared = 0
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("expected a burn transaction")
        tx, block, index = row.get("tx_hash"), row.get("block_number"), row.get("tx_index")
        if (
            type(tx) is not str
            or not re.fullmatch("0x[0-9a-f]{64}", tx)
            or tx in seen
            or type(block) is not int
            or not 0 < block < 1 << 64
            or type(index) is not int
            or not 0 <= index < 1 << 64
            or (block, index) <= previous
        ):
            raise ValueError("invalid or unordered burn transaction")
        seen.add(tx)
        amount = _amount(row.get("tx_reth_burned_wei"))
        parent = _parent(row)
        source, collateral, rate = parent
        first = block != previous[0]
        if first:
            sources[source] += 1
        elif parent != prior_parent:
            raise ValueError("conflicting parent for burns in the same block")
        prior_parent, previous = parent, (block, index)
        estimates = {k: min(levels, key=lambda q: abs(q - amount)) for k, levels in fixed.items()}
        if collateral is None or rate is None:
            status = "missing_parent"
            missing += 1
        elif not first:
            status = "shared_parent_balance"
            shared += 1
        else:
            status = "compared"
            estimates["parent_floor"] = collateral * WAD // rate
            # Largest q satisfying floor(q * rate / WAD) <= collateral.
            estimates["parent_upper"] = ((collateral + 1) * WAD - 1) // rate
            if estimates["parent_upper"] >= 1 << 256:
                raise ValueError("parent quantity exceeds uint256")
        result: dict[str, Any] = {
            "tx_hash": tx,
            "block_number": block,
            "tx_index": index,
            "tx_reth_burned_wei": str(amount),
            "first_burn_transaction_in_block": first,
            "parent_source": source,
            "parent_status": status,
            "parent_collateral_wei": row["parent_collateral_wei"],
            "parent_exchange_rate_wad": row["parent_exchange_rate_wad"],
            "parent_floor": None,
            "parent_upper": None,
        }
        for model, prediction in estimates.items():
            gap = Fraction(abs(prediction - amount), amount)
            gaps[model].append(gap)
            result[model] = {
                "nearest_reth_wei": str(prediction),
                "exact": gap == 0,
                "relative_gap": _ratio(gap),
            }
        comparisons.append(result)
    return {
        "scope": "burn_transaction_quantity_only",
        "quantity_gap_unit": "absolute_reth_wei_distance_divided_by_tx_reth_burned_wei",
        "parent_basis": "first_burn_transaction_per_child_block_only",
        "transactions": len(comparisons),
        "blocks": sources.total(),
        "blocks_by_parent_source": dict(sources),
        "missing_parent_transactions": missing,
        "shared_balance_transactions": shared,
        "published_sizes_wei": list(map(str, sizes)),
        **{key: _summary(values) for key, values in gaps.items()},
        "comparisons": comparisons,
        "counts_toward_threshold": False,
        "counts_toward_direct_5bps_gate": False,
    }
