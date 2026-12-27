"""Count known wstETH pool events alongside the independent direct ETH/rETH scan.

Same-transaction candidates describe signed Swap deltas only. Manager logs cannot
prove the intermediate transfers, the recipient, or the absence of other venues.
"""

from collections import Counter
from typing import Any

from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)
from scripts.reth_forward_receipts import _quantity
from scripts.reth_natural_receipts import _scan, _swap

_EK = EKUBO_ETH_WSTETH_POOL_ID
_V4 = (UNIV4_WSTETH_RETH_PRIMARY_POOL_ID, UNIV4_WSTETH_RETH_SECONDARY_POOL_ID)
_POOLS = (_EK, *_V4)
_EXCLUSIONS = ("additional_manager_swaps", "incompatible_direction", "wsteth_amount_mismatch")


def _directions(pid: str) -> tuple[str, str]:
    return (
        ("eth_to_wsteth", "wsteth_to_eth") if pid == _EK else ("wsteth_to_reth", "reth_to_wsteth")
    )


def _leg(swap: dict[str, Any]) -> tuple[str, int, int] | None:
    """Bind the entire pool ID to its decoder and normalize signs to pool inflows."""
    pid = swap["pool_id"]
    if "delta0" in swap:
        return (pid, swap["delta0"], swap["delta1"]) if pid == _EK else None
    return (pid, -swap["amount0"], -swap["amount1"]) if pid in _V4 else None


class RouteActivity:
    """Accumulate one prechecked manager log response per completed block."""

    def __init__(self) -> None:
        self._last_height = -1
        self._totals: Counter[str] = Counter()
        self._by_pool: dict[str, Counter[str]] = {pid: Counter() for pid in _POOLS}

    def observe(self, header: dict[str, Any], logs: list[dict[str, Any]]) -> None:
        grouped = _scan(header, logs)
        height = _quantity(header, "number")
        if height <= self._last_height:
            raise ValueError("repeated or out-of-order route activity block")

        # Publish counts only after decoding the entire block successfully.
        totals: Counter[str] = Counter(blocks_scanned=1)
        by_pool: dict[str, Counter[str]] = {pid: Counter() for pid in _POOLS}
        for events in grouped.values():
            swaps = 0
            touched: set[str] = set()
            ek = v4 = 0
            for i, event in enumerate(events):
                swap = _swap(event, i)
                if swap is None:
                    continue
                swaps += 1
                leg = _leg(swap)
                if leg is None:
                    continue
                pid, delta0, delta1 = leg
                forward, reverse = _directions(pid)
                direction = "unknown_direction"
                if delta0 > 0 > delta1:
                    direction = forward
                elif delta0 < 0 < delta1:
                    direction = reverse
                counts = by_pool[pid]
                counts["swaps"] += 1
                counts[direction] += 1
                totals["related_swaps"] += 1
                touched.add(pid)
                # Both legs are positive in the ETH -> wstETH -> rETH direction.
                if pid == _EK:
                    ek = -delta1 if direction != "unknown_direction" else 0
                else:
                    v4 = delta0 if direction != "unknown_direction" else 0
            if not touched:
                continue
            totals["related_transactions"] += 1
            for pid in touched:
                by_pool[pid]["transactions"] += 1
            if _EK not in touched or len(touched) == 1:
                continue
            totals["same_tx_both_legs"] += 1
            # Exact-output callbacks may emit the second leg first.
            if swaps != 2:
                totals["additional_manager_swaps"] += 1
            elif ek * v4 <= 0:
                totals["incompatible_direction"] += 1
            elif ek != v4:
                totals["wsteth_amount_mismatch"] += 1
            else:
                totals["eth_to_reth" if ek > 0 else "reth_to_eth"] += 1
        totals["blocks_with_related_swaps"] = int(bool(totals["related_swaps"]))
        self._totals.update(totals)
        for pid, counts in by_pool.items():
            self._by_pool[pid].update(counts)
        self._last_height = height

    def summary(self) -> dict[str, Any]:
        totals = self._totals
        return {
            "schema": "oasis.reth-route-activity.v1",
            "scope": "known_wsteth_manager_events_only",
            "blocks_scanned": totals["blocks_scanned"],
            "blocks_with_related_swaps": totals["blocks_with_related_swaps"],
            "related_swaps": totals["related_swaps"],
            "related_transactions": totals["related_transactions"],
            "by_pool": {
                pid: {
                    "venue": "ekubo" if pid == _EK else "univ4",
                    "swaps": counts["swaps"],
                    "transactions": counts["transactions"],
                    "unknown_direction": counts["unknown_direction"],
                    **{key: counts[key] for key in _directions(pid)},
                }
                for pid, counts in self._by_pool.items()
            },
            "same_tx_both_legs": totals["same_tx_both_legs"],
            "two_hop_candidates": totals["eth_to_reth"] + totals["reth_to_eth"],
            "candidates_by_direction": {key: totals[key] for key in ("eth_to_reth", "reth_to_eth")},
            "excluded_same_tx": {key: totals[key] for key in _EXCLUSIONS},
            "settlement_verified": False,
            "requests_used": 0,
            "counts_toward_5bps_gate": False,
            "acceptance_evaluated": False,
            "promotion_evaluated": False,
            "execution_eligible": False,
            "release_permitted": False,
        }
