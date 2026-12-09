"""No dead jobs on a datastore Backup Sentinel conducts.

On an `active` datastore Backup Sentinel runs prune, garbage collection and verify itself, and its active routes
pull into it. A prune, verify or pull sync job of someone else that PBS never runs any more (no schedule, a
prune job also: disabled; a sync job only where an active route pulls into the datastore) only confuses there:
the PBS keeps showing its last run, old or failed. `tidy` deletes every such job of the datastore - the ones the
takeover switched off and remembered just as the ones that were off before - and leaves ONE verify job of Backup
Sentinel's own without a schedule (`note_id(store)`, comment `NOTE_COMMENT`) that says who verifies here. For
prune the emergency prune jobs (`emergency`) say the same.

A job the takeover remembered stays remembered: its row gets the marker `DELETED` BEFORE the delete, and a
hand-back creates the job again exactly as remembered (`takeover._restore`, `route_takeover._restore_all`). A job that was off already is not
remembered and not created again; its configuration is in the audit entry (`conductor.jobs_tidied`). A job with
a schedule that is switched on is never deleted (`pbs_write.delete_off_job` reads it again and refuses).

`tidy` runs at the end of a takeover; `sweep(now)` runs in every conductor tick for the datastores that are
active already: it decides from the stored job configurations of the hourly sync whether there is anything to
do and asks a PBS at most once per `RETRY_AFTER` and datastore. Under the global stop nothing is written.
`remove_note` takes the note job away at a hand-back.

The writes are `pbs_write.delete_off_job`, `create_verify_note_job` and `delete_own_job`, nothing else.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app import db
from app.services import job_view
from app.services.api_client import APIError
from app.services.conductor import executor, observer, pbs_write
from app.services.conductor.settings import MARK
from app.services.pbs import _pbs_get_payload, fetch_sync_job_configs

logger = logging.getLogger(__name__)

NOTE_PREFIX = "bs-vfy-"
NOTE_COMMENT = f"{MARK}: verify on this datastore is run by Backup Sentinel - no schedule on purpose, do not edit"
DELETED = "deleted"  # key in a takeover row's remembered JSON: the job was deleted, a hand-back creates it again
RETRY_AFTER = timedelta(hours=1)
READ_TIMEOUT = 10.0
ACTOR = "backup-sentinel"
_KIND = {"prune": "prune_job", "verify": "verify_job"}
_asked: dict[tuple[str, str], datetime] = {}  # (host, store) -> when `sweep` last asked its PBS


def reset() -> None:
    _asked.clear()


def note_id(store: str) -> str:
    """The id of the datastore's note job: `bs-vfy-` and 24 hex digits of a hash of the name (a valid job id)."""
    return NOTE_PREFIX + hashlib.sha256(store.encode()).hexdigest()[:24]


def _own(job: Mapping[str, Any]) -> bool:
    own_id = str(job.get("id") or "").startswith(pbs_write.OWN_JOB_PREFIX)
    return own_id and str(job.get("comment") or "").startswith(MARK)


def is_note_job(job: Mapping[str, Any]) -> bool:
    return _own(job) and str(job.get("id")) == note_id(str(job.get("store") or ""))


@dataclass
class Tidied:
    deleted: list[tuple[str, str]] = field(default_factory=list)  # (kind, job id)
    failed: list[str] = field(default_factory=list)
    note_created: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.deleted) or self.note_created


def _jobs(conn: Mapping[str, Any], kind: str, store: str) -> dict[str, dict[str, Any]]:
    rows = _pbs_get_payload(dict(conn), f"/api2/json/config/{kind}", retries=0, timeout=READ_TIMEOUT).get("data")
    if not isinstance(rows, list):
        raise APIError(f"PBS answered /config/{kind} with something that is no list")
    return {str(r["id"]): dict(r) for r in rows if isinstance(r, dict) and r.get("id") and r.get("store") == store}


def _active_routes() -> dict[tuple[str, str], list[int]]:
    """(host, store) -> the ids of the active routes that pull into it."""
    found: dict[tuple[str, str], list[int]] = {}
    for r in db.list_conductor_routes():
        if r.get("mode") == "active":
            found.setdefault((str(r["dst_host"]), str(r["dst_store"])), []).append(r["id"])
    return found


def _pull(job: Mapping[str, Any]) -> bool:
    return str(job.get("sync-direction") or "pull") == "pull"


def _pull_jobs(conn: Mapping[str, Any], store: str) -> dict[str, dict[str, Any]]:
    """The PBS's pull sync jobs into `store` (id -> configuration), read now."""
    try:
        rows = fetch_sync_job_configs(dict(conn), timeout=READ_TIMEOUT)
    except APIError:
        raise
    except Exception as exc:  # PBSSyncError
        raise APIError(str(exc)) from exc
    return {str(j["id"]): j for j in rows if j.get("store") == store and _pull(j)}


def _unanswered(exc: BaseException) -> bool:
    return isinstance(exc, APIError) and exc.status is None


