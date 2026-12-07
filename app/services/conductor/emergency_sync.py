"""The emergency sync job of a route switched to `active` (stage 4): a dead-man's switch on the offsite PBS.

While Backup Sentinel pulls a route itself, the route's old sync jobs have no schedule. If Backup Sentinel goes silent, the
route's own emergency sync job (`bs-esync-<route key>`, comment starting with MARK) fires ONCE at
`schedule(now)`: the first route cycle start + 2 h that lies at least 2 h ahead. While Backup Sentinel is alive,
`push` moves that date forward every tick (in practice one write a week, when a cycle start has passed), and
keeps its group filters as wanted. It copies like the old job: `transfer-last=1`, `encrypted-only=1`,
`verified-only=0` (a fallback takes the newest encrypted snapshot), `remove-vanished=0`, the old job's
`max-depth` and filters, plus `exclude:group:<g>` for every known guest of the source namespace whose
offsite route is another one (or none). Groups of no known guest stay included, like the old job.

Under the global stop nothing is pushed: the emergency jobs take over after their time. Every write goes
through `pbs_write`; the job is remembered (a route job row) BEFORE it is created.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.services import job_view, notifications
from app.services.api_client import APIError
from app.services.conductor import app_defaults, emergency, engine, executor, offsite_ids, pbs_write, sync_exec
from app.services.conductor import settings as chain
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.model import Guest
from app.services.conductor.observer import cycle_start
from app.services.conductor.settings import MARK
from app.services.pbs import fetch_sync_job_configs

logger = logging.getLogger(__name__)

COMMENT = f"{MARK} emergency sync — do not edit"
DELAY = timedelta(hours=2)
STALE_AFTER = timedelta(days=2)
GENERATIONS = 4
NOTIFY_DAYS = 28
KIND = "emergency_sync"

_warned: dict[tuple, str] = {}
_mem = threading.Lock()
DRIFT_EVERY = timedelta(hours=1)  # the drift guard of an active route runs this often (from the push)
_drift_at: dict[int, datetime] = {}


def reset() -> None:
    with _mem:
        _warned.clear()
        _drift_at.clear()


def _warn(key: tuple, message: str) -> None:
    """One WARNING per key and message (a failing PBS is not logged every minute)."""
    with _mem:
        if _warned.get(key) == message:
            return
        _warned[key] = message
    logger.warning("Conductor: %s", message)


def _ok(key: tuple) -> None:
    with _mem:
        _warned.pop(key, None)


# --- pure parts ---


def fire_at(now: datetime, cycle: list, tz: ZoneInfo) -> datetime:
    """The first route cycle start + DELAY that lies at least DELAY after `now` (in wall-clock time of `tz`)."""
    start = cycle_start(now, tz, cycle).astimezone(tz)
    for week in range(3):
        local = datetime.combine(start.date() + timedelta(days=7 * week), start.timetz().replace(tzinfo=None))
        candidate = local.replace(tzinfo=tz) + DELAY
        if candidate >= now + DELAY:
            return candidate
    raise AssertionError("unreachable: two weeks ahead always qualify")


def schedule(now: datetime, cycle: list, tz: ZoneInfo) -> str:
    """`fire_at` as the calendar event `YYYY-MM-DD HH:MM` in the PBS's zone (it fires once)."""
    return fire_at(now, cycle, tz).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _under(ns: str, parent: str) -> bool:
    return parent == "" or ns == parent or ns.startswith(parent + "/")


def filters(route: Mapping[str, Any], guests: Iterable[Guest], base: Sequence[str] = ()) -> list[str]:
    """The emergency job's group filters: the taken-over job's own (`base`), then `exclude:group:<group>` for
    every known guest whose source group lies in the route's source datastore and namespace (or below) and whose
    offsite route is not this one."""
    out = list(base)
    src = (route["src_host"], route["src_store"])
    for g in guests:
        if g.target is None or (g.target[0], g.target[1]) != src or not _under(g.target[2], route["src_ns"] or ""):
            continue
        if g.route_id == route["id"] and g.offsite is not None:
            continue
        item = f"exclude:group:{g.target[3]}"
        if item not in out:
            out.append(item)
    return out


