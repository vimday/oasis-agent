"""Integer-only Base Denim 200 ms PGA EV-optimal priority-fee bidder.

Grounded in Base strict priority-fee-per-gas ordering evidence
(`docs/verification/BASE_BID_ECONOMICS_20261129.md`), Flashbots #6120,
`arXiv:2610.03922`, and `arXiv:2506.01462`.

All monetary, gas, fee, and probability quantities are strict Python ``int``
values (never ``bool`` or ``float``). Profits are floored, costs are ceiled,
and third-party winner margins are never used as owner bid caps.

Zero signing, RPC, key, or broadcast authority (``execution_eligible = False``).
"""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

PPM_SCALE: Final[int] = 1_000_000
_WEI_PER_ETH: Final[int] = 10**18
_NO_POSITIVE_EV_CAP: Final = "no_positive_ev"

CapReason = Literal["none", "max_bid_share", "max_priority_fee", "no_positive_ev"]


def _check_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _check_positive_int(value: object, name: str) -> int:
    checked = _check_strict_int(value, name, non_negative=True)
    if checked <= 0:
        raise ValueError(f"{name} must be positive")
    return checked


def _check_ppm(value: object, name: str) -> int:
    checked = _check_strict_int(value, name, non_negative=True)
    if checked > PPM_SCALE:
        raise ValueError(f"{name} must be in 0..{PPM_SCALE}")
    return checked