def tidy(pbs_host: str, store: str, conn: Mapping[str, Any], now: datetime, by: str = ACTOR) -> Tidied:
    """Delete the datastore's dead foreign prune and verify jobs and make sure the note job exists (see the module
    docstring). The caller holds the datastore's switch (`takeover.switching`) and has checked it is active.
    Never raises for the PBS: what could not be done is in `failed` and is tried again by the next sweep."""
    result = Tidied()
    details: list[str] = []
    routes = _active_routes().get((pbs_host, store), [])
    try:
        live = {kind: _jobs(conn, kind, store) for kind in ("prune", "verify")}
        live["sync"] = _pull_jobs(conn, store) if routes else {}
    except APIError as exc:
        result.failed.append(f"jobs unreadable: {executor.short(exc)}")
        return result
    remembered = {(r["kind"], str(r["job_id"])): r for r in db.list_takeover(pbs_host, store)}
    synced = {str(r["job_id"]): r for route_id in routes for r in db.list_route_jobs(route_id, kind="sync_job")}
    answered = True
    for kind in ("prune", "verify", "sync"):
        for job_id, job in sorted(live[kind].items()):
            if not answered:
                break
            if _own(job) or not pbs_write._off(kind, job):
                continue
            row = synced.get(job_id) if kind == "sync" else remembered.get((_KIND[kind], job_id))
            mark = db.update_route_job if kind == "sync" else db.update_takeover_original
            if row is not None:
                mark(row["id"], {**dict(row.get("original") or {}), DELETED: True})
            try:
                pbs_write.delete_off_job(conn, kind, job_id, store=store)
            except (APIError, ValueError) as exc:
                if row is not None and not _unanswered(exc):  # refused: the job is still there
                    mark(row["id"], dict(row.get("original") or {}))
                result.failed.append(f"{kind} job {job_id}: {executor.short(exc)}")
                answered = not _unanswered(exc)
                continue
            result.deleted.append((kind, job_id))
            if row is not None:
                details.append(f"{kind} job {job_id} (remembered)")
            else:
                config = {k: v for k, v in job.items() if k != "digest"}
                details.append(f"{kind} job {job_id} (was off before): {json.dumps(config, sort_keys=True)}")
    note = note_id(store)
    if answered and note not in live["verify"]:
        try:
            pbs_write.create_verify_note_job(conn, note, store, NOTE_COMMENT)
            result.note_created = True
        except (APIError, ValueError) as exc:
            result.failed.append(f"note job: {executor.short(exc)}")
    if result.changed:  # a round that only failed is logged by the caller, not audited every hour
        text = f"deleted: {'; '.join(details) or '-'}"
        if result.note_created:
            text += f"; note verify job {note} created"
        if result.failed:
            text += "; NOT done: " + "; ".join(result.failed)
        _audit(by, f"{pbs_host}/{store}", text)
    return result


def remove_note(conn: Mapping[str, Any], store: str) -> bool:
    """Delete the datastore's note job (a hand-back). True: gone (or it never was there)."""
    note = note_id(store)
    try:
        if note not in _jobs(conn, "verify", store):
            return True
        pbs_write.delete_own_job(conn, "verify", note)
        return True
    except (APIError, ValueError) as exc:
        logger.warning("Conductor: note verify job %s of %s not removed: %s", note, store, executor.short(exc))
        return False


def _audit(by: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(by, "conductor.jobs_tidied", target, details)
    except Exception:
        logger.exception("Audit entry conductor.jobs_tidied for %s could not be written", target)


def _stored_work() -> set[tuple[str, str]]:
    """The (host, store) pairs whose stored job configurations (hourly sync) show a dead foreign prune or verify
    job, and those without a stored note job."""
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
    work: set[tuple[str, str]] = set()
    noted: set[tuple[str, str]] = set()
    pulled_into = set(_active_routes())
    for kind in ("prune", "verify", "sync"):
        for row in db.list_pbs_jobs(kind):
            host = hosts.get(row["owner_id"])
            if not host:
                continue
            key = (host, str(row["store"]))
            job = {**dict(row.get("raw") or {}), "id": row["job_id"], "store": row["store"], "comment": row["comment"]}
            if kind == "sync" and (key not in pulled_into or not _pull(job)):
                continue
            if is_note_job(job):
                noted.add(key)
            elif not _own(job) and pbs_write._off(kind, job):
                work.add(key)
    active = {(d["pbs_host"], d["store"]) for d in db.list_conductor_datastores() if d.get("mode") == "active"}
    return {key for key in active if key in work or key not in noted}


def sweep(now: datetime) -> None:
    """`tidy` for every active datastore that needs it (see the module docstring). Never raises for a PBS."""
    from app.services.conductor import takeover  # takeover imports this module

    if observer._switches(now)[1]:  # the global stop: nothing is written
        return
    for host, store in sorted(_stored_work()):
        last = _asked.get((host, store))
        if last is not None and now - last < RETRY_AFTER:
            continue
        conn = executor.connection_for(host)
        if conn is None:
            continue
        with takeover.switching(host, store) as mine:
            if not mine or (db.get_conductor_datastore(host, store).get("mode") or "off") != "active":
                continue
            _asked[(host, store)] = now
            result = tidy(host, store, conn, now)
        if result.failed:
            logger.warning("Conductor: tidying the jobs of %s/%s: %s", host, store, "; ".join(result.failed))
