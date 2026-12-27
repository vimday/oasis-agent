"""Evidence for an observation-only rETH breaker, independent of the booked ledger."""

import re
from dataclasses import dataclass
from typing import Any

from oasis_agent.fastpath.shadow_guard import RECOVERY_REQUIRED, GuardState, advance_guard

SAFETY_V2 = "reth_burn_safety_v2"
CANDIDATE_FAULTS = frozenset(
    {
        "no_positive_ev",
        "insufficient_dex_depth",
        "inventory_profit_below_minimum",
        "inventory_bribe_share_exceeded",
    }
)
_REBALANCE_FAULTS = frozenset({"unrebalanced_fill_limit", "rebalance_profit_below_minimum"})
_CAPACITY_FAULTS = _REBALANCE_FAULTS | {"collateral_depleted", "insufficient_collateral"}
_EVIDENCE = ("none", "inventory", "probe", "rebalance")


def _maintenance_only(reasons: tuple[str, ...]) -> bool:
    return bool(_REBALANCE_FAULTS.intersection(reasons)) and set(reasons) <= _CAPACITY_FAULTS


def checked_amount(raw: object, *, signed: bool = False) -> int:
    if (
        not isinstance(raw, str)
        or not re.fullmatch(r"0|-?[1-9][0-9]{0,77}", raw)
        or (not signed and raw.startswith("-"))
        or abs(int(raw)) >= 1 << 256
    ):
        raise ValueError("invalid rETH base units")
    return int(raw)


@dataclass(frozen=True, slots=True)
class InventoryProbe:
    """A preselected size, priced against N-1. No actual or proposed fill is posted."""

    status: str = "unavailable"
    size: int | None = None
    ev: int | None = None
    net: int | None = None

    @classmethod
    def read(cls, row: dict[str, Any]) -> InventoryProbe:
        status = row["probe_status"]
        size, ev, net = (row[k] for k in ("probe_reth_wei", "probe_ev_wei", "probe_net_wei"))
        if status == "unavailable" and size is ev is net is None:
            return cls()
        amount = checked_amount(size)
        if amount <= 0:
            raise ValueError("invalid probe size")
        if status == "insufficient_capacity" and ev is net is None:
            return cls(status, amount)
        if status in ("verified", "unprofitable"):
            expected = checked_amount(ev, signed=True)
            profit = checked_amount(net, signed=True)
            if status == "unprofitable" or 0 < expected <= profit:
                return cls(status, amount, expected, profit)
        raise ValueError("invalid inventory probe")

    def to_dict(self) -> dict[str, object]:
        return {
            "probe_status": self.status,
            "probe_reth_wei": None if self.size is None else str(self.size),
            "probe_ev_wei": None if self.ev is None else str(self.ev),
            "probe_net_wei": None if self.net is None else str(self.net),
        }


