"""The release of a PBS, read once and kept: whether a verify may carry `read-threads`.

PBS takes `read-threads` on a verify from 4.1 on; an older one refuses the unknown parameter, and the verify
would not start at all. The version is read through the first registration that answers and kept in memory
(`KEEP_S`); an unreadable one is unknown, asked again after `RETRY_S`, and counts as "does not take it".
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Mapping
from typing import Any

from app.services.pbs import _pbs_get_payload

READ_THREADS_FROM = (4, 1)
KEEP_S = 3600.0
RETRY_S = 300.0
_TIMEOUT = 5.0

_lock = threading.Lock()
_kept: dict[str, tuple[float, tuple[int, int] | None]] = {}  # host -> (read at, release)


def _now() -> float:
    return time.monotonic()


def _get(conn: Mapping[str, Any], path: str) -> Any:
    return _pbs_get_payload(dict(conn), f"/api2/json{path}", retries=0, timeout=_TIMEOUT).get("data")


def clear() -> None:
    with _lock:
        _kept.clear()


def release(host: str, conns: list[Mapping[str, Any]]) -> tuple[int, int] | None:
    """(major, minor) of the PBS `host`, None while it cannot be read."""
    with _lock:
        hit = _kept.get(host)
    if hit is not None and _now() - hit[0] < (KEEP_S if hit[1] is not None else RETRY_S):
        return hit[1]
    found: tuple[int, int] | None = None
    for conn in conns:
        try:
            info = _get(conn, "/version")
        except Exception:  # the next registration may answer; unknown is a safe answer
            continue
        match = re.match(r"(\d+)\.(\d+)", str(info.get("version") or "")) if isinstance(info, dict) else None
        if match:
            found = (int(match.group(1)), int(match.group(2)))
            break
    with _lock:
        _kept[host] = (_now(), found)
    return found


def peek(host: str) -> tuple[int, int] | None:
    """The kept release (never asks the PBS): None when it has not been read."""
    with _lock:
        hit = _kept.get(host)
    return hit[1] if hit else None


def takes_read_threads(host: str, conns: list[Mapping[str, Any]]) -> bool:
    found = release(host, conns)
    return found is not None and found >= READ_THREADS_FROM
