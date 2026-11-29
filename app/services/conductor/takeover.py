"""Switching a datastore to `active` (takeover) and back (hand-back).

From `active` on, Sentinel itself runs prune, garbage collection and verify on the datastore. Before it
does, the takeover disables what does that today and remembers it:

`take(pbs_host, store, by, now, confirmed=...)`
1. reads the datastore's checklist fresh (`readiness.datastore_inspection`, through the connection the
   executor will use) and refuses, writing nothing, on any ✗ or ? - a retention stricter than today's
   prune job counts only when the admin confirmed exactly that namespace (`confirmed`, audited);
2. for each enabled and scheduled foreign prune job, each scheduled foreign verify job and the GC
   schedule: remembers it (`db.remember_takeover`) BEFORE the write that disables it. A job that was off
   already is neither remembered nor touched (and so never switched on by a hand-back);
3. adopts today's retention where Sentinel has no setting of its own for a namespace (A3): the jobs' keep
   values become the namespace's daily and weekly rows, a namespace no job prunes today (or a job without
   any keep-* covers) becomes "do not prune";
4. calls `emergency.ensure` (Task 10), then sets the mode to `active` and audits `conductor.activate`.

A write that fails stops the takeover there: the mode stays as it was, what was disabled so far stays
remembered (a hand-back restores it) and the result says exactly what was disabled. A write PBS refused
outright changed nothing: its row is closed at once. A write without an answer (timeout) may have
happened: its row stays open. PBS refusing because the configuration's digest changed (someone edited a
job in between) is answered by reading the job again and trying that one write once more; a second
refusal stops.

`hand_back(pbs_host, store, by, now)`: mode -> `dry_run` first (nothing new starts), aborts Sentinel's own
running verifies (never a GC), restores every remembered job and schedule - one that is gone or was
changed on the PBS since is left alone, reported in `skipped` and closed -, calls `emergency.remove` and
audits `conductor.hand_back`. A restore that fails stays open (the hand-back can be repeated).

The only writes are `pbs_write.set_job_disabled`, `pbs_write.set_gc_schedule` and `pbs_write.abort_task`.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib import parse

from app import db
from app.services.api_client import APIError
from app.services.conductor import emergency, executor, pbs_write, readiness
from app.services.conductor.readiness import Check, Inspection
from app.services.pbs import _pbs_get_payload

logger = logging.getLogger(__name__)

READ_TIMEOUT = 10.0
_DIGEST_CHANGED = "modified configuration"  # PBS: "detected modified configuration - file changed by ..."
HAND_BACK_DETAIL = "aborted: hand back"
_KIND = {"prune": "prune_job", "verify": "verify_job"}


@dataclass(frozen=True)
class Item:
    """One thing the takeover disabled (or the hand-back restored): kind prune_job / verify_job /
    gc_schedule, the job id ("" for the GC schedule) and the schedule it had."""

    kind: str
    job_id: str
    schedule: str

    def text(self) -> str:
        if self.kind == "gc_schedule":
            return f"gc schedule {self.schedule!r}"
        return f"{self.kind.replace('_', ' ')} {self.job_id}"


@dataclass
class TakeResult:
    ok: bool = False
    refused: list[Check] = field(default_factory=list)
    disabled: list[Item] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)  # "ns: what was adopted"
    confirmed: list[str] = field(default_factory=list)  # "store/ns" of each confirmed stricter retention
    failed: str = ""  # what stopped the takeover


@dataclass
class HandBackResult:
    ok: bool = False
    restored: list[Item] = field(default_factory=list)
    skipped: list[tuple[Item, str]] = field(default_factory=list)  # (item, why: gone | changed)
    failed: list[tuple[Item, str]] = field(default_factory=list)
    aborted: list[str] = field(default_factory=list)  # UPIDs of own verifies aborted
    old_mode: str = ""
    new_mode: str = ""


class _Stop(Exception):
    """A write of the takeover failed: stop here (the text says what)."""


def _digest_changed(exc: BaseException) -> bool:
    return isinstance(exc, APIError) and exc.status == 400 and _DIGEST_CHANGED in str(exc)


def _read(conn: Mapping[str, Any], path: str) -> Any:
    return _pbs_get_payload(dict(conn), f"/api2/json{path}", retries=0, timeout=READ_TIMEOUT).get("data")


def _jobs(conn: Mapping[str, Any], kind: str, store: str) -> dict[str, dict[str, Any]]:
    rows = _read(conn, f"/config/{kind}")
    if not isinstance(rows, list):
        raise APIError(f"PBS answered /config/{kind} with something that is no list")
    return {str(r["id"]): dict(r) for r in rows if isinstance(r, dict) and r.get("id") and r.get("store") == store}


def _gc_schedule(conn: Mapping[str, Any], store: str) -> str | None:
    config = _read(conn, f"/config/datastore/{parse.quote(store, safe='')}")
    if not isinstance(config, dict):
        raise APIError("PBS answered the datastore configuration with something that is no configuration")
    return str(config.get("gc-schedule") or "").strip() or None


def _audit(by: str, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(by, event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


# --- take ---------------------------------------------------------------------------------------


def _still_on(kind: str, job: Mapping[str, Any] | None) -> bool:
    if job is None:
        return False
    if kind == "prune":
        return not readiness._disabled(job) and bool(str(job.get("schedule") or "").strip())
    return bool(str(job.get("schedule") or "").strip())


def _disable_job(conn: Mapping[str, Any], host: str, store: str, kind: str, job: dict[str, Any], now: datetime) -> bool:
    """Remember, then disable one job. True = disabled; False = it was switched off on the PBS meanwhile
    (nothing to do, nothing remembered). Raises _Stop on a failure."""
    job_id = str(job["id"])
    row_id = db.remember_takeover(host, store, _KIND[kind], job_id, job, now)
    for attempt in (1, 2):
        try:
            pbs_write.set_job_disabled(conn, kind, job_id, True, schedule=None)
            return True
        except (APIError, ValueError) as exc:
            if attempt == 1 and _digest_changed(exc):
                try:
                    current = _jobs(conn, kind, store).get(job_id)
                except APIError as read_exc:
                    db.mark_restored(row_id, now)
                    raise _Stop(f"{kind} job {job_id}: {executor.short(read_exc)}") from read_exc
                if not _still_on(kind, current):
                    db.mark_restored(row_id, now)
                    return False
                db.update_takeover_original(row_id, current)
                continue
            if not (isinstance(exc, APIError) and exc.status is None):
                db.mark_restored(row_id, now)  # refused: nothing changed on the PBS
            raise _Stop(f"{kind} job {job_id}: {executor.short(exc)}") from exc
    raise AssertionError("unreachable")


def _remove_gc(conn: Mapping[str, Any], host: str, store: str, schedule: str, now: datetime) -> str | None:
    """Remember, then remove the GC schedule; returns the schedule removed (None: gone meanwhile)."""
    row_id = db.remember_takeover(host, store, "gc_schedule", "", {"gc-schedule": schedule}, now)
    for attempt in (1, 2):
        try:
            pbs_write.set_gc_schedule(conn, store, None)
            return schedule
        except (APIError, ValueError) as exc:
            if attempt == 1 and _digest_changed(exc):
                try:
                    current = _gc_schedule(conn, store)
                except APIError as read_exc:
                    db.mark_restored(row_id, now)
                    raise _Stop(f"gc schedule: {executor.short(read_exc)}") from read_exc
                if current is None:
                    db.mark_restored(row_id, now)
                    return None
                db.update_takeover_original(row_id, {"gc-schedule": current})
                schedule = current
                continue
            if not (isinstance(exc, APIError) and exc.status is None):
                db.mark_restored(row_id, now)
            raise _Stop(f"gc schedule: {executor.short(exc)}") from exc
    raise AssertionError("unreachable")


def _adopt(insp: Inspection) -> list[str]:
    """Today's retention for every namespace without a setting of Sentinel's own (A3)."""
    adopted = []
    for plan in insp.namespaces:
        if plan.adopt == "keep":
            keep = dict(plan.today.keep)
            db.set_conductor_namespace(insp.host, insp.store, plan.ns, keep, keep, no_prune=False)
            adopted.append(f"{plan.ns or '/'}: {keep}")
        elif plan.adopt == "no_prune":
            stored = db.get_conductor_namespace(insp.host, insp.store, plan.ns) or {}
            db.set_conductor_namespace(
                insp.host, insp.store, plan.ns, stored.get("retention_daily"), stored.get("retention_weekly"),
                no_prune=True,
            )  # fmt: skip
            adopted.append(f"{plan.ns or '/'}: no prune")
    return adopted


def take(pbs_host: str, store: str, by: str, now: datetime, *, confirmed: Collection[str] = ()) -> TakeResult:
    """Switch (pbs_host, store) to active through a checked takeover (see the module docstring)."""
    insp = readiness.datastore_inspection(pbs_host, store, fresh=True, now=now)
    result = TakeResult()
    blocking = insp.blocking(confirmed)
    if blocking or insp.conn is None:
        result.refused = blocking
        return result
    result.confirmed = [c.confirm for c in insp.checks if c.confirm and c.confirm in set(confirmed)]
    conn = insp.conn
    old = insp.mode
    try:
        for kind, jobs in (("prune", insp.prune_jobs), ("verify", insp.verify_jobs)):
            for job in jobs:
                if _disable_job(conn, pbs_host, store, kind, job, now):
                    result.disabled.append(Item(_KIND[kind], str(job["id"]), str(job.get("schedule") or "")))
        if insp.gc_schedule:
            removed = _remove_gc(conn, pbs_host, store, insp.gc_schedule, now)
            if removed:
                result.disabled.append(Item("gc_schedule", "", removed))
    except _Stop as stop:
        result.failed = str(stop)
        logger.warning("Conductor takeover of %s/%s stopped: %s", pbs_host, store, stop)
        _audit(
            by,
            "conductor.activate",
            f"{pbs_host}/{store}",
            f"mode {old} -> {old} (stopped: {stop}); disabled: {_items(result.disabled)}",
        )
        readiness.reset()
        return result
    result.adopted = _adopt(insp)
    emergency.ensure(pbs_host, store, now)
    db.set_conductor_datastore(pbs_host, store, mode="active", active_since=now)
    result.ok = True
    details = f"mode {old} -> active; disabled: {_items(result.disabled)}"
    if result.adopted:
        details += "; adopted: " + "; ".join(result.adopted)
    if result.confirmed:
        details += "; confirmed stricter retention: " + ", ".join(result.confirmed)
    _audit(by, "conductor.activate", f"{pbs_host}/{store}", details)
    readiness.reset()
    return result


def _items(items: list[Item]) -> str:
    return ", ".join(i.text() for i in items) or "nothing"


# --- hand back ----------------------------------------------------------------------------------


def _item(row: Mapping[str, Any]) -> Item:
    original = row.get("original") or {}
    schedule = original.get("gc-schedule") if row["kind"] == "gc_schedule" else original.get("schedule")
    return Item(row["kind"], str(row.get("job_id") or ""), str(schedule or ""))


def _same(a: Mapping[str, Any], b: Mapping[str, Any], ignore: set[str]) -> bool:
    def norm(d: Mapping[str, Any]) -> dict[str, str]:
        return {k: str(v) for k, v in d.items() if k not in ignore and k != "digest"}

    return norm(a) == norm(b)


def _restore(conn: Mapping[str, Any], store: str, row: Mapping[str, Any]) -> str:
    """Restore one remembered item; returns "restored", "gone" or "changed". Raises APIError/ValueError."""
    kind, original = row["kind"], dict(row.get("original") or {})
    if kind == "gc_schedule":
        if _gc_schedule(conn, store) is not None:
            return "changed"  # someone set a GC schedule meanwhile: theirs stays
        for attempt in (1, 2):
            try:
                pbs_write.set_gc_schedule(conn, store, str(original["gc-schedule"]))
                return "restored"
            except APIError as exc:
                if attempt == 1 and _digest_changed(exc):
                    if _gc_schedule(conn, store) is not None:
                        return "changed"
                    continue
                raise
    job_kind = "prune" if kind == "prune_job" else "verify"
    job_id = str(row["job_id"])
    for attempt in (1, 2):
        current = _jobs(conn, job_kind, store).get(job_id)
        if current is None:
            return "gone"
        if job_kind == "prune":
            unchanged = readiness._disabled(current) and _same(current, original, {"disable"})
        else:
            unchanged = not str(current.get("schedule") or "").strip() and _same(current, original, {"schedule"})
        if not unchanged:
            return "changed"
        try:
            pbs_write.set_job_disabled(conn, job_kind, job_id, False, schedule=original.get("schedule"))
            return "restored"
        except APIError as exc:
            if attempt == 1 and _digest_changed(exc):
                continue
            raise
    raise AssertionError("unreachable")


def _abort_own_verifies(host: str, store: str) -> list[str]:
    """Abort Sentinel's own open verifies of the datastore, through the connection that started each.
    Never a GC (the writer refuses anything but a verify as well)."""
    conns = {c["id"]: c for c in db.list_pbs_connections() if c.get("api_token_id") and c.get("api_token_secret")}
    aborted = []
    for own in db.open_own_tasks():
        if (own["pbs_host"], own["store"]) != (host, store) or own["kind"] != "verify" or not own["upid"]:
            continue
        if str(own.get("detail") or "").startswith(executor.ABORT_PREFIX):
            continue
        conn = conns.get(own.get("pbs_connection_id"))
        if conn is None:
            continue
        try:
            pbs_write.abort_task(conn, own["upid"], auth_id=str(conn["api_token_id"]))
        except (APIError, ValueError) as exc:
            logger.warning("Conductor hand-back: abort of %s failed: %s", own["upid"], executor.short(exc))
            continue
        db.note_own_task(own["id"], HAND_BACK_DETAIL)
        aborted.append(own["upid"])
    return aborted


def hand_back(pbs_host: str, store: str, by: str, now: datetime) -> HandBackResult:
    """Give the datastore back to its own jobs (see the module docstring)."""
    result = HandBackResult()
    result.old_mode = db.get_conductor_datastore(pbs_host, store).get("mode") or "off"
    if result.old_mode == "active":
        db.set_conductor_datastore(pbs_host, store, mode="dry_run")
    result.new_mode = db.get_conductor_datastore(pbs_host, store).get("mode") or "off"
    result.aborted = _abort_own_verifies(pbs_host, store)
    conn = executor.connection_for(pbs_host)
    rows = [r for r in db.list_takeover(pbs_host, store) if r["kind"] in ("prune_job", "verify_job", "gc_schedule")]
    for row in reversed(rows):
        item = _item(row)
        if conn is None:
            result.failed.append((item, "no connection"))
            continue
        try:
            outcome = _restore(conn, store, row)
        except (APIError, ValueError) as exc:
            result.failed.append((item, executor.short(exc)))
            logger.warning("Conductor hand-back of %s/%s: %s not restored: %s", pbs_host, store, item.text(), exc)
            continue
        db.mark_restored(row["id"], now)
        if outcome == "restored":
            result.restored.append(item)
        else:
            result.skipped.append((item, outcome))
    emergency.remove(pbs_host, store)
    result.ok = not result.failed
    details = f"mode {result.old_mode} -> {result.new_mode}; restored: {_items(result.restored)}"
    if result.skipped:
        details += "; skipped: " + ", ".join(f"{i.text()} ({why})" for i, why in result.skipped)
    if result.failed:
        details += "; NOT restored: " + ", ".join(f"{i.text()} ({why})" for i, why in result.failed)
    if result.aborted:
        details += f"; aborted own verifies: {len(result.aborted)}"
    _audit(by, "conductor.hand_back", f"{pbs_host}/{store}", details)
    readiness.reset()
    return result
