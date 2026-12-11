"""How long an offsite copy counts as current where a route of Backup Sentinel pulls it.

A route copies every guest once per cycle, and a cycle is a week. A fixed number of days marks a copy stale
that is simply waiting for its turn in the cycle that just began. So the window follows the cycle: a copy is
current while its snapshot is not older than the start of the PREVIOUS cycle minus `MARGIN` (the backup's own
day and some room). A guest the previous cycle did not copy is stale; one the running cycle has not reached
yet is not. Read-only: route rows and settings from the database.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.services import job_view
from app.services.conductor import app_defaults
from app.services.conductor import settings as chain
from app.services.conductor.observer import cycle_start

CYCLE = timedelta(days=7)
MARGIN = timedelta(days=2)


def route_windows(now: datetime | None = None) -> dict[str, float]:
    """Days per server ("pbs:<name>", lower case, as backup locations name it) an ACTIVE route pulls into: the
    time back to the previous cycle's start, plus `MARGIN`. Several routes into one server: the longest."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    app = app_defaults.load()
    names: dict[str, list[str]] = {}
    for c in db.list_pbs_connections():
        names.setdefault(job_view.pbs_host(c["api_url"]), []).append(str(c["name"]).lower())
    out: dict[str, float] = {}
    for r in db.list_conductor_routes():
        if (r.get("mode") or "off") != "active":
            continue
        start = cycle_start(now, tz, chain.resolve_route_value("cycle_start", r, app).value)
        days = (now - (start - CYCLE - MARGIN)) / timedelta(days=1)
        for name in names.get(r["dst_host"], ()):
            key = f"pbs:{name}"
            out[key] = max(out.get(key, 0.0), days)
    return out
