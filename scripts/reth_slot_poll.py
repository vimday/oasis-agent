"""Pace new Ethereum head observations without retrying failed requests."""

from collections.abc import Callable

SLOT_MS = 12_000


def parse_slot_poll(raw: object) -> dict[str, int | str]:
    if (
        type(raw) is not dict
        or raw.keys() != {"schema", "slot_ms", "offset_ms", "repeat_ms"}
        or raw["schema"] != "reth_slot_poll.v1"
        or any(type(raw[key]) is not int for key in ("slot_ms", "offset_ms", "repeat_ms"))
        or raw["slot_ms"] != SLOT_MS
        or not 0 <= raw["offset_ms"] <= SLOT_MS // 2
        or not 1 <= raw["repeat_ms"] <= SLOT_MS
    ):
        raise ValueError("invalid Ethereum slot polling policy")
    return dict(raw)


def slot_policy(offset_ms: int, interval_s: float) -> dict[str, int | str]:
    """Keep exact millisecond inputs in the sealed report and guard configuration."""
    if not 0 < interval_s <= 12 or round(interval_s * 1000) / 1000 != interval_s:
        raise ValueError("slot polling needs a positive whole-millisecond interval up to 12s")
    return parse_slot_poll(
        {
            "schema": "reth_slot_poll.v1",
            "slot_ms": SLOT_MS,
            "offset_ms": offset_ms,
            "repeat_ms": round(interval_s * 1000),
        }
    )


def wait_for_poll(
    deadline_ms: int,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
    stop_requested: Callable[[], bool],
) -> None:
    """Check STOP during the idle part of a slot. The caller checks again before I/O."""
    now = clock()
    if type(now) is not int or now < 0 or deadline_ms - now > SLOT_MS * 3 // 2:
        raise ValueError("unexpected slot clock or future head")
    while now < deadline_ms and not stop_requested():
        sleep(min(deadline_ms - now, 250) / 1000)
        after = clock()
        if type(after) is not int or after <= now:
            raise ValueError("stalled or regressed poll clock")
        now = after
