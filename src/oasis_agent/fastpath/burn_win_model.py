"""Pure-integer empirical win-probability model and expected-value decision for rETH burns.

Fits, from a validated ``oasis.reth-burn-panel.v1`` panel, the share of rETH ``TokensBurned``
events captured by each structural burner class (inventory-like, atomic-like, unknown, and the
derived non-inventory union) per (burn-size bucket x baseFee band) cell, and combines it with
:func:`evaluate_inventory_vs_atomic_regime` into an expected-value decision::

    EV = P(win) * net - (1 - P(win)) * revert_cost - opportunity_cost

Modelling assumptions (all explicit, none verified as causal):

- A "trial" is one observed burn with a known baseFee; a class "wins" the trial when the burner
  of that burn is classified (by :func:`classify_burners`) into that class. Burns without a
  baseFee are excluded from every level and reported separately.
- The class share is used as a *proxy* for the win probability of a new entrant with the same
  cost structure. It is an observed competitor share, not a measured win rate of our own bids,
  and the non-inventory share pools many independent atomic bots.
- Probabilities are integer parts-per-million (``0..1_000_000``). The point estimate is a
  Beta-smoothed floor ``(wins * 1e6 + prior_wins_ppm * prior_strength) // (trials +
  prior_strength)``. Bounds are the 95% Wilson score interval (z = 1.96) on the raw counts,
  rounded outward (floor lower, ceil upper, ``math.isqrt`` with ceiling) and widened if needed
  so that ``lower <= point <= upper``.
- Hierarchical fallback: the (size x baseFee) cell is used when it has at least ``min_trials``
  trials, else the size-bucket marginal, else the global rate, else the prior only. The level
  used is always reported, and a prior-only probability never admits a candidate.

Gains are floored and costs are ceiled. Zero network, key, signing, or broadcast authority:
every decision carries ``execution_eligible = False``.
"""

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from oasis_agent.fastpath.burn_bribe_model import (
    BribeModel,
    BribeQuantile,
    estimate_required_builder_payment_wei,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    SIZE_BUCKET_LABELS,
    BurnerClass,
    BurnPanel,
    assign_base_fee_band,
    assign_size_bucket,
    classify_burners,
)
from oasis_agent.fastpath.inventory_regime import (
    BPS_SCALE,
    WAD,
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RegimeDecision,
    RethBurnOpportunity,
    evaluate_inventory_vs_atomic_regime,
)

WIN_PPM_SCALE: Final[int] = 1_000_000
ALL_LABEL: Final[str] = "all"
BRIBE_SOURCE_STATIC: Final[str] = "static_share"
BRIBE_SOURCE_EMPIRICAL: Final[str] = "empirical_traces"

# Wilson score constants for z = 1.96: z^2 = 38416 / 10_000.
_Z_SQUARED_NUM: Final[int] = 38_416
_Z_SQUARED_DEN: Final[int] = 10_000
# With A = 10_000*w + 19_208 and D = 10_000*n + 38_416, the interval is (A -/+ B) / D where
# B = 98 * sqrt(X / n) and X = 40_000 * w * (n - w) + 38_416 * n.
_WILSON_CENTER_OFFSET: Final[int] = _Z_SQUARED_NUM // 2
_WILSON_HALF_COEFF: Final[int] = 98
_WILSON_SQRT_SCALE: Final[int] = WIN_PPM_SCALE * WIN_PPM_SCALE


class WinClass(StrEnum):
    """Burner class whose share is modelled; ``NON_INVENTORY`` = atomic-like plus unknown."""

    INVENTORY_LIKE = "inventory_like"
    ATOMIC_LIKE = "atomic_like"
    UNKNOWN = "unknown"
    NON_INVENTORY = "non_inventory"


class WinLevel(StrEnum):
    """Hierarchy level that supplied a probability estimate."""

    CELL = "cell"
    SIZE_BUCKET = "size_bucket"
    GLOBAL = "global"
    PRIOR = "prior"
    NOT_EVALUATED = "not_evaluated"


def _check_int(value: object, name: str, *, low: int = 0, high: int | None = None) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if value < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}")
    return value


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _ceil_isqrt(value: int) -> int:
    root = math.isqrt(value)
    return root if root * root == value else root + 1