def fired_since(history: Iterable[Mapping[str, Any]], route_jobs: Iterable[Mapping[str, Any]]) -> list[dict]:
    """Finished runs of a route's emergency sync job (its id from the route job rows, any state), oldest first:
    {route_id, job_id, upid, started, ended, ok}. Such a run is NOT an own pull job's: the observer counts it as
    a pull of the whole namespace, as any other job's."""
    ids = {r["job_id"]: r["route_id"] for r in route_jobs if r["kind"] == KIND}
    runs = [
        {"route_id": ids[row["job_id"]], "job_id": row["job_id"], "upid": row["upid"], "started": row["started"],
         "ended": row["ended"], "ok": row["ok"]}
        for row in history
        if row.get("kind") == "sync" and row.get("job_id") in ids and row.get("ended") is not None
    ]  # fmt: skip
    return sorted(runs, key=lambda r: r["started"])


# --- reading ---


def _known_guests() -> list[Guest]:
    """The guests the last tick observed (clusters in dry run or active): whose route each has."""
    last = engine.last()
    return list(last[0].state.guests) if last else []


def _taken_job(route_id: int) -> dict[str, Any]:
    rows = db.list_route_jobs(route_id, kind="sync_job")
    return dict(rows[0].get("original") or {}) if rows else {}


