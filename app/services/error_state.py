"""What is going wrong RIGHT NOW in Backup Sentinel's own work, for the banner on every page.

An error state is something that stays wrong until somebody acts: a restore test whose source cannot be read,
emergency backup jobs that could not be moved (they will fire), a loop that fails on every pass. Whoever
detects one calls `report` on every pass it holds and `resolve` once it is over; the banner (templates/base.html,
through `app.web.common`) shows what is reported, for every role, and cannot be dismissed.

In memory: after a restart a state is back with the first pass that finds it (45 s to a minute). A state nobody
confirmed for STALE is dropped: the loop that reported it no longer runs that path, so its word is unknown.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

STALE = timedelta(hours=2)  # longer than the slowest reporter's interval (the hourly sync)

_lock = threading.Lock()
_states: dict[tuple, dict[str, Any]] = {}


def report(key: tuple, kind: str, href: str = "", **params: Any) -> None:
    """`key` names the state (one line of the banner), `kind` its words (`error_state.<kind>`), `params` what
    they name, `href` where it can be looked at. Reported again: the words follow, its start stays."""
    now = datetime.now(UTC)
    with _lock:
        since = _states[key]["since"] if key in _states else now
        _states[key] = {"kind": kind, "href": href, "params": params, "since": since, "seen": now}


def resolve(key: tuple) -> None:
    with _lock:
        _states.pop(key, None)


def replace(prefix: tuple, states: dict[tuple, tuple[str, str, dict[str, Any]]]) -> None:
    """All states whose key starts with `prefix` become exactly `states` ({key: (kind, href, params)})."""
    with _lock:
        gone = [k for k in _states if k[: len(prefix)] == prefix and k not in states]
    for key in gone:
        resolve(key)
    for key, (kind, href, params) in states.items():
        report(key, kind, href, **params)


def active(now: datetime | None = None) -> list[dict[str, Any]]:
    """The states to show, oldest first."""
    now = now or datetime.now(UTC)
    with _lock:
        for key in [k for k, s in _states.items() if now - s["seen"] > STALE]:
            del _states[key]
        return sorted(({"key": k, **s} for k, s in _states.items()), key=lambda s: (s["since"], str(s["key"])))


def reset() -> None:
    """Forget everything (tests)."""
    with _lock:
        _states.clear()


def short(exc: object, limit: int = 200) -> str:
    return " ".join(str(exc).split())[:limit]