def _coerce_class(cls: object) -> WinClass:
    if isinstance(cls, WinClass):
        return cls
    if isinstance(cls, BurnerClass):
        return WinClass(cls.value)
    raise TypeError("cls must be a WinClass or BurnerClass")


def _coerce_bribe_quantile(value: BribeQuantile | str) -> BribeQuantile:
    if isinstance(value, BribeQuantile):
        return value
    if isinstance(value, str):
        try:
            return BribeQuantile(value)
        except ValueError as exc:
            raise ValueError(f"invalid bribe_quantile {value!r}; expected p25/p50/p75/p90") from exc
    raise TypeError("bribe_quantile must be a BribeQuantile or string")


@dataclass(frozen=True, slots=True)
class WinCell:
    """Win count of one burner class within one (size bucket x baseFee band) segment.

    ``size_bucket`` and ``base_fee_band`` are labels from ``burn_competition``; marginal
    levels use ``"all"`` for the aggregated dimension.
    """

    size_bucket: str
    base_fee_band: str
    burner_class: WinClass
    wins: int
    trials: int

    def __post_init__(self) -> None:
        if not isinstance(self.size_bucket, str) or not isinstance(self.base_fee_band, str):
            raise TypeError("size_bucket and base_fee_band must be strings")
        if not isinstance(self.burner_class, WinClass):
            raise TypeError("burner_class must be a WinClass")
        trials = _check_int(self.trials, "trials")
        _check_int(self.wins, "wins", high=trials)


def smoothed_win_ppm(wins: int, trials: int, *, prior_wins_ppm: int, prior_strength: int) -> int:
    """Return the floored Beta-smoothed win probability in ppm."""
    n = _check_int(trials, "trials")
    w = _check_int(wins, "wins", high=n)
    prior = _check_int(prior_wins_ppm, "prior_wins_ppm", high=WIN_PPM_SCALE)
    strength = _check_int(prior_strength, "prior_strength")
    denominator = n + strength
    if denominator == 0:
        return prior
    return (w * WIN_PPM_SCALE + prior * strength) // denominator