def _check_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _parse_int_field(value: object, name: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError as exc:
            raise ValueError(f"{name} must be a base-10 integer string") from exc
    raise TypeError(f"{name} must be an int or base-10 integer string")


@dataclass(frozen=True, slots=True)
class PgaCompetitorPoint:
    """Empirical CDF point representing priority fee beaten at ``win_prob_ppm``."""

    priority_fee_wei: int
    win_prob_ppm: int

    def __post_init__(self) -> None:
        _check_strict_int(self.priority_fee_wei, "priority_fee_wei", non_negative=True)
        _check_ppm(self.win_prob_ppm, "win_prob_ppm")


@dataclass(frozen=True, slots=True)
class PgaBidPolicy:
    """Explicit owner-approved PGA bidding limits and revert-gas parameters."""

    max_bid_share_ppm: int
    max_priority_fee_wei: int
    min_priority_fee_wei: int = 1_000_000
    min_ev_usd_micros: int = 1
    early_abort_gas: int = 63_092
    deep_revert_gas: int = 374_448
    early_abort_guard_enabled: bool = True

    def __post_init__(self) -> None:
        _check_ppm(self.max_bid_share_ppm, "max_bid_share_ppm")
        min_fee = _check_strict_int(
            self.min_priority_fee_wei, "min_priority_fee_wei", non_negative=True
        )
        max_fee = _check_strict_int(
            self.max_priority_fee_wei, "max_priority_fee_wei", non_negative=True
        )
        if max_fee < min_fee:
            raise ValueError("max_priority_fee_wei must be >= min_priority_fee_wei")
        _check_strict_int(self.min_ev_usd_micros, "min_ev_usd_micros", non_negative=True)
        _check_strict_int(self.early_abort_gas, "early_abort_gas", non_negative=True)
        _check_strict_int(self.deep_revert_gas, "deep_revert_gas", non_negative=True)
        _check_bool(self.early_abort_guard_enabled, "early_abort_guard_enabled")


@dataclass(frozen=True, slots=True)
class PgaBidQuote:
    """Shadow-only EV-optimal Base PGA priority-fee quote."""

    optimal_priority_fee_wei: int
    expected_ev_usd_micros: int
    win_prob_ppm: int
    revert_prob_ppm: int
    win_net_usd_micros: int
    revert_cost_usd_micros: int
    bid_share_of_edge_ppm: int
    capped_by: CapReason
    guarded_ev_gain_usd_micros: int
    should_bid: bool
    execution_eligible: Literal[False] = False


def _empirical_win_prob_ppm(ladder: Sequence[PgaCompetitorPoint], bid_wei: int) -> int:
    best = 0
    for point in ladder:
        if bid_wei > point.priority_fee_wei and point.win_prob_ppm > best:
            best = point.win_prob_ppm
    return best


def _evaluate_bid(
    *,
    bid_wei: int,
    gross_edge_usd_micros: int,
    base_fee_per_gas_wei: int,
    l1_fee_wei: int,
    win_gas: int,
    eth_price_micro_usdc: int,
    survival_ppm: int,
    ladder: Sequence[PgaCompetitorPoint],
    policy: PgaBidPolicy,
    opportunity_cost_usd_micros: int,
    guard_enabled: bool,
) -> tuple[int, int, int, int, int]:
    """Return ``(ev, win_prob_ppm, eff_rev_ppm, win_net, revert_cost)``."""
    win_prob_ppm = _empirical_win_prob_ppm(ladder, bid_wei)
    total_win_fee_wei = win_gas * (base_fee_per_gas_wei + bid_wei) + l1_fee_wei
    win_fee_usd = _ceil_div(total_win_fee_wei * eth_price_micro_usdc, _WEI_PER_ETH)
    win_net = gross_edge_usd_micros - win_fee_usd

    revert_gas = policy.early_abort_gas if guard_enabled else policy.deep_revert_gas
    revert_fee_wei = revert_gas * (base_fee_per_gas_wei + bid_wei) + l1_fee_wei
    revert_cost = _ceil_div(revert_fee_wei * eth_price_micro_usdc, _WEI_PER_ETH)

    eff_win_ppm = (survival_ppm * win_prob_ppm) // PPM_SCALE
    eff_rev_ppm = PPM_SCALE - eff_win_ppm
    expected_win = (eff_win_ppm * win_net) // PPM_SCALE
    expected_revert = _ceil_div(eff_rev_ppm * revert_cost, PPM_SCALE)
    ev = expected_win - expected_revert - opportunity_cost_usd_micros
    return ev, win_prob_ppm, eff_rev_ppm, win_net, revert_cost


def _fail_closed_quote(
    *,
    win_net_usd_micros: int,
    capped_by: CapReason,
) -> PgaBidQuote:
    return PgaBidQuote(
        optimal_priority_fee_wei=0,
        expected_ev_usd_micros=0,
        win_prob_ppm=0,
        revert_prob_ppm=PPM_SCALE,
        win_net_usd_micros=win_net_usd_micros,
        revert_cost_usd_micros=0,
        bid_share_of_edge_ppm=0,
        capped_by=capped_by,
        guarded_ev_gain_usd_micros=0,
        should_bid=False,
    )


def select_optimal_pga_bid(
    *,
    gross_edge_usd_micros: int,
    base_fee_per_gas_wei: int,
    l1_fee_wei: int,
    win_gas: int,
    eth_price_micro_usdc: int,
    survival_ppm: int,
    ladder: Sequence[PgaCompetitorPoint],
    policy: PgaBidPolicy,
    opportunity_cost_usd_micros: int = 0,
) -> PgaBidQuote:
    """Select the exact integer EV-optimal priority fee per gas under owner caps."""
    gross_edge = _check_strict_int(gross_edge_usd_micros, "gross_edge_usd_micros")
    base_fee = _check_strict_int(base_fee_per_gas_wei, "base_fee_per_gas_wei", non_negative=True)
    l1_fee = _check_strict_int(l1_fee_wei, "l1_fee_wei", non_negative=True)
    gas = _check_positive_int(win_gas, "win_gas")
    eth_px = _check_positive_int(eth_price_micro_usdc, "eth_price_micro_usdc")
    survival = _check_ppm(survival_ppm, "survival_ppm")
    opp_cost = _check_strict_int(
        opportunity_cost_usd_micros, "opportunity_cost_usd_micros", non_negative=True
    )
    if not isinstance(policy, PgaBidPolicy):
        raise TypeError("policy must be a PgaBidPolicy")
    if isinstance(ladder, (str, bytes)):
        raise TypeError("ladder must be a sequence of PgaCompetitorPoint")
    for point in ladder:
        if not isinstance(point, PgaCompetitorPoint):
            raise TypeError("ladder entries must be PgaCompetitorPoint instances")

    pre_tip_fee_wei = gas * base_fee + l1_fee
    pre_tip_fee_usd = _ceil_div(pre_tip_fee_wei * eth_px, _WEI_PER_ETH)
    pre_tip_edge_usd = gross_edge - pre_tip_fee_usd

    if pre_tip_edge_usd <= 0 or survival == 0 or not ladder:
        return _fail_closed_quote(
            win_net_usd_micros=pre_tip_edge_usd,
            capped_by=_NO_POSITIVE_EV_CAP,
        )

    share_cap_tip_usd = (pre_tip_edge_usd * policy.max_bid_share_ppm) // PPM_SCALE
    share_cap_wei = (share_cap_tip_usd * _WEI_PER_ETH) // (gas * eth_px)
    effective_cap = min(policy.max_priority_fee_wei, share_cap_wei)

    if effective_cap < policy.min_priority_fee_wei:
        return _fail_closed_quote(
            win_net_usd_micros=pre_tip_edge_usd,
            capped_by="max_bid_share",
        )

    candidates = {policy.min_priority_fee_wei, effective_cap}
    for point in ladder:
        overbid = point.priority_fee_wei + 1
        if policy.min_priority_fee_wei <= overbid <= effective_cap:
            candidates.add(overbid)

    best_bid = policy.min_priority_fee_wei
    best_eval: tuple[int, int, int, int, int] | None = None
    for bid_wei in sorted(candidates):
        result = _evaluate_bid(
            bid_wei=bid_wei,
            gross_edge_usd_micros=gross_edge,
            base_fee_per_gas_wei=base_fee,
            l1_fee_wei=l1_fee,
            win_gas=gas,
            eth_price_micro_usdc=eth_px,
            survival_ppm=survival,
            ladder=ladder,
            policy=policy,
            opportunity_cost_usd_micros=opp_cost,
            guard_enabled=policy.early_abort_guard_enabled,
        )
        if best_eval is None or result[0] > best_eval[0]:
            best_bid = bid_wei
            best_eval = result

    if best_eval is None:
        return _fail_closed_quote(
            win_net_usd_micros=pre_tip_edge_usd,
            capped_by=_NO_POSITIVE_EV_CAP,
        )
    best_ev, best_win_prob, best_rev_prob, best_win_net, best_revert_cost = best_eval
    should_bid = best_ev >= policy.min_ev_usd_micros and best_win_net > 0

    ev_guarded = _evaluate_bid(
        bid_wei=best_bid,
        gross_edge_usd_micros=gross_edge,
        base_fee_per_gas_wei=base_fee,
        l1_fee_wei=l1_fee,
        win_gas=gas,
        eth_price_micro_usdc=eth_px,
        survival_ppm=survival,
        ladder=ladder,
        policy=policy,
        opportunity_cost_usd_micros=opp_cost,
        guard_enabled=True,
    )[0]
    ev_unguarded = _evaluate_bid(
        bid_wei=best_bid,
        gross_edge_usd_micros=gross_edge,
        base_fee_per_gas_wei=base_fee,
        l1_fee_wei=l1_fee,
        win_gas=gas,
        eth_price_micro_usdc=eth_px,
        survival_ppm=survival,
        ladder=ladder,
        policy=policy,
        opportunity_cost_usd_micros=opp_cost,
        guard_enabled=False,
    )[0]
    guarded_ev_gain = ev_guarded - ev_unguarded

    capped_by: CapReason
    if not should_bid:
        capped_by = _NO_POSITIVE_EV_CAP
    else:
        uncapped_improves = any(
            _evaluate_bid(
                bid_wei=point.priority_fee_wei + 1,
                gross_edge_usd_micros=gross_edge,
                base_fee_per_gas_wei=base_fee,
                l1_fee_wei=l1_fee,
                win_gas=gas,
                eth_price_micro_usdc=eth_px,
                survival_ppm=survival,
                ladder=ladder,
                policy=policy,
                opportunity_cost_usd_micros=opp_cost,
                guard_enabled=policy.early_abort_guard_enabled,
            )[0]
            > best_ev
            for point in ladder
            if point.priority_fee_wei + 1 > effective_cap
        )
        if uncapped_improves:
            capped_by = (
                "max_bid_share"
                if share_cap_wei <= policy.max_priority_fee_wei
                else "max_priority_fee"
            )
        else:
            capped_by = "none"

    tip_fee_usd = _ceil_div(gas * best_bid * eth_px, _WEI_PER_ETH)
    bid_share_ppm = (tip_fee_usd * PPM_SCALE) // pre_tip_edge_usd if best_bid > 0 else 0

    return PgaBidQuote(
        optimal_priority_fee_wei=best_bid,
        expected_ev_usd_micros=best_ev,
        win_prob_ppm=best_win_prob,
        revert_prob_ppm=best_rev_prob,
        win_net_usd_micros=best_win_net,
        revert_cost_usd_micros=best_revert_cost,
        bid_share_of_edge_ppm=bid_share_ppm,
        capped_by=capped_by,
        guarded_ev_gain_usd_micros=guarded_ev_gain,
        should_bid=should_bid,
    )


def calibrate_pga_ladder_from_w3000(child_fills_path: Path) -> tuple[PgaCompetitorPoint, ...]:
    """Build a sorted deduplicated integer CDF from clean arbitrage winners in w3000 fills."""
    raw_text = child_fills_path.read_text(encoding="utf-8")
    payload = json.loads(raw_text)
    if not isinstance(payload, Mapping):
        raise ValueError("child_fills summary must be a JSON object")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ValueError("child_fills summary rows must be a list")

    winner_fees: list[int] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("local_matches_onchain") is False:
            continue
        touched = row.get("touched")
        if not isinstance(touched, list) or not touched:
            continue
        first = touched[0]
        if not isinstance(first, Mapping) or first.get("status") != "0x1":
            continue
        h_gross = _parse_int_field(row.get("h_gross", 0), "h_gross")
        anchor_net = _parse_int_field(
            first.get("anchor_net_into_target_or_sender", 0),
            "anchor_net_into_target_or_sender",
        )
        if h_gross <= 0 or anchor_net <= 0 or abs(anchor_net - h_gross) * 10 > h_gross:
            continue
        priority_per_gas = _parse_int_field(first.get("priority_per_gas", 0), "priority_per_gas")
        if priority_per_gas >= 0:
            winner_fees.append(priority_per_gas)

    if not winner_fees:
        return ()

    counts = Counter(winner_fees)
    total = len(winner_fees)
    cumulative = 0
    points: list[PgaCompetitorPoint] = []
    for fee_wei in sorted(counts):
        cumulative += counts[fee_wei]
        win_prob_ppm = (cumulative * PPM_SCALE) // total
        points.append(PgaCompetitorPoint(priority_fee_wei=fee_wei, win_prob_ppm=win_prob_ppm))
    return tuple(points)


__all__ = [
    "PPM_SCALE",
    "CapReason",
    "PgaBidPolicy",
    "PgaBidQuote",
    "PgaCompetitorPoint",
    "calibrate_pga_ladder_from_w3000",
    "select_optimal_pga_bid",
]
