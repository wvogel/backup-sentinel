"""Switching a datastore to `active` (takeover) and back (hand-back).

From `active` on, Backup Sentinel itself runs prune, garbage collection and verify on the datastore. Before it
does, the takeover disables what does that today and remembers it:

`take(pbs_host, store, by, now, confirmed=...)`
1. reads the datastore's checklist fresh (`readiness.datastore_inspection`, through the connection the
   executor will use) and refuses, writing nothing, on any ✗ or ? - a retention stricter than today's
   prune job counts only when the admin confirmed exactly that namespace (`confirmed`, audited);
2. for each enabled and scheduled foreign prune job, each scheduled foreign verify job and the GC
   schedule: remembers it (`db.remember_takeover`) BEFORE the write that disables it. A job that was off
   already is neither remembered nor touched (and so never switched on by a hand-back);
3. adopts today's retention where Backup Sentinel has no setting of its own for a namespace (A3): the jobs' keep
   values become the namespace's daily and weekly rows, a namespace no job prunes today (or a job without
   any keep-* covers) becomes "do not prune";
4. sets the mode to `active`, then calls `emergency.ensure` (Task 10: assessed as an active datastore; when it
   cannot be done now - `emergency_pending` - the next push creates the jobs, the mode stays active) and audits
   `conductor.activate`.

A write that fails stops the takeover there: the mode stays as it was, what was disabled so far stays
remembered (a hand-back restores it) and the result says exactly what was disabled. A write PBS refused
outright changed nothing: its row is closed at once. A write without an answer (timeout) may have
happened: its row stays open. PBS refusing because the configuration's digest changed (someone edited a
job in between) is answered by reading the job again and trying that one write once more; a second
refusal stops.

`hand_back(pbs_host, store, by, now)`: under the engine's advisory lock (waiting at most `LOCK_WAIT` for a
tick in progress; else nothing is done, `tick_busy`) mode -> `dry_run` first (nothing new starts) and aborts
Backup Sentinel's own running verifies (never a GC); then, without the lock, restores every remembered job and schedule - one that is gone or was
changed on the PBS since is left alone and reported in `skipped` (a gone one is closed; a changed one stays
open with the marker `skipped` and is closed by a later hand-back once it is back as remembered and switched
on), calls `emergency.remove` only when everything was restored (else the emergency job stays: it is then
the datastore's only pruning) and audits `conductor.hand_back`. A restore that fails stays open (the
hand-back can be repeated). One take or hand-back per datastore at a time (`switching`).

After a takeover `job_tidy.tidy` deletes the jobs that are off now (the remembered ones stay remembered, marked
`deleted`) and leaves one note verify job of Backup Sentinel's own; a hand-back creates a deleted job again exactly
as remembered (`pbs_write.recreate_job`) and removes the note job.

The only writes are `pbs_write.set_job_disabled`, `pbs_write.set_gc_schedule`, `pbs_write.abort_task`,
`pbs_write.recreate_job` and those of `job_tidy`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib import parse

from app import db
from app.services.api_client import APIError
from app.services.conductor import emergency, executor, job_tidy, pbs_write, readiness
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.readiness import Check, Inspection
from app.services.pbs import _pbs_get_payload

logger = logging.getLogger(__name__)

READ_TIMEOUT = 10.0
LOCK_WAIT = 30.0  # seconds a hand-back waits for a tick in progress (the engine's advisory lock)
_DIGEST_CHANGED = "modified configuration"  # PBS: "detected modified configuration - file changed by ..."
HAND_BACK_DETAIL = "aborted: hand back"
_KIND = {"prune": "prune_job", "verify": "verify_job"}
SKIPPED = "skipped"  # key in a takeover row's remembered JSON: left alone at a hand-back ("changed")
SEEN = "seen"  # with it: what the item was on the PBS then ({"now": schedule or "", "on": switched on})
_DUTIES = ("prune_job", "verify_job", "gc_schedule")
_seen: dict[int, dict[str, Any]] = {}  # takeover row id -> what `_restore` found (read once by `_hand_back`)
_LOCK = "bsentinel.takeover"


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
    busy: bool = False  # another switch of this datastore is running: nothing done
    emergency_pending: bool = False  # the emergency prune jobs could not be created now: the next push does it


@dataclass
class HandBackResult:
    ok: bool = False
    restored: list[Item] = field(default_factory=list)
    skipped: list[tuple[Item, str]] = field(default_factory=list)  # (item, why: gone | changed)
    failed: list[tuple[Item, str]] = field(default_factory=list)
    aborted: list[str] = field(default_factory=list)  # UPIDs of own verifies aborted
    old_mode: str = ""
    new_mode: str = ""
    busy: bool = False  # another switch of this datastore is running: nothing done
    tick_busy: bool = False  # the conductor's tick held its lock longer than LOCK_WAIT: nothing done
    emergency_left: bool = False  # the emergency prune job(s) should have gone but could not be removed

    @property
    def changed(self) -> list[Item]:
        """Jobs left off because they were changed on the PBS since the takeover (to be switched on by hand)."""
        return [item for item, why in self.skipped if why == "changed"]


@contextmanager
def switching(pbs_host: str, store: str) -> Iterator[bool]:
    """Hold the switch of one datastore (a Postgres advisory lock on the pair, so also across processes, on a
    connection of its own: a failed unlock can never return a locked pooled connection); yields False when
    another take or hand-back holds it."""
    with db.try_named_lock(_LOCK, f"{pbs_host}/{store}") as got:
        yield got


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
    # Read the job once more right before remembering it: what is remembered is what is on the PBS now.
    try:
        current = _jobs(conn, kind, store).get(job_id)
    except APIError as exc:
        raise _Stop(f"{kind} job {job_id}: {executor.short(exc)}") from exc
    if not _still_on(kind, current):
        return False
    row_id = db.remember_takeover(host, store, _KIND[kind], job_id, current, now)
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
    """Today's retention for every namespace without a setting of Backup Sentinel's own (A3)."""
    adopted = []
    for plan in insp.namespaces:
        if plan.adopt == "keep":
            keep = dict(plan.adopt_keep)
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
    """Switch (pbs_host, store) to active through a checked takeover (see the module docstring). One switch
    of a datastore at a time: a second concurrent call returns `busy`."""
    with switching(pbs_host, store) as mine:
        if not mine:
            return TakeResult(busy=True)
        return _take(pbs_host, store, by, now, confirmed)


def _take(pbs_host: str, store: str, by: str, now: datetime, confirmed: Collection[str]) -> TakeResult:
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
    db.set_conductor_datastore(pbs_host, store, mode="active", active_since=now)
    result.emergency_pending = emergency.ensure(pbs_host, store, now) is False
    result.ok = True
    # What was switched off (and what was off before) is deleted now, the note verify job created: a failure
    # here does not undo the takeover, the tick's sweep tries again (`job_tidy`, its own audit entry).
    tidied = job_tidy.tidy(pbs_host, store, conn, now, by)
    if tidied.failed:
        logger.warning("Conductor takeover of %s/%s: jobs not tidied: %s", pbs_host, store, "; ".join(tidied.failed))
    details = f"mode {old} -> active; disabled: {_items(result.disabled)}"
    if result.emergency_pending:
        details += "; emergency prune jobs left to the next push"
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
        meta = ("digest", SKIPPED, SEEN, job_tidy.DELETED)
        return {k: str(v) for k, v in d.items() if k not in ignore and k not in meta}

    return norm(a) == norm(b)


def _restore(conn: Mapping[str, Any], store: str, row: Mapping[str, Any]) -> str:
    """Restore one remembered item; returns "restored", "gone" or "changed" (what it is now on the PBS is put
    into `_seen` for the dialog's text). Raises APIError/ValueError.
    An item that is on the PBS exactly as remembered and switched on already (the operator did it by hand)
    counts as restored; nothing is sent then."""
    kind, original = row["kind"], dict(row.get("original") or {})
    if kind == "gc_schedule":
        current = _gc_schedule(conn, store)
        if current is not None:
            # As remembered: restored already; anything else: someone set their own, it stays.
            if current == str(original.get("gc-schedule")):
                return "restored"
            _seen[row["id"]] = {"now": current, "on": True}
            return "changed"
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
            if not original.get(job_tidy.DELETED):
                return "gone"
            # Backup Sentinel deleted it itself (`job_tidy`): created again exactly as remembered.
            config = {k: v for k, v in original.items() if k not in (SKIPPED, SEEN, job_tidy.DELETED)}
            pbs_write.recreate_job(conn, job_kind, config)
            return "restored"
        if job_kind == "prune":
            if not readiness._disabled(current) and _same(current, original, {"disable"}):
                return "restored"
            unchanged = readiness._disabled(current) and _same(current, original, {"disable"})
        else:
            if _same(current, original, set()):
                return "restored"
            unchanged = not str(current.get("schedule") or "").strip() and _same(current, original, {"schedule"})
        if not unchanged:
            if job_kind == "prune":
                _seen[row["id"]] = {"now": "", "on": not readiness._disabled(current)}
            else:
                schedule = str(current.get("schedule") or "").strip()
                _seen[row["id"]] = {"now": schedule, "on": bool(schedule)}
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
    """Abort Backup Sentinel's own open verifies of the datastore, through the connection that started each.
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
    """Give the datastore back to its own jobs (see the module docstring). One switch of a datastore at a
    time: a second concurrent call returns `busy`."""
    with switching(pbs_host, store) as mine:
        if not mine:
            return HandBackResult(busy=True)
        return _hand_back(pbs_host, store, by, now)


def _hand_back(pbs_host: str, store: str, by: str, now: datetime) -> HandBackResult:
    result = HandBackResult()
    # Under the engine's lock, waiting for a tick in progress: once it is ours no tick plans or acts on the
    # datastore as active any more, and the verifies the last tick started are open own tasks to abort.
    with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=LOCK_WAIT) as lock:
        if not lock.acquired:
            logger.warning("Conductor hand-back of %s/%s not done: the tick lock is busy", pbs_host, store)
            return HandBackResult(tick_busy=True)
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
        if outcome == "changed":
            # Changed on the PBS since: left as it is. The row stays open with the marker (and what it is now)
            # so the dialog keeps listing it until it is back as remembered or an admin marks it done.
            seen = _seen.pop(row["id"], {})
            db.update_takeover_original(row["id"], {**dict(row.get("original") or {}), SKIPPED: "changed", SEEN: seen})
        else:
            db.mark_restored(row["id"], now)
        if outcome == "restored":
            result.restored.append(item)
        else:
            result.skipped.append((item, outcome))
    result.ok = not result.failed
    if conn is not None and result.new_mode != "active":
        job_tidy.remove_note(conn, store)
    # The emergency prune job goes only when nothing is left open: otherwise it is the datastore's only pruning.
    result.emergency_left = _release_emergency(pbs_host, store)
    details = f"mode {result.old_mode} -> {result.new_mode}; restored: {_items(result.restored)}"
    if result.skipped:
        details += "; skipped: " + ", ".join(f"{i.text()} ({why})" for i, why in result.skipped)
    if result.failed:
        details += "; NOT restored: " + ", ".join(f"{i.text()} ({why})" for i, why in result.failed)
    if result.aborted:
        details += f"; aborted own verifies: {len(result.aborted)}"
    if result.emergency_left:
        details += "; emergency prune job NOT removed (it stays pushed; removed again at the next chance)"
    _audit(by, "conductor.hand_back", f"{pbs_host}/{store}", details)
    readiness.reset()
    return result