def _wanted(route: Mapping[str, Any], conn: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    taken = _taken_job(route["id"])
    base = [str(f) for f in (taken.get("group-filter") or []) if isinstance(f, str)]
    tz = emergency._zone(route["dst_host"], conn, now)
    cycle = chain.resolve_route_value("cycle_start", route, app_defaults.load()).value
    depth = taken.get("max-depth")
    return {
        "owner": sync_exec.route_owner(route["id"], str(conn["api_token_id"])),
        "schedule": schedule(now, cycle, tz),
        "filters": filters(route, _known_guests(), base),
        "max_depth": int(depth) if depth not in (None, "") else None,
        # as today's job: an unencrypted guest it copied is not dropped by the fallback (none: encrypted only)
        "encrypted_only": bool(taken.get("encrypted-only")) if taken else True,
    }


def needs_job(route: Mapping[str, Any]) -> bool:
    """Whether a route needs its emergency sync job: switched to active, or a taken-over sync job of it is still
    without its schedule (a take that stopped half-way, an incomplete hand back)."""
    return route.get("mode") == "active" or bool(db.list_route_jobs(route["id"], kind="sync_job"))


def _route_conn(route: Mapping[str, Any]) -> Mapping[str, Any] | None:
    return executor.connection_for(route["dst_host"])


def _open_row(route_id: int) -> dict[str, Any] | None:
    rows = db.list_route_jobs(route_id, kind=KIND)
    return rows[0] if rows else None


# --- entry points ---


def ensure(route_id: int, now: datetime, *, taking: bool = False) -> bool:
    """Create the route's emergency sync job. The row is remembered BEFORE the write. The route is read again right
    before: only a route that needs the job (`needs_job`) gets one - or the takeover (`taking`), which creates it
    before it switches the route to active. Never raises; False = not done (the push tries again)."""
    try:
        return _ensure(route_id, now, taking=taking)
    except Exception:
        logger.exception("Conductor: creating the emergency sync job of route %s failed", route_id)
        return False


def _ensure(route_id: int, now: datetime, *, taking: bool = False) -> bool:
    if _open_row(route_id) is not None:
        return True
    route = db.get_conductor_route(route_id)  # read again: a hand back may have come since the caller read it
    if route is None or not (taking or needs_job(route)):
        return False
    conn = _route_conn(route)
    if conn is None:
        return False
    jobs = {str(j["id"]): j for j in fetch_sync_job_configs(dict(conn))}
    wanted = _wanted(route, conn, now)
    for generation in range(GENERATIONS):
        job_id = offsite_ids.emergency_sync_job_id(route, generation)
        existing = jobs.get(job_id)
        if existing is not None and not str(existing.get("comment") or "").startswith(MARK):
            continue  # a job of someone else holds the id: the next generation
        original = {**{k: v for k, v in wanted.items() if k not in ("max_depth", "encrypted_only")},
                    "pushed_at": now.isoformat()}  # fmt: skip
        row_id = db.remember_route_job(route_id=route_id, pbs_host=route["dst_host"], kind=KIND, job_id=job_id,
                                       original=original, at=now)  # fmt: skip
        if existing is not None:  # ours already (a crash after the create): adopted, pushed next tick
            return True
        try:
            pbs_write.create_emergency_sync_job(
                conn, job_id, store=route["dst_store"], ns=route["dst_ns"] or "", remote=route["remote_name"],
                remote_store=route["src_store"], remote_ns=route["src_ns"] or "", max_depth=wanted["max_depth"],
                owner=wanted["owner"], filters=wanted["filters"], rate_in=str(route.get("rate_in") or ""),
                schedule=wanted["schedule"], comment=COMMENT, encrypted_only=wanted["encrypted_only"],
            )  # fmt: skip
        except (APIError, ValueError) as exc:
            if executor._unknown(exc):  # it may exist: the row stays, the push reads it back
                return False
            db.mark_route_job_restored(row_id, now)  # nothing was created
            logger.warning("Conductor: emergency sync job of route %s refused: %s", route_id, executor.short(exc))
            return False
        return True
    logger.warning("Conductor: every emergency sync job id of route %s is held by a foreign job", route_id)
    return False


def remove(route_id: int) -> bool:
    """Delete the route's emergency sync job (the hand-back): only a job with its remembered id AND MARK; the
    row is closed. Never raises; True = nothing of Backup Sentinel's is left."""
    now = datetime.now(UTC)
    done = True
    for row in db.list_route_jobs(route_id, kind=KIND):
        try:
            route = db.get_conductor_route(route_id)
            conn = _route_conn(route) if route else None
            if conn is None:
                done = False
                continue
            jobs = {str(j["id"]): j for j in fetch_sync_job_configs(dict(conn))}
            job = jobs.get(row["job_id"])
            if job is not None and str(job.get("comment") or "").startswith(MARK):
                pbs_write.delete_own_job(conn, "sync", row["job_id"])
            db.mark_route_job_restored(row["id"], now)
        except Exception as exc:
            done = False
            _warn(("remove", route_id), f"emergency sync job of route {route_id} not removed: {exc}")
    return done


def stale(route_id: int, now: datetime) -> bool:
    """The route's emergency sync job was not pushed for STALE_AFTER (or has no record of a push)."""
    row = _open_row(route_id)
    if row is None:
        return False
    pushed = (row.get("original") or {}).get("pushed_at")
    try:
        at = datetime.fromisoformat(str(pushed))
    except ValueError:
        return True
    return now - at > STALE_AFTER


def push(now: datetime) -> None:
    """Keep every active route's emergency sync job ahead (see the module docstring). Never raises for a PBS."""
    if emergency.stopped(now):
        return
    with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:  # never beside a take, a hand back or a tick
        if not lock.acquired:
            return
        _push_all(now)


def _push_all(now: datetime) -> None:
    routes = [r for r in db.list_conductor_routes() if needs_job(r)]
    for route in routes:
        try:
            _push(route, now)
            _ok(("push", route["id"]))
        except Exception as exc:
            _warn(("push", route["id"]), f"emergency sync job of route {route['id']} not pushed: {exc}")
        if stale(route["id"], now):
            _notify("offsite_emergency_stale", _subject(route))
    for route in routes:
        if route.get("mode") == "active":
            _guard(route, now)
        else:  # a half-taken or incompletely handed back route: a reminder (24 h dedup) until it is complete
            left = [r["job_id"] for r in db.list_route_jobs(route["id"], kind="sync_job")]
            _notify("offsite_hand_back_incomplete", _subject(route),
                    "still without a schedule (remembered): " + ", ".join(left))  # fmt: skip
    try:
        _notify_runs(routes, now)
    except Exception:
        logger.exception("Conductor: looking for emergency sync runs failed")


def _guard(route: Mapping[str, Any], now: datetime) -> None:
    """The drift guard of an active route (`route_readiness.drift`: a job scheduled again by hand, an own job
    with a schedule, the emergency job missing, stale or with other filters), hourly; it notifies (dedup 24 h)."""
    last = _drift_at.get(route["id"])
    if last is not None and now - last < DRIFT_EVERY:
        return
    _drift_at[route["id"]] = now
    from app.services.conductor import route_readiness  # it imports this module

    try:
        route_readiness.drift(route, route_readiness.route_jobs_live(route), now)
    except Exception as exc:
        _warn(("drift", route["id"]), f"drift guard of route {route['id']} failed: {exc}")


def _subject(route: Mapping[str, Any]) -> str:
    return "/".join(p for p in (route["dst_host"], route["dst_store"], route["dst_ns"]) if p)


def _notify(kind: str, subject: str, detail: str = "") -> None:
    try:
        notifications.notify_conductor(kind, subject, detail)
    except Exception:
        logger.exception("Conductor: notification %s for %s failed", kind, subject)


def _push(route: Mapping[str, Any], now: datetime) -> None:
    fresh = db.get_conductor_route(route["id"])  # the route as it is now, not as the caller listed it
    if fresh is None or not needs_job(fresh):
        return
    route = fresh
    row = _open_row(route["id"])
    if row is None:
        _ensure(route["id"], now)
        return
    conn = _route_conn(route)
    if conn is None:
        raise RuntimeError(f"no PBS connection with a token for {route['dst_host']}")
    jobs = {str(j["id"]): j for j in fetch_sync_job_configs(dict(conn))}
    job = jobs.get(row["job_id"])
    if job is None or not str(job.get("comment") or "").startswith(MARK):
        db.mark_route_job_restored(row["id"], now)  # gone (or replaced by someone): made again
        _ensure(route["id"], now)
        return
    wanted = _wanted(route, conn, now)
    if route.get("mode") != "active":
        # Not active, but a taken-over job is still without its schedule: nothing pulls the route. The job is
        # never moved LATER while its date lies ahead - it fires, and the next push sets the next cycle, so a
        # weekly fallback copy keeps running until the hand back is complete.
        tz = emergency._zone(route["dst_host"], conn, now)
        current = emergency.fires_at(str(job.get("schedule") or ""), tz)
        target = emergency.fires_at(wanted["schedule"], tz)
        if current is not None and target is not None and now < current < target:
            wanted = {**wanted, "schedule": str(job.get("schedule"))}
    if str(job.get("schedule") or "") != wanted["schedule"]:
        pbs_write.set_job_schedule(conn, "sync", row["job_id"], wanted["schedule"])
    current = [str(f) for f in (job.get("group-filter") or [])]
    if current != wanted["filters"]:
        pbs_write.set_own_sync_filters(conn, row["job_id"], wanted["filters"])
    original = {**(row.get("original") or {}), "owner": wanted["owner"], "schedule": wanted["schedule"],
                "filters": wanted["filters"], "pushed_at": now.isoformat()}  # fmt: skip
    db.update_route_job(row["id"], original)


def _notify_runs(routes: list[Mapping[str, Any]], now: datetime) -> None:
    if not routes:
        return
    hosts = {r["dst_host"] for r in routes}
    ids = [c["id"] for c in db.list_pbs_connections() if job_view.pbs_host(c["api_url"]) in hosts]
    rows = db.list_route_jobs(open_only=False, kind=KIND)
    runs = db.list_sync_job_runs(ids, now - timedelta(days=NOTIFY_DAYS), {r["job_id"] for r in rows})
    for run in fired_since(runs, rows):
        route = next((r for r in routes if r["id"] == run["route_id"]), None)
        if route is None:
            continue
        detail = f"{run['started']:%Y-%m-%d %H:%M} – {run['ended']:%Y-%m-%d %H:%M} UTC"
        _notify("offsite_emergency_ran", _subject(route), detail)