@dataclass(frozen=True, slots=True)
class Recovery:
    action: str = "unobserved"
    evidence: str = "none"
    candidate_reasons: tuple[str, ...] = ()
    candidate_rejections: int = 0
    confirmed_halts: int = 0
    recoveries: int = 0
    probe: InventoryProbe = InventoryProbe()

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "evidence": self.evidence,
            "candidate_reasons": list(self.candidate_reasons),
            "candidate_rejections": self.candidate_rejections,
            "confirmed_halts": self.confirmed_halts,
            "recoveries": self.recoveries,
            **self.probe.to_dict(),
        }

    @classmethod
    def read(cls, raw: object) -> Recovery:
        if not isinstance(raw, dict) or raw.keys() != cls().to_dict().keys():
            raise ValueError("invalid recovery schema")
        reasons = raw["candidate_reasons"]
        if (
            not isinstance(reasons, list)
            or not all(isinstance(reason, str) and reason in CANDIDATE_FAULTS for reason in reasons)
            or len(reasons) != len(set(reasons))
            or raw["evidence"] not in _EVIDENCE
            or not isinstance(raw["action"], str)
        ):
            raise ValueError("invalid recovery evidence")
        counts = [raw[k] for k in ("candidate_rejections", "confirmed_halts", "recoveries")]
        if any(type(n) is not int or not 0 <= n < 2**53 for n in counts):
            raise ValueError("invalid recovery counts")
        return cls(
            raw["action"],
            raw["evidence"],
            tuple(reasons),
            counts[0],
            counts[1],
            counts[2],
            InventoryProbe.read(raw),
        )

    def check(self, state: GuardState, blocks: int, blocked: int) -> None:
        outstanding = self.confirmed_halts - self.recoveries
        required = (
            self.candidate_rejections
            + self.confirmed_halts
            + RECOVERY_REQUIRED * self.recoveries
            + state.healthy_streak
        )
        terminal = state.status in ("locked", "stopped")
        held = state.status in ("halted", "recovering")
        rejected = self.action == "candidate_rejected"
        if (
            outstanding not in (0, 1)
            or (not terminal and outstanding != int(held))
            or required > blocked
            or (not state.allows_shadow and self.action != state.status)
            or (
                state.allows_shadow
                and self.action not in ("unobserved", "admitted", "restored", "candidate_rejected")
            )
            or (state.allows_shadow and (not blocks) != (self.action == "unobserved"))
            or (self.action == "unobserved" and self != Recovery())
            or (self.action == "admitted" and blocks == blocked)
            or (self.action == "restored" and not self.recoveries)
            or rejected != bool(self.candidate_reasons)
            or (rejected and (not self.candidate_rejections or self.probe.status != "verified"))
            or (self.evidence == "probe" and self.probe.status != "verified")
            or (terminal and self.probe != InventoryProbe())
            or (
                self.evidence != "none"
                and self.action not in ("restored", "recovering", "admitted")
            )
            or (self.evidence == "none" and self.action in ("restored", "recovering"))
            or (self.evidence == "rebalance" and held and not _maintenance_only(state.reasons))
        ):
            raise ValueError("inconsistent rETH recovery")


def recovery_step(
    guard: GuardState,
    previous: Recovery | None,
    *,
    faults: tuple[str, ...],
    evidence: str,
    probe: InventoryProbe,
    hard: bool,
    stop: bool,
) -> tuple[GuardState, Recovery]:
    """Allow one isolated miss, never two successive misses or any balance mutation on a miss."""
    if evidence not in _EVIDENCE or (evidence != "none" and (faults or hard or stop)):
        raise ValueError("invalid recovery classification")
    if hard or stop:
        probe = InventoryProbe()
    # A v1 probation has no proof kind. Its pending halt survives but cannot supply a v2 sample.
    prior = previous or Recovery(confirmed_halts=int(not guard.allows_shadow))
    rejected = (
        guard.allows_shadow
        and not hard
        and not stop
        and bool(faults)
        and set(faults) <= CANDIDATE_FAULTS
        and probe.status == "verified"
        and prior.action != "candidate_rejected"
    )
    if not guard.allows_shadow:
        if evidence == "rebalance" and not _maintenance_only(guard.reasons):
            evidence = "none"
        if "probe_unprofitable" in guard.reasons and probe.status != "verified":
            evidence = "none"
        if guard.healthy_streak and evidence != prior.evidence:
            guard = GuardState("halted", guard.reasons)
        # A subsequent fault must not erase the cause that still needs proof.
        if faults and not hard and not stop:
            faults = tuple(dict.fromkeys((*guard.reasons, *faults)))
    after = advance_guard(
        guard, faults=() if rejected else faults, healthy=evidence != "none", hard=hard, stop=stop
    )
    restored = not guard.allows_shadow and after.allows_shadow
    action = str(after.status)
    if after.allows_shadow:
        action = "restored" if restored else "candidate_rejected" if rejected else "admitted"
    return after, Recovery(
        action,
        evidence,
        faults if rejected else (),
        prior.candidate_rejections + int(rejected),
        prior.confirmed_halts + int(guard.allows_shadow and after.status == "halted"),
        prior.recoveries + int(restored),
        probe,
    )
