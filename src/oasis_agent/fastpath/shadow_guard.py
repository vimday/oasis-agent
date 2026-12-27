"""A shared circuit breaker for observation-only experiments."""

import re
from dataclasses import dataclass
from typing import Literal

RECOVERY_REQUIRED = 3
GuardStatus = Literal["active", "halted", "recovering", "locked", "stopped"]


@dataclass(frozen=True, slots=True)
class GuardState:
    status: GuardStatus = "active"
    reasons: tuple[str, ...] = ()
    healthy_streak: int = 0

    def __post_init__(self) -> None:
        if self.status not in ("active", "halted", "recovering", "locked", "stopped"):
            raise ValueError("invalid guard status")
        if (
            type(self.reasons) is not tuple
            or len(self.reasons) > 32
            or any(
                not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
                for code in self.reasons
            )
            or len(set(self.reasons)) != len(self.reasons)
            or (self.status == "active") != (not self.reasons)
        ):
            raise ValueError("invalid guard reasons")
        if (
            (self.status == "stopped" and self.reasons != ("operator_stop",))
            or ("operator_stop" in self.reasons and self.status != "stopped")
            or ("integrity_failure" in self.reasons and self.status != "locked")
        ):
            raise ValueError("terminal guard reason requires a latch")
        if (
            type(self.healthy_streak) is not int
            or not 0 <= self.healthy_streak < RECOVERY_REQUIRED
            or (self.status == "recovering") != (self.healthy_streak > 0)
        ):
            raise ValueError("invalid guard recovery streak")

    @property
    def allows_shadow(self) -> bool:
        return self.status == "active"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "healthy_streak": self.healthy_streak,
            "recovery_required": RECOVERY_REQUIRED,
        }


def advance_guard(
    state: GuardState,
    *,
    faults: tuple[str, ...],
    healthy: bool,
    hard: bool = False,
    stop: bool = False,
) -> GuardState:
    """Process one distinct observation. Recovery takes effect on the *next* one."""
    if type(faults) is not tuple or any(type(v) is not bool for v in (healthy, hard, stop)):
        raise ValueError("invalid guard inputs")
    if state.status in ("locked", "stopped"):
        return state
    if stop:
        return GuardState("stopped", ("operator_stop",))
    if hard:
        return GuardState("locked", faults or ("integrity_failure",))
    if faults:
        return GuardState("halted", faults)
    if state.allows_shadow:
        return state
    if not healthy:
        return GuardState("halted", state.reasons)
    streak = state.healthy_streak + 1
    if streak == RECOVERY_REQUIRED:
        return GuardState()
    return GuardState("recovering", state.reasons, streak)
