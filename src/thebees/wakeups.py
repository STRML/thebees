"""Count how often each seat would be woken by a room's posts, with a seat's turn absorbing mail that lands during it.

A wake starts a turn. Mail within COALESCE_MS of the wake joins it (the worker's coalesce_seconds default). Mail that
should wake a seat while it is busy waits for the turn to end and starts one more wake, however many posts piled up. A turn ends at the seat's first post after the wake, or after DEFAULT_TURN_MS when
the seat does not post within MAX_TURN_MS. Held posts (cc, fyi, ack) never start a wake; they ride along with the next
one, and a held post with no later wake is counted as never handed over.
"""
from dataclasses import dataclass, field
from datetime import datetime

from thebees import store

DEFAULT_TURN_MS = 120_000
MAX_TURN_MS = 30 * 60_000
COALESCE_MS = 3_000


@dataclass
class Seat:
    agent: str
    groups: tuple = ()
    joined_ms: int = 0
    retired_ms: int | None = None
    blind: bool = False


@dataclass
class SeatCount:
    deliveries: int = 0
    wakes: int = 0
    held: int = 0
    never_handed: int = 0
    max_hold_ms: int = 0
    posts: int = 0
    bytes: int = 0
    acks: int = 0
    held_ids: list = field(default_factory=list)


def ms(post):
    return store.ms_of(post["id"])


def _turn_end(own_times, start):
    later = [t for t in own_times if t >= start]
    if later and later[0] - start <= MAX_TURN_MS:
        return later[0]
    return start + DEFAULT_TURN_MS


def count_seat(posts, seat, wake_kinds=()):
    """One seat's deliveries, wakes and held posts over `posts` (oldest first)."""
    count = SeatCount()
    own_times = [ms(p) for p in posts if p["from"] == seat.agent]
    busy_until = None
    absorb_until = None
    pending = False
    held = []

    def wake(at):
        nonlocal busy_until, absorb_until, held
        count.wakes += 1
        absorb_until = at + COALESCE_MS
        for post in held:
            count.max_hold_ms = max(count.max_hold_ms, at - ms(post))
        held = []
        busy_until = _turn_end(own_times, at)

    for post in posts:
        t = ms(post)
        if pending and busy_until is not None and busy_until <= t:
            pending = False
            wake(busy_until)
        if post["from"] == seat.agent:
            count.posts += 1
            count.bytes += len(post["body"].encode("utf-8"))
            count.acks += store.looks_like_ack(post["body"])
            continue
        if t < seat.joined_ms or (seat.retired_ms is not None and t > seat.retired_ms):
            continue
        if not store.deliverable(post, seat.agent, groups=seat.groups, blind=seat.blind):
            continue
        count.deliveries += 1
        if not store.wakes(post, seat.agent, seat.groups, wake_kinds):
            count.held += 1
            held.append(post)
            continue
        if absorb_until is not None and t <= absorb_until:
            continue
        if busy_until is not None and t < busy_until:
            pending = True
            continue
        wake(t)
    if pending:
        wake(busy_until)
    count.never_handed = len(held)
    count.held_ids = [p["id"] for p in held]
    return count


def _iso_ms(value):
    if not value or not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def seats_from_roster(roster):
    """Seats from `thebees roster --json` entries, each counted only between joining and retiring."""
    return [
        Seat(
            agent=m["agent"], groups=tuple(m.get("groups") or ()), joined_ms=_iso_ms(m.get("joined")) or 0,
            retired_ms=_iso_ms(m.get("state_at")) if m.get("state") == "retired" else None,
        )
        for m in roster
    ]


def count_room(posts, seats, wake_kinds=()):
    return {seat.agent: count_seat(posts, seat, wake_kinds) for seat in seats}