def wilson_bounds_ppm(wins: int, trials: int) -> tuple[int, int]:
    """Return the outward-rounded 95% Wilson score interval ``(lower, upper)`` in ppm.

    For ``trials == 0`` the interval is the uninformative ``(0, 1_000_000)``.
    """
    n = _check_int(trials, "trials")
    w = _check_int(wins, "wins", high=n)
    if n == 0:
        return 0, WIN_PPM_SCALE
    x = 40_000 * w * (n - w) + _Z_SQUARED_NUM * n
    # ceil(1e6 * sqrt(X / n)), so the half-width B is never understated.
    root = _ceil_isqrt(_ceil_div(_WILSON_SQRT_SCALE * x, n))
    center_num = WIN_PPM_SCALE * (_Z_SQUARED_DEN * w + _WILSON_CENTER_OFFSET)
    half_num = _WILSON_HALF_COEFF * root
    denominator = _Z_SQUARED_DEN * n + _Z_SQUARED_NUM
    lower = max(0, (center_num - half_num) // denominator)
    upper = min(WIN_PPM_SCALE, _ceil_div(center_num + half_num, denominator))
    return lower, upper


@dataclass(frozen=True, slots=True)
class BurnWinModel:
    """Fitted hierarchical class-share model (immutable, integer-only)."""

    panel_sha256: str
    prior_wins_ppm: int
    prior_strength: int
    min_trials: int
    burns_used: int
    burns_missing_base_fee: int
    cells: tuple[WinCell, ...]
    size_marginals: tuple[WinCell, ...]
    global_cells: tuple[WinCell, ...]

    def estimate(self, cell: WinCell) -> tuple[int, int, int]:
        """Return ``(point_ppm, lower_ppm, upper_ppm)`` with ``lower <= point <= upper``."""
        if not isinstance(cell, WinCell):
            raise TypeError("cell must be a WinCell")
        point = smoothed_win_ppm(
            cell.wins,
            cell.trials,
            prior_wins_ppm=self.prior_wins_ppm,
            prior_strength=self.prior_strength,
        )
        lower, upper = wilson_bounds_ppm(cell.wins, cell.trials)
        return point, min(lower, point), max(upper, point)

    def _find(self, cells: tuple[WinCell, ...], size: str, band: str, cls: WinClass) -> WinCell:
        for cell in cells:
            if cell.size_bucket == size and cell.base_fee_band == band and cell.burner_class == cls:
                return cell
        raise ValueError(f"win model has no cell for ({size}, {band}, {cls.value})")

    def win_probability_ppm(
        self, size_wei: int, base_fee_wei: int, cls: WinClass | BurnerClass
    ) -> tuple[int, int, int, WinLevel]:
        """Return ``(point_ppm, lower_ppm, upper_ppm, level)`` for a burn size and baseFee."""
        size = SIZE_BUCKET_LABELS[assign_size_bucket(_check_int(size_wei, "size_wei"))]
        band = BASE_FEE_BAND_LABELS[assign_base_fee_band(_check_int(base_fee_wei, "base_fee_wei"))]
        win_class = _coerce_class(cls)
        for level, cells, size_key, band_key in (
            (WinLevel.CELL, self.cells, size, band),
            (WinLevel.SIZE_BUCKET, self.size_marginals, size, ALL_LABEL),
            (WinLevel.GLOBAL, self.global_cells, ALL_LABEL, ALL_LABEL),
        ):
            cell = self._find(cells, size_key, band_key, win_class)
            if cell.trials >= self.min_trials:
                return (*self.estimate(cell), level)
        return self.prior_wins_ppm, 0, WIN_PPM_SCALE, WinLevel.PRIOR


def _class_cells(size: str, band: str, counts: Counter[BurnerClass], trials: int) -> list[WinCell]:
    inventory = counts[BurnerClass.INVENTORY_LIKE]
    wins_by_class = {
        WinClass.INVENTORY_LIKE: inventory,
        WinClass.ATOMIC_LIKE: counts[BurnerClass.ATOMIC_LIKE],
        WinClass.UNKNOWN: counts[BurnerClass.UNKNOWN],
        WinClass.NON_INVENTORY: trials - inventory,
    }
    return [
        WinCell(size_bucket=size, base_fee_band=band, burner_class=cls, wins=wins, trials=trials)
        for cls, wins in wins_by_class.items()
    ]


def fit_win_model(
    panel: BurnPanel,
    *,
    prior_wins_ppm: int = 500_000,
    prior_strength: int = 2,
    min_trials: int = 1,
) -> BurnWinModel:
    """Fit per-cell, per-size-bucket, and global class shares from a validated panel.

    Raises ``ValueError`` when no burn carries a baseFee (nothing to fit; fail closed).
    """
    if not isinstance(panel, BurnPanel):
        raise TypeError("panel must be a BurnPanel")
    _check_int(prior_wins_ppm, "prior_wins_ppm", high=WIN_PPM_SCALE)
    _check_int(prior_strength, "prior_strength")
    _check_int(min_trials, "min_trials", low=1)

    classes = classify_burners(panel)
    cell_counts: dict[tuple[int, int], Counter[BurnerClass]] = {}
    size_counts: dict[int, Counter[BurnerClass]] = {}
    global_counts: Counter[BurnerClass] = Counter()
    missing = 0
    for burn in panel.burns:
        if burn.base_fee_wei is None:
            missing += 1
            continue
        size_index = assign_size_bucket(burn.reth_wei)
        band_index = assign_base_fee_band(burn.base_fee_wei)
        cls = classes[burn.burner]
        cell_counts.setdefault((size_index, band_index), Counter())[cls] += 1
        size_counts.setdefault(size_index, Counter())[cls] += 1
        global_counts[cls] += 1

    used = sum(global_counts.values())
    if used == 0:
        raise ValueError("panel has no burns with a known base fee; cannot fit win model")

    cells: list[WinCell] = []
    marginals: list[WinCell] = []
    for size_index, size_label in enumerate(SIZE_BUCKET_LABELS):
        for band_index, band_label in enumerate(BASE_FEE_BAND_LABELS):
            counts = cell_counts.get((size_index, band_index), Counter())
            cells.extend(_class_cells(size_label, band_label, counts, sum(counts.values())))
        counts = size_counts.get(size_index, Counter())
        marginals.extend(_class_cells(size_label, ALL_LABEL, counts, sum(counts.values())))
    return BurnWinModel(
        panel_sha256=panel.panel_sha256,
        prior_wins_ppm=prior_wins_ppm,
        prior_strength=prior_strength,
        min_trials=min_trials,
        burns_used=used,
        burns_missing_base_fee=missing,
        cells=tuple(cells),
        size_marginals=tuple(marginals),
        global_cells=tuple(_class_cells(ALL_LABEL, ALL_LABEL, global_counts, used)),
    )


def win_model_table(model: BurnWinModel) -> list[dict[str, Any]]:
    """Return JSON-safe rows for every cell, size marginal, and global class share."""
    if not isinstance(model, BurnWinModel):
        raise TypeError("model must be a BurnWinModel")
    rows: list[dict[str, Any]] = []
    for level, cells in (
        (WinLevel.CELL, model.cells),
        (WinLevel.SIZE_BUCKET, model.size_marginals),
        (WinLevel.GLOBAL, model.global_cells),
    ):
        for cell in cells:
            point, lower, upper = model.estimate(cell)
            rows.append(
                {
                    "level": level.value,
                    "size_bucket": cell.size_bucket,
                    "base_fee_band": cell.base_fee_band,
                    "class": cell.burner_class.value,
                    "wins": cell.wins,
                    "trials": cell.trials,
                    "win_ppm": point,
                    "lower_ppm": lower,
                    "upper_ppm": upper,
                    "sufficient": cell.trials >= model.min_trials,
                }
            )
    return rows


@dataclass(frozen=True, slots=True)
class ExpectedValueDecision:
    """EV-ranked regime decision. Wei values are signed ints; probabilities are ppm."""

    mode: ExecutionMode
    regime_mode: ExecutionMode
    inventory_ev_wei: int
    atomic_ev_wei: int
    inventory_net_wei: int
    atomic_net_wei: int
    inventory_win_ppm: int
    inventory_lower_ppm: int
    inventory_upper_ppm: int
    inventory_win_used_ppm: int
    inventory_win_level: WinLevel
    atomic_win_ppm: int
    atomic_lower_ppm: int
    atomic_upper_ppm: int
    atomic_win_level: WinLevel
    revert_cost_wei: int
    opportunity_cost_wei: int
    recommended_inventory_reth_wei: int
    recommended_atomic_reth_wei: int
    recommended_bribe_wei: int
    expected_net_profit_wei: int
    reasons: tuple[str, ...]
    regime: RegimeDecision
    bribe_source: str = BRIBE_SOURCE_STATIC
    empirical_inventory_bribe_wei: int | None = None
    empirical_atomic_bribe_wei: int | None = None
    execution_eligible: bool = False

    def __post_init__(self) -> None:
        if self.execution_eligible is not False:
            raise ValueError("ExpectedValueDecision is research-only; execution_eligible=False")
        if self.bribe_source not in (BRIBE_SOURCE_STATIC, BRIBE_SOURCE_EMPIRICAL):
            raise ValueError(
                f"bribe_source must be {BRIBE_SOURCE_STATIC!r} or {BRIBE_SOURCE_EMPIRICAL!r}"
            )
        if self.empirical_inventory_bribe_wei is not None:
            _check_int(self.empirical_inventory_bribe_wei, "empirical_inventory_bribe_wei")
        if self.empirical_atomic_bribe_wei is not None:
            _check_int(self.empirical_atomic_bribe_wei, "empirical_atomic_bribe_wei")


def _expected_value_wei(win_ppm: int, net_wei: int, revert_cost_wei: int, opp_cost: int) -> int:
    """``floor(p * net) - ceil((1 - p) * revert_cost) - opportunity_cost`` in wei."""
    gain = (win_ppm * net_wei) // WIN_PPM_SCALE
    loss = _ceil_div((WIN_PPM_SCALE - win_ppm) * revert_cost_wei, WIN_PPM_SCALE)
    return gain - loss - opp_cost


def _regime_nets(
    regime: RegimeDecision, opp: RethBurnOpportunity, policy: InventoryRiskPolicy
) -> tuple[int, int, int, int, int, int]:
    """Re-derive ``(atomic_surplus, atomic_net, atomic_bribe, inventory_surplus,
    inventory_net, inventory_bribe)``.

    Mirrors ``evaluate_inventory_vs_atomic_regime`` exactly: surplus is gross spread minus
    route gas (inventory also minus amortized rebalance cost plus signed carry); the bribe is
    the floored ``min(competitor_bribe_share_bps, max_bribe_share_bps)`` share of a positive
    surplus; net is surplus minus bribe. The hybrid net is the engine's inventory net.
    """
    share_bps = min(opp.competitor_bribe_share_bps, policy.max_bribe_share_bps)
    atomic_surplus = regime.gross_spread_wei - regime.atomic_gas_cost_wei
    inventory_surplus = (
        regime.gross_spread_wei
        - regime.inventory_gas_cost_wei
        - regime.amortized_rebal_cost_wei
        + regime.net_carry_and_risk_wei
    )
    atomic_bribe = (atomic_surplus * share_bps) // BPS_SCALE if atomic_surplus > 0 else 0
    inventory_bribe = (inventory_surplus * share_bps) // BPS_SCALE if inventory_surplus > 0 else 0
    return (
        atomic_surplus,
        atomic_surplus - atomic_bribe,
        atomic_bribe,
        inventory_surplus,
        inventory_surplus - inventory_bribe,
        inventory_bribe,
    )


def _reject(
    regime: RegimeDecision,
    reasons: list[str],
    *,
    revert_cost_wei: int,
    opportunity_cost_wei: int,
    inventory: tuple[int, int, int, int, WinLevel] = (0, 0, 0, 0, WinLevel.NOT_EVALUATED),
    atomic: tuple[int, int, int, WinLevel] = (0, 0, 0, WinLevel.NOT_EVALUATED),
    evs: tuple[int, int, int, int] = (0, 0, 0, 0),
    bribe_source: str = BRIBE_SOURCE_STATIC,
    empirical_inventory_bribe_wei: int | None = None,
    empirical_atomic_bribe_wei: int | None = None,
) -> ExpectedValueDecision:
    inv_ev, atm_ev, inv_net, atm_net = evs
    return ExpectedValueDecision(
        mode=ExecutionMode.REJECT,
        regime_mode=regime.mode,
        inventory_ev_wei=inv_ev,
        atomic_ev_wei=atm_ev,
        inventory_net_wei=inv_net,
        atomic_net_wei=atm_net,
        inventory_win_ppm=inventory[0],
        inventory_lower_ppm=inventory[1],
        inventory_upper_ppm=inventory[2],
        inventory_win_used_ppm=inventory[3],
        inventory_win_level=inventory[4],
        atomic_win_ppm=atomic[0],
        atomic_lower_ppm=atomic[1],
        atomic_upper_ppm=atomic[2],
        atomic_win_level=atomic[3],
        revert_cost_wei=revert_cost_wei,
        opportunity_cost_wei=opportunity_cost_wei,
        recommended_inventory_reth_wei=0,
        recommended_atomic_reth_wei=0,
        recommended_bribe_wei=0,
        expected_net_profit_wei=0,
        reasons=tuple(reasons),
        regime=regime,
        bribe_source=bribe_source,
        empirical_inventory_bribe_wei=empirical_inventory_bribe_wei,
        empirical_atomic_bribe_wei=empirical_atomic_bribe_wei,
    )


def decide_with_win_model(
    opp: RethBurnOpportunity,
    state: InventoryState,
    policy: InventoryRiskPolicy,
    model: BurnWinModel,
    *,
    gas_profile: GasProfile | None = None,
    revert_cost_wei: int = 0,
    opportunity_cost_wei: int = 0,
    use_lower_bound: bool = True,
    bribe_model: BribeModel | None = None,
    bribe_quantile: BribeQuantile | str = BribeQuantile.P50,
) -> ExpectedValueDecision:
    """Combine the regime engine with empirical win probabilities into an EV decision.

    - ``EV_inventory = p_inv * net_inventory - (1 - p_inv) * revert_cost - opportunity_cost``
      where ``p_inv`` is the inventory-like share (its Wilson lower bound when
      ``use_lower_bound``) and ``net_inventory`` is the post-bribe inventory net.
    - ``EV_atomic`` uses the non-inventory point share and the post-bribe atomic net.
    - When ``bribe_model`` is ``None`` (default), post-bribe nets come directly from the
      regime engine's static bribe share (``bribe_source = "static_share"``). When
      ``bribe_model`` is provided, required builder payments for ``inventory_like`` and
      ``atomic_like`` are looked up at ``(base_fee_band, eth_redeemed_wei)`` at
      ``bribe_quantile`` (``bribe_source = "empirical_traces"``): each leg pays its
      empirical required builder payment, retains the full remaining surplus when that
      payment is below the static share, and is rejected whenever the required payment
      exceeds the leg's pre-bribe surplus or ``policy.max_bribe_share_bps``.
    - Opportunity cost of held inventory is already inside the engine's carry term; the
      ``opportunity_cost_wei`` argument is any additional per-attempt cost applied to both.
    - A regime ``REJECT`` stays rejected. Inventory is a candidate only with usable inventory,
      no basis-stress breach, and ``net_inventory >= min_net_profit_wei`` (``light_inventory``
      when the burn fits, otherwise ``hybrid_split``). Atomic is a candidate only with positive
      surplus and ``net_atomic >= min_net_profit_wei``. Prior-only probabilities never admit.
    - A regime ``hybrid_split`` is preserved whenever ``EV_inventory > 0``. Otherwise the larger
      positive EV wins; ties go to ``pure_atomic`` (no inventory hold risk); both ``<= 0``
      rejects.
    """
    if not isinstance(model, BurnWinModel):
        raise TypeError("model must be a BurnWinModel")
    revert = _check_int(revert_cost_wei, "revert_cost_wei")
    opp_cost = _check_int(opportunity_cost_wei, "opportunity_cost_wei")
    if not isinstance(use_lower_bound, bool):
        raise TypeError("use_lower_bound must be a bool")
    if bribe_model is not None and not isinstance(bribe_model, BribeModel):
        raise TypeError("bribe_model must be a BribeModel or None")
    quantile = _coerce_bribe_quantile(bribe_quantile)
    bribe_source = BRIBE_SOURCE_EMPIRICAL if bribe_model is not None else BRIBE_SOURCE_STATIC

    regime = evaluate_inventory_vs_atomic_regime(opp, state, policy, gas_profile)
    if regime.mode is ExecutionMode.REJECT:
        return _reject(
            regime,
            [*regime.rejection_reasons, "regime_reject"],
            revert_cost_wei=revert,
            opportunity_cost_wei=opp_cost,
            bribe_source=bribe_source,
        )

    amount = opp.reth_burn_amount_wei
    inv_p, inv_lo, inv_hi, inv_level = model.win_probability_ppm(
        amount, opp.base_fee_wei, WinClass.INVENTORY_LIKE
    )
    atm_p, atm_lo, atm_hi, atm_level = model.win_probability_ppm(
        amount, opp.base_fee_wei, WinClass.NON_INVENTORY
    )
    inv_used = inv_lo if use_lower_bound else inv_p
    inventory = (inv_p, inv_lo, inv_hi, inv_used, inv_level)
    atomic = (atm_p, atm_lo, atm_hi, atm_level)

    (
        atomic_surplus,
        atomic_net,
        atomic_bribe,
        inventory_surplus,
        inventory_net,
        inventory_bribe,
    ) = _regime_nets(regime, opp, policy)
    expected_regime_net = atomic_net if regime.mode is ExecutionMode.PURE_ATOMIC else inventory_net
    if regime.expected_net_profit_wei != expected_regime_net:
        return _reject(
            regime,
            ["regime_net_mismatch"],
            inventory=inventory,
            atomic=atomic,
            revert_cost_wei=revert,
            opportunity_cost_wei=opp_cost,
            bribe_source=bribe_source,
        )

    emp_inv_bribe: int | None = None
    emp_atm_bribe: int | None = None
    if bribe_model is not None:
        base_fee_band = BASE_FEE_BAND_LABELS[assign_base_fee_band(opp.base_fee_wei)]
        eth_redeemed_wei = (amount * opp.protocol_exchange_rate_wad) // WAD
        emp_inv_bribe = estimate_required_builder_payment_wei(
            bribe_model,
            BurnerClass.INVENTORY_LIKE,
            base_fee_band,
            eth_redeemed_wei,
            quantile=quantile,
        )
        emp_atm_bribe = estimate_required_builder_payment_wei(
            bribe_model,
            BurnerClass.ATOMIC_LIKE,
            base_fee_band,
            eth_redeemed_wei,
            quantile=quantile,
        )
        inventory_bribe = emp_inv_bribe
        inventory_net = inventory_surplus - emp_inv_bribe
        atomic_bribe = emp_atm_bribe
        atomic_net = atomic_surplus - emp_atm_bribe

    inventory_ev = _expected_value_wei(inv_used, inventory_net, revert, opp_cost)
    atomic_ev = _expected_value_wei(atm_p, atomic_net, revert, opp_cost)
    evs = (inventory_ev, atomic_ev, inventory_net, atomic_net)

    usable = max(0, state.reth_balance_wei - policy.min_dust_sentinel_wei)
    spread_wad = opp.protocol_exchange_rate_wad - opp.secondary_dex_rate_wad
    spread_bps = (spread_wad * BPS_SCALE) // opp.protocol_exchange_rate_wad
    reasons: list[str] = []
    if usable == 0:
        reasons.append("inventory_unavailable")
    if spread_bps > policy.max_basis_stress_bps:
        reasons.append("inventory_basis_stress")
    if inventory_net < policy.min_net_profit_wei:
        reasons.append("inventory_below_min_net_profit")
    if emp_inv_bribe is not None:
        if inventory_surplus <= 0 or emp_inv_bribe > inventory_surplus:
            reasons.append("inventory_empirical_bribe_unprofitable")
        elif emp_inv_bribe > regime.inventory_max_bribe_wei:
            reasons.append("inventory_bribe_exceeds_max_share")
    if inv_level is WinLevel.PRIOR:
        reasons.append("inventory_win_prior_only")
    inventory_feasible = not reasons

    atomic_reasons: list[str] = []
    if atomic_surplus <= 0 or atomic_net < policy.min_net_profit_wei:
        atomic_reasons.append("atomic_below_min_net_profit")
    if emp_atm_bribe is not None:
        if atomic_surplus <= 0 or emp_atm_bribe > atomic_surplus:
            atomic_reasons.append("atomic_empirical_bribe_unprofitable")
        elif emp_atm_bribe > regime.atomic_max_bribe_wei:
            atomic_reasons.append("atomic_bribe_exceeds_max_share")
    if atm_level is WinLevel.PRIOR:
        atomic_reasons.append("atomic_win_prior_only")
    atomic_feasible = not atomic_reasons
    reasons.extend(atomic_reasons)

    inventory_mode = (
        ExecutionMode.LIGHT_INVENTORY if amount <= usable else ExecutionMode.HYBRID_SPLIT
    )
    inventory_ok = inventory_feasible and inventory_ev > 0
    atomic_ok = atomic_feasible and atomic_ev > 0
    if inventory_feasible and not inventory_ok:
        reasons.append("inventory_ev_non_positive")
    if atomic_feasible and not atomic_ok:
        reasons.append("atomic_ev_non_positive")

    if regime.mode is ExecutionMode.HYBRID_SPLIT and inventory_ok:
        mode = ExecutionMode.HYBRID_SPLIT
        reasons.append("regime_hybrid_preserved")
    elif inventory_ok and (not atomic_ok or inventory_ev > atomic_ev):
        mode = inventory_mode
        reasons.append("inventory_ev_selected")
    elif atomic_ok:
        mode = ExecutionMode.PURE_ATOMIC
        reasons.append("atomic_ev_selected")
    else:
        return _reject(
            regime,
            reasons,
            inventory=inventory,
            atomic=atomic,
            evs=evs,
            revert_cost_wei=revert,
            opportunity_cost_wei=opp_cost,
            bribe_source=bribe_source,
            empirical_inventory_bribe_wei=emp_inv_bribe,
            empirical_atomic_bribe_wei=emp_atm_bribe,
        )
    if mode is not regime.mode:
        reasons.append(f"regime_{regime.mode.value}_overridden")

    if mode is ExecutionMode.PURE_ATOMIC:
        sizes, bribe, net = (0, amount), atomic_bribe, atomic_net
    elif mode is ExecutionMode.LIGHT_INVENTORY:
        sizes, bribe, net = (amount, 0), inventory_bribe, inventory_net
    else:
        sizes, bribe, net = (usable, amount - usable), inventory_bribe, inventory_net
    return ExpectedValueDecision(
        mode=mode,
        regime_mode=regime.mode,
        inventory_ev_wei=inventory_ev,
        atomic_ev_wei=atomic_ev,
        inventory_net_wei=inventory_net,
        atomic_net_wei=atomic_net,
        inventory_win_ppm=inv_p,
        inventory_lower_ppm=inv_lo,
        inventory_upper_ppm=inv_hi,
        inventory_win_used_ppm=inv_used,
        inventory_win_level=inv_level,
        atomic_win_ppm=atm_p,
        atomic_lower_ppm=atm_lo,
        atomic_upper_ppm=atm_hi,
        atomic_win_level=atm_level,
        revert_cost_wei=revert,
        opportunity_cost_wei=opp_cost,
        recommended_inventory_reth_wei=sizes[0],
        recommended_atomic_reth_wei=sizes[1],
        recommended_bribe_wei=bribe,
        expected_net_profit_wei=net,
        reasons=tuple(reasons),
        regime=regime,
        bribe_source=bribe_source,
        empirical_inventory_bribe_wei=emp_inv_bribe,
        empirical_atomic_bribe_wei=emp_atm_bribe,
    )


def ev_decision_to_dict(decision: ExpectedValueDecision) -> dict[str, Any]:
    """Return a JSON-safe record; wei values are decimal strings, ppm values ints."""
    if not isinstance(decision, ExpectedValueDecision):
        raise TypeError("decision must be an ExpectedValueDecision")
    regime: Mapping[str, Any] = {
        "mode": decision.regime.mode.value,
        "gross_spread_wei": str(decision.regime.gross_spread_wei),
        "atomic_gas_cost_wei": str(decision.regime.atomic_gas_cost_wei),
        "inventory_gas_cost_wei": str(decision.regime.inventory_gas_cost_wei),
        "amortized_rebal_cost_wei": str(decision.regime.amortized_rebal_cost_wei),
        "net_carry_and_risk_wei": str(decision.regime.net_carry_and_risk_wei),
        "base_fee_flip_wei": str(decision.regime.base_fee_flip_wei),
        "expected_net_profit_wei": str(decision.regime.expected_net_profit_wei),
        "rejection_reasons": list(decision.regime.rejection_reasons),
    }
    return {
        "mode": decision.mode.value,
        "inventory_ev_wei": str(decision.inventory_ev_wei),
        "atomic_ev_wei": str(decision.atomic_ev_wei),
        "inventory_net_wei": str(decision.inventory_net_wei),
        "atomic_net_wei": str(decision.atomic_net_wei),
        "inventory_win_ppm": decision.inventory_win_ppm,
        "inventory_lower_ppm": decision.inventory_lower_ppm,
        "inventory_upper_ppm": decision.inventory_upper_ppm,
        "inventory_win_used_ppm": decision.inventory_win_used_ppm,
        "inventory_win_level": decision.inventory_win_level.value,
        "atomic_win_ppm": decision.atomic_win_ppm,
        "atomic_lower_ppm": decision.atomic_lower_ppm,
        "atomic_upper_ppm": decision.atomic_upper_ppm,
        "atomic_win_level": decision.atomic_win_level.value,
        "revert_cost_wei": str(decision.revert_cost_wei),
        "opportunity_cost_wei": str(decision.opportunity_cost_wei),
        "recommended_inventory_reth_wei": str(decision.recommended_inventory_reth_wei),
        "recommended_atomic_reth_wei": str(decision.recommended_atomic_reth_wei),
        "recommended_bribe_wei": str(decision.recommended_bribe_wei),
        "expected_net_profit_wei": str(decision.expected_net_profit_wei),
        "bribe_source": decision.bribe_source,
        "empirical_inventory_bribe_wei": (
            None
            if decision.empirical_inventory_bribe_wei is None
            else str(decision.empirical_inventory_bribe_wei)
        ),
        "empirical_atomic_bribe_wei": (
            None
            if decision.empirical_atomic_bribe_wei is None
            else str(decision.empirical_atomic_bribe_wei)
        ),
        "reasons": list(decision.reasons),
        "regime": dict(regime),
        "execution_eligible": False,
    }