@dataclass
class DismissResult:
    ok: bool = False
    reason: str = ""  # "busy" | "refused" when not ok
    emergency_left: bool = False


def _release_emergency(pbs_host: str, store: str) -> bool:
    """Remove the datastore's emergency prune jobs when nothing needs them any more: the datastore is not
    active and no prune/verify/GC takeover row is open (nothing a later hand-back or dismissal could still
    resolve). True when they should have gone but are not gone: `remove` said so (a PBS error, no connection,
    the lock wait ran out) or an emergency row is still open. The push then retries the removal by itself."""
    if (db.get_conductor_datastore(pbs_host, store).get("mode") or "off") == "active":
        return False
    rows = db.list_takeover(pbs_host, store)
    if any(r["kind"] in _DUTIES for r in rows):
        return False
    removed = emergency.remove(pbs_host, store)  # also a marked job on the PBS that is not remembered
    return removed is False or any(r["kind"] == emergency.KIND for r in db.list_takeover(pbs_host, store))


def dismiss(pbs_host: str, store: str, takeover_id: int, by: str, now: datetime) -> DismissResult:
    """Close ONE open takeover row without touching the PBS: a job a hand-back left alone because it was
    changed there (`skipped: "changed"`), on a datastore that is not active; the admin has checked it on the
    PBS and takes it from here - Backup Sentinel does NOT switch it on. Anything else is refused (nothing changed):
    another datastore's row, an unchanged row, an emergency job's row, an active datastore. Audited with the
    item's kind, job id and the remembered original. When it was the last open item, the emergency prune jobs
    go (`_release_emergency`)."""
    with switching(pbs_host, store) as mine:
        if not mine:
            return DismissResult(reason="busy")
        row = next((r for r in db.list_takeover(pbs_host, store) if r["id"] == takeover_id), None)
        mode = db.get_conductor_datastore(pbs_host, store).get("mode") or "off"
        if (
            row is None
            or row["kind"] not in _DUTIES
            or (row.get("original") or {}).get(SKIPPED) != "changed"
            or mode == "active"
        ):
            return DismissResult(reason="refused")
        db.mark_restored(row["id"], now)
        original = json.dumps(row.get("original") or {}, sort_keys=True, default=str)
        result = DismissResult(ok=True, emergency_left=_release_emergency(pbs_host, store))
        details = (
            f"{row['kind']} {row.get('job_id') or ''}: marked done by hand, NOT switched on by Backup Sentinel; "
            f"remembered original: {original}"
        )
        if result.emergency_left:
            details += "; emergency prune job NOT removed (it stays pushed; removed again at the next chance)"
        _audit(by, "conductor.takeover_dismiss", f"{pbs_host}/{store}", details)
        readiness.reset()
        return result
