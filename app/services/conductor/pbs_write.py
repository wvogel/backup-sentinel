"""The ONE module of the conductor that writes to a Proxmox Backup Server.

Every call that changes something on a PBS goes through here and nowhere else
(tests/test_conductor_readonly.py allow-lists exactly this file for `api_send`).
Nothing in stage 2 calls these functions yet; the executor will.

What the calls do and why the parameters are what they are is in
docs/conductor-pbs-api.md. The rules this module enforces by construction:

- No call deletes a group or a snapshot of someone else, and a job of someone else only when PBS never runs
  it by itself (`delete_off_job`: no schedule or disabled, on a datastore Backup Sentinel conducts; `recreate_job`
  brings it back at a hand-back). A prune removes
  snapshots only by a retention of valid `keep-*` options (each a whole number
  >= 1, at least one), never without one.
- A garbage collection is never aborted (`abort_task` refuses it).
- A job Backup Sentinel did not create is only disabled and restored (`set_job_disabled`), deleted once it is off
  and created again as remembered; nothing else of it is touched. A job is changed only when its comment
  carries `settings.MARK`.
- A refusal of the module itself is a `ValueError` and nothing is sent; PBS's
  refusal is an `APIError` with `.status`. An `APIError` WITHOUT `.status` (timeout, connection lost)
  means "unknown: the PBS may have done it" - observe, do not repeat. One try, no retry: a write is
  not blindly repeatable (the next cycle observes and decides again).
- A job of Backup Sentinel's own has an id starting with `bs-` AND a comment starting with `MARK`. Edits of any
  job read its configuration first and send that read's `digest`, so a change made in between is
  refused by PBS instead of overwritten.

The connection `conn` is the dict the readers of app.services.pbs take
(`api_url`, `api_token_id`, `api_token_secret`).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal
from urllib import parse

from app.services.api_client import APIError, api_send
from app.services.conductor import validate
from app.services.conductor.offsite_ids import EMERGENCY_SYNC_PREFIX, PULL_JOB_PREFIX
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import MARK
from app.services.pbs import _pbs_get_payload, pbs_auth_header

logger = logging.getLogger(__name__)

TIMEOUT = 20.0
_API = "/api2/json"
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._\-]*")  # always re.fullmatch: no trailing newline gets through
_GROUP = re.compile(r"(vm|ct|host)/([A-Za-z0-9_][A-Za-z0-9._\-]*)")
# The UPID as the PBS schema has it (whole string).
_UPID = re.compile(
    r"UPID:(?P<node>[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?):(?P<pid>[0-9A-Fa-f]{8}):(?P<pstart>[0-9A-Fa-f]{8,9})"
    r":(?P<task_id>[0-9A-Fa-f]{8,16}):(?P<starttime>[0-9A-Fa-f]{8}):(?P<wtype>[^:\s]+):(?P<wid>[^:\s]*)"
    r":(?P<authid>[^:\s]+):"
)
# The only tasks Backup Sentinel aborts: a verify it started (a verify through the API is `verify` for a store or
# namespace, `verify_group`, `verify_snapshot`; source admin/datastore.rs). Everything else - a GC (a half
# swept chunk store costs days), a backup, a sync, a prune, a verification JOB - is never aborted by Backup Sentinel.
_ABORTABLE = {"verify", "verify_group", "verify_snapshot"}
_JOB_KINDS = ("prune", "verify", "sync")
OWN_JOB_PREFIX = "bs-"
MAX_COMMENT = 128
_NS_MAX_DEPTH = 7  # segments: PBS's MAX_NAMESPACE_DEPTH (pbs-api-types) - a namespace path has at most 7 levels


# ----- validation (a refusal here sends nothing) -----------------------------------------


def _name(what: str, value: str) -> str:
    if not isinstance(value, str) or not 3 <= len(value) <= 32 or not _NAME.fullmatch(value):
        raise ValueError(f"{what} {value!r} is not a valid PBS name")
    return value


def _ns(ns: str) -> str:
    """The namespace path ("" = root); each segment a PBS name."""
    if not isinstance(ns, str) or len(ns) > 256:
        raise ValueError(f"namespace {ns!r} is not a string of at most 256 characters")
    parts = ns.split("/") if ns else []
    if len(parts) > _NS_MAX_DEPTH or any(not _NAME.fullmatch(part) for part in parts):
        raise ValueError(f"namespace {ns!r} is not a valid PBS namespace path")
    return ns


def _group(group: str) -> tuple[str, str]:
    found = _GROUP.fullmatch(group) if isinstance(group, str) else None
    if not found:
        raise ValueError(f"group {group!r} is not of the form vm/100, ct/7 or host/name")
    return found.group(1), found.group(2)


def _whole(what: str, value: object, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        raise ValueError(
            f"{what} must be a whole number >= {low}{'' if high is None else f' and <= {high}'}: {value!r}"
        )
    return value


def _kind(kind: str) -> str:
    if kind not in _JOB_KINDS:
        raise ValueError(f"job kind must be one of {_JOB_KINDS}: {kind!r}")
    return kind


def _schedule(schedule: object) -> str:
    if not isinstance(schedule, str) or not schedule.strip():
        raise ValueError("a schedule must be a non-empty calendar event")
    return schedule.strip()


def _keep(keep: Mapping[str, int]) -> dict[str, str]:
    """The retention as PBS parameters: known keep options only, each a whole number >= 1, at least one."""
    if not keep:
        raise ValueError("a retention needs at least one keep-* option (without one PBS keeps everything)")
    unknown = sorted(set(keep) - set(KEEP_KEYS))
    if unknown:
        raise ValueError(f"unknown retention option(s): {', '.join(map(str, unknown))}")
    return {key: str(_whole(key, keep[key], 1)) for key in KEEP_KEYS if key in keep}


def _upid_type(upid: str) -> str:
    """The worker TYPE of a UPID (the whole string must match the schema's UPID pattern). The worker id is
    never read."""
    found = _UPID.fullmatch(upid) if isinstance(upid, str) else None
    if not found:
        raise ValueError(f"not a UPID: {upid!r}")
    return found.group("wtype")


def upid_auth_id(upid: str) -> str:
    """The auth-id field of a UPID (who started the task: `user@realm` or `user@realm!token`)."""
    found = _UPID.fullmatch(upid) if isinstance(upid, str) else None
    if not found:
        raise ValueError(f"not a UPID: {upid!r}")
    return found.group("authid")


def _comment(text: str) -> str:
    """The comment of a job of ours: the mark first, at most 128 characters, no control characters."""
    text = str(text or "").strip()
    full = text if text.startswith(MARK) else f"{MARK} {text}".strip()
    if len(full) > MAX_COMMENT or any(ord(c) < 32 or ord(c) == 127 for c in full):
        raise ValueError(f"a job comment is at most {MAX_COMMENT} characters without control characters")
    return full


# ----- sending --------------------------------------------------------------------------


def _host(conn: Mapping[str, Any]) -> str:
    return parse.urlsplit(str(conn.get("api_url") or "")).hostname or "?"


def _send(
    conn: Mapping[str, Any],
    method: str,
    path: str,
    what: str,
    target: str,
    data: dict[str, str] | Sequence[tuple[str, str]] | None = None,
) -> Any:
    """One logged write. The log line carries the host and the target, never the token. `data` may be a list
    of pairs: an array property (a sync job's `group-filter`) is sent as one repeated form key per value.
    (A DELETE carries its digest in the path's query: PBS reads the query of every method.)"""
    logger.info("conductor write: %s %s/%s", what, _host(conn), target)
    return api_send(
        method,
        str(conn["api_url"]).rstrip("/"),
        _API + path,
        pbs_auth_header(dict(conn)),
        data=data,
        timeout=TIMEOUT,
        label="PBS",
    )


def _read_config(conn: Mapping[str, Any], path: str) -> tuple[dict[str, Any], str]:
    """A configuration entry and its `digest` (PBS puts it at the top level of the answer; it covers the
    whole config file). No digest means no guard: refused. An HTTP error propagates as an APIError with
    `.status`, nothing has been sent then."""
    payload = _pbs_get_payload(dict(conn), _API + path, retries=0, timeout=TIMEOUT)
    data, digest = payload.get("data"), payload.get("digest")
    if not isinstance(data, dict):
        raise APIError(f"PBS answered {path} with something that is no configuration")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise APIError(f"PBS answered {path} without a configuration digest; not changing it unguarded")
    return data, digest


def _upid(answer: Any, what: str) -> str:
    if not isinstance(answer, str) or not answer.startswith("UPID:"):
        raise APIError(f"PBS answered {what} without a task id: {answer!r}")
    return answer


def _job_path(kind: str, job_id: str) -> str:
    return f"/config/{_kind(kind)}/{parse.quote(_name('job id', job_id), safe='')}"


def _own_job(conn: Mapping[str, Any], kind: str, job_id: str) -> tuple[dict[str, Any], str]:
    """(configuration, digest) of a job of Backup Sentinel's own; refuses (ValueError) unless the id starts with `bs-`
    and the comment starts with MARK. Only a GET goes out; any error of it (a 400, 403, 404, 500 alike) means
    "cannot confirm it is ours" and propagates as the APIError of that GET."""
    path = _job_path(kind, job_id)
    if not job_id.startswith(OWN_JOB_PREFIX):
        raise ValueError(
            f"{kind} job {job_id} is not Backup Sentinel's own (its id does not start with {OWN_JOB_PREFIX!r})"
        )
    job, digest = _read_config(conn, path)
    if not str(job.get("comment") or "").startswith(MARK):
        raise ValueError(f"{kind} job {job_id} is not Backup Sentinel's own (its comment does not start with {MARK!r})")
    return job, digest


# ----- garbage collection ---------------------------------------------------------------


def start_gc(conn: Mapping[str, Any], store: str) -> str:
    """Start a garbage collection; returns its UPID. A second start while one runs is PBS's 400.

    An `APIError` without `.status` (timeout, connection lost) means "unknown": the PBS may have started it.
    Observe the task list; do not start again."""
    _name("datastore", store)
    answer = _send(conn, "POST", f"/admin/datastore/{parse.quote(store, safe='')}/gc", "start GC", store)
    return _upid(answer, "the GC start")


def set_gc_schedule(conn: Mapping[str, Any], store: str, schedule: str | None) -> None:
    """Set the datastore's GC schedule, or remove it (None). Removing does not touch a running GC.
    The datastore config is read first and its digest sent: a concurrent edit makes PBS refuse."""
    _name("datastore", store)
    path = f"/config/datastore/{parse.quote(store, safe='')}"
    value = None if schedule is None else _schedule(schedule)
    _, digest = _read_config(conn, path)
    if value is None:
        _send(conn, "PUT", path, "remove GC schedule", store, {"delete": "gc-schedule", "digest": digest})
    else:
        _send(conn, "PUT", path, f"set GC schedule {value!r}", store, {"gc-schedule": value, "digest": digest})


# ----- verify ---------------------------------------------------------------------------


def start_verify(
    conn: Mapping[str, Any],
    store: str,
    ns: str,
    group: str,
    *,
    ignore_verified: bool,
    outdated_after_days: int | None,
    read_threads: int | None,
    snapshot: datetime | None = None,
) -> str:
    """Verify one group (or, with `snapshot`, one snapshot of it); returns the UPID.

    `ignore-verified` is always sent explicitly. PBS's filter applies at every scope, a named snapshot
    included: with `ignore-verified=1` a snapshot with any stored state is skipped silently and the task still
    ends OK (see the fact sheet), so the caller decides, and on a sync target it must pass False.

    An `APIError` without `.status` (timeout, connection lost) means "unknown": the PBS may have started the
    verify. Observe the task list; do not start again."""
    _name("datastore", store)
    backup_type, backup_id = _group(group)
    data: dict[str, str] = {"backup-type": backup_type, "backup-id": backup_id}
    if _ns(ns):
        data["ns"] = ns
    if snapshot is not None:
        if snapshot.tzinfo is None:
            raise ValueError("a snapshot time needs a time zone")
        data["backup-time"] = str(_whole("backup-time", int(snapshot.timestamp()), 1))
    if not isinstance(ignore_verified, bool):
        raise ValueError("ignore_verified must be a bool")
    data["ignore-verified"] = "1" if ignore_verified else "0"
    if outdated_after_days is not None:
        data["outdated-after"] = str(_whole("outdated-after", outdated_after_days, 1))  # 0 is deprecated
    if read_threads is not None:
        data["read-threads"] = str(_whole("read-threads", read_threads, 1, 32))
    target = f"{store}/{ns}/{group}" if ns else f"{store}/{group}"
    what = "start verify" if snapshot is None else f"start verify of snapshot {data['backup-time']} in"
    answer = _send(conn, "POST", f"/admin/datastore/{parse.quote(store, safe='')}/verify", what, target, data)
    return _upid(answer, "the verify start")


# ----- prune ----------------------------------------------------------------------------


def prune_group(
    conn: Mapping[str, Any],
    store: str,
    ns: str,
    group: str,
    keep: Mapping[str, int],
    *,
    dry_run: bool = False,
) -> list[dict]:
    """Prune ONE group by a retention, synchronously (no `use-task`); returns PBS's rows.

    Refuses (ValueError, nothing sent) an empty retention, an unknown option and a value below 1: without a
    keep option PBS would keep everything and a prune with a wrong key would do something else than meant.
    `dry_run=True` is the only way `dry-run` is sent (the preview of a checklist): nothing is deleted.

    An `APIError` without `.status` (timeout, connection lost) means "unknown": the PBS may have pruned. Observe
    (the next snapshot listing, the task list); do not repeat."""
    _name("datastore", store)
    backup_type, backup_id = _group(group)
    data = {"backup-type": backup_type, "backup-id": backup_id}
    if _ns(ns):
        data["ns"] = ns
    data.update(_keep(keep))
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")
    if dry_run:
        data["dry-run"] = "1"
    target = f"{store}/{ns}/{group}" if ns else f"{store}/{group}"
    answer = _send(
        conn,
        "POST",
        f"/admin/datastore/{parse.quote(store, safe='')}/prune",
        "prune (dry run)" if dry_run else "prune",
        target,
        data,
    )
    if not isinstance(answer, list):
        raise APIError(f"PBS answered the prune of {target} with something that is no list: {answer!r}")
    return [row for row in answer if isinstance(row, dict)]


# ----- tasks ----------------------------------------------------------------------------


def abort_task(conn: Mapping[str, Any], upid: str, *, auth_id: str) -> None:
    """Ask PBS to stop a VERIFY task (worker type `verify`, `verify_group` or `verify_snapshot`; the UPID must
    match the schema's pattern as a whole). Every other task is refused (ValueError, nothing sent): a garbage
    collection is never aborted, nor are backups, syncs, prunes or verification jobs.

    PBS lets only the auth-id that started a task abort it (without Sys.Modify): use the connection that started it,
    and pass its token id as `auth_id`; a UPID whose auth-id differs is refused (ValueError, nothing sent)."""
    wtype = _upid_type(upid)
    if wtype not in _ABORTABLE:
        raise ValueError(f"only a verify is aborted, not a {wtype!r} task")
    started_by = upid_auth_id(upid)
    if not isinstance(auth_id, str) or started_by != auth_id:
        raise ValueError(f"the task was started by {started_by!r}, not by {auth_id!r}; not aborted")
    _send(conn, "DELETE", f"/nodes/localhost/tasks/{parse.quote(upid, safe='')}", "abort task", upid)


def set_protected(
    conn: Mapping[str, Any], store: str, ns: str, group: str, snapshot: datetime, protected: bool
) -> None:
    """Protect or unprotect ONE snapshot (`PUT /admin/datastore/{store}/protected`). A protected snapshot is
    never removed by a prune and takes no keep slot. The flag is not carried by a sync."""
    _name("datastore", store)
    backup_type, backup_id = _group(group)
    if not isinstance(snapshot, datetime) or snapshot.tzinfo is None:
        raise ValueError("a snapshot time needs a time zone")
    if not isinstance(protected, bool):
        raise ValueError("protected must be a bool")
    data = {
        "backup-type": backup_type,
        "backup-id": backup_id,
        "backup-time": str(_whole("backup-time", int(snapshot.timestamp()), 1)),
        "protected": "1" if protected else "0",
    }
    if _ns(ns):
        data["ns"] = ns
    target = f"{store}/{ns}/{group}@{data['backup-time']}" if ns else f"{store}/{group}@{data['backup-time']}"
    _send(
        conn,
        "PUT",
        f"/admin/datastore/{parse.quote(store, safe='')}/protected",
        "protect" if protected else "unprotect",
        target,
        data,
    )


MAX_NOTES = 200  # a guest's name; the listing keeps as much of a first line
MAX_NOTES_LINES = 2 * MAX_NOTES + 1  # with `lines`: the name's line and a comment's


def set_notes(
    conn: Mapping[str, Any], store: str, ns: str, group: str, snapshot: datetime, notes: str, *, lines: bool = False
) -> None:
    """Write the notes (the comment) of ONE snapshot (`PUT /admin/datastore/{store}/notes`): one line, the
    guest's name. The caller has read them empty right before; this replaces whatever is there. `lines`: line
    breaks are allowed (the comment of a backup on request is a line of its own under the name; the caller
    passes what was there and appends)."""
    _name("datastore", store)
    backup_type, backup_id = _group(group)
    if not isinstance(snapshot, datetime) or snapshot.tzinfo is None:
        raise ValueError("a snapshot time needs a time zone")
    if (
        not isinstance(notes, str)
        or not notes.strip()
        or len(notes) > (MAX_NOTES_LINES if lines else MAX_NOTES)
        or any((ord(c) < 32 and not (lines and c == "\n")) or ord(c) == 127 for c in notes)
    ):
        raise ValueError(f"notes are one line of 1 to {MAX_NOTES} characters without control characters")
    data = {
        "backup-type": backup_type,
        "backup-id": backup_id,
        "backup-time": str(_whole("backup-time", int(snapshot.timestamp()), 1)),
        "notes": notes,
    }
    if _ns(ns):
        data["ns"] = ns
    target = f"{store}/{ns}/{group}@{data['backup-time']}" if ns else f"{store}/{group}@{data['backup-time']}"
    _send(conn, "PUT", f"/admin/datastore/{parse.quote(store, safe='')}/notes", "set notes", target, data)


# ----- jobs -----------------------------------------------------------------------------


def set_job_disabled(
    conn: Mapping[str, Any],
    kind: Literal["prune", "verify", "sync"],
    job_id: str,
    disabled: bool,
    *,
    schedule: str | None,
) -> None:
    """Disable a job, or restore it, of any owner; no other property is touched. The config is read first and
    its digest sent, so an edit made in between is refused by PBS.

    prune: `disable=1`; restored by `delete=disable` (the exact state of a job that had no `disable` key). The
    caller must NOT restore a job that was already disabled before the takeover: restoring removes the flag.
    verify and sync (stage 4): they have no `disable` flag; disabled by `delete=schedule`, restored by
    `schedule=<the remembered expression>` (`schedule` is required then, ValueError without)."""
    path = _job_path(kind, job_id)
    if not isinstance(disabled, bool):
        raise ValueError("disabled must be a bool")
    if kind == "prune":
        data = {"disable": "1"} if disabled else {"delete": "disable"}
    elif disabled:
        data = {"delete": "schedule"}
    else:
        if schedule is None:
            raise ValueError(f"restoring a {kind} job needs the remembered schedule")
        data = {"schedule": _schedule(schedule)}
    _, digest = _read_config(conn, path)
    _send(conn, "PUT", path, f"{'disable' if disabled else 'restore'} {kind} job", job_id, {**data, "digest": digest})


def create_prune_job(
    conn: Mapping[str, Any],
    job_id: str,
    store: str,
    ns: str,
    schedule: str,
    keep: Mapping[str, int],
    comment: str,
    *,
    max_depth: int,
) -> None:
    """Create a prune job of Backup Sentinel's own: its id starts with `bs-`, its comment with MARK, its retention is
    a valid one, and `max-depth` is always sent (0 = this namespace only; without it PBS would prune every
    namespace below `ns`, which is why it is a required keyword)."""
    _name("job id", job_id)
    if not job_id.startswith(OWN_JOB_PREFIX):
        raise ValueError(f"the id of a job of Backup Sentinel's own starts with {OWN_JOB_PREFIX!r}: {job_id!r}")
    _name("datastore", store)
    data = {"id": job_id, "store": store, "schedule": _schedule(schedule)}
    if _ns(ns):
        data["ns"] = ns
    data["max-depth"] = str(_whole("max-depth", max_depth, 0, 7))
    data.update(_keep(keep))
    data["comment"] = _comment(comment)
    _send(conn, "POST", "/config/prune", "create prune job", f"{store}/{job_id}", data)


def set_job_schedule(
    conn: Mapping[str, Any], kind: Literal["prune", "verify", "sync"], job_id: str, schedule: str
) -> None:
    """Change the schedule of a job of Backup Sentinel's own (refused for any other: id without `bs-` or a comment not
    starting with MARK). The digest of the read goes with the write."""
    path = _job_path(kind, job_id)
    value = _schedule(schedule)
    _, digest = _own_job(conn, kind, job_id)
    _send(conn, "PUT", path, f"set {kind} job schedule {value!r}", job_id, {"schedule": value, "digest": digest})


def set_own_prune_retention(conn: Mapping[str, Any], job_id: str, keep: Mapping[str, int], *, max_depth: int) -> None:
    """Make the retention of a prune job of Backup Sentinel's own exactly `keep` (a valid one) and its `max-depth`
    `max_depth` (refused for any other job, like `set_job_schedule`).

    One PUT sets every wanted keep option and the depth; each option the job has but `keep` lacks is removed
    afterwards by a PUT of its own (`delete` is one property per call), each after a fresh read and with its
    digest. Every state in between keeps at least what `keep` keeps (options are only added or changed
    first, then removed), so a failure half-way leaves a job that deletes less, never more."""
    path = _job_path("prune", job_id)
    wanted = _keep(keep)
    depth = str(_whole("max-depth", max_depth, 0, 7))
    job, digest = _own_job(conn, "prune", job_id)
    _send(conn, "PUT", path, "set own prune job retention", job_id, {**wanted, "max-depth": depth, "digest": digest})
    for key in KEEP_KEYS:
        if key in job and key not in wanted:
            _, digest = _own_job(conn, "prune", job_id)
            _send(conn, "PUT", path, f"remove {key} of own prune job", job_id, {"delete": key, "digest": digest})


def delete_own_job(conn: Mapping[str, Any], kind: Literal["prune", "verify", "sync"], job_id: str) -> None:
    """Delete a job Backup Sentinel created (refused unless id and comment say so). Never a foreign job. The digest of
    the read goes in the query of the DELETE."""
    path = _job_path(kind, job_id)
    _, digest = _own_job(conn, kind, job_id)
    _send(conn, "DELETE", f"{path}?{parse.urlencode({'digest': digest})}", f"delete own {kind} job", job_id)


def _off(kind: str, job: Mapping[str, Any]) -> bool:
    """A job PBS never runs by itself: no schedule, or (a prune job) disabled."""
    if not str(job.get("schedule") or "").strip():
        return True
    return kind == "prune" and job.get("disable") not in (None, False, 0, "0", "", "false")


def delete_off_job(
    conn: Mapping[str, Any], kind: Literal["prune", "verify", "sync"], job_id: str, *, store: str
) -> None:
    """Delete a FOREIGN prune, verify or (pull) sync job of `store` that PBS never runs by itself (`_off`) - the
    one case a job of someone else is deleted: on a datastore Backup Sentinel conducts, such a job only shows an old
    last run. Refused (ValueError, nothing sent) for a job with a schedule that is switched on, for a job of
    another datastore, for a push sync job and for one of Backup Sentinel's own (`delete_own_job`). The digest of the
    read goes with the DELETE, so a job someone switched on in between is not deleted."""
    path = _job_path(kind, job_id)
    job, digest = _read_config(conn, path)
    if str(job.get("store") or "") != _name("datastore", store):
        raise ValueError(f"{kind} job {job_id} is not a job of datastore {store}")
    if kind == "sync" and str(job.get("sync-direction") or "pull") != "pull":
        raise ValueError(f"sync job {job_id} is a push job: not deleted")
    if job_id.startswith(OWN_JOB_PREFIX) and str(job.get("comment") or "").startswith(MARK):
        raise ValueError(f"{kind} job {job_id} is Backup Sentinel's own")
    if not _off(kind, job):
        raise ValueError(f"{kind} job {job_id} is switched on: not deleted")
    _send(conn, "DELETE", f"{path}?{parse.urlencode({'digest': digest})}", f"delete off {kind} job", job_id)


def create_verify_note_job(conn: Mapping[str, Any], job_id: str, store: str, comment: str) -> None:
    """Create a verify job of Backup Sentinel's own WITHOUT a schedule: PBS never runs it, its comment tells whoever
    looks at the PBS that Backup Sentinel conducts the datastore's verifies."""
    _name("job id", job_id)
    if not job_id.startswith(OWN_JOB_PREFIX):
        raise ValueError(f"the id of a job of Backup Sentinel's own starts with {OWN_JOB_PREFIX!r}: {job_id!r}")
    data = {"id": job_id, "store": _name("datastore", store), "comment": _comment(comment)}
    _send(conn, "POST", "/config/verify", "create verify note job", f"{store}/{job_id}", data)


_JOB_META = ("digest",)


def recreate_job(
    conn: Mapping[str, Any], kind: Literal["prune", "verify", "sync"], original: Mapping[str, Any]
) -> None:
    """Create a prune, verify or sync job again exactly as it was remembered before `delete_off_job` removed it
    (a hand-back): every property of the remembered configuration, nothing added (a list, a sync job's
    `group-filter`, as one repeated key per value). Refused when the remembered configuration has no valid id
    or datastore."""
    job_id = _name("job id", str(original.get("id") or ""))
    store = _name("datastore", str(original.get("store") or ""))

    def text(value: object) -> str:
        return ("1" if value else "0") if isinstance(value, bool) else str(value)

    data: list[tuple[str, str]] = []
    for key, value in original.items():
        if key in _JOB_META or value is None or not re.fullmatch(r"[a-z][a-z0-9\-]*", str(key)):
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        data.extend((str(key), text(v)) for v in values)
    _send(conn, "POST", f"/config/{_kind(kind)}", f"create {kind} job again", f"{store}/{job_id}", data)


# ----- sync (stage 4) -------------------------------------------------------------------
#
# Backup Sentinel pulls a guest's group onto the offsite PBS through a sync job of its OWN without a schedule, one
# per route slot, prepared right before each run (group filter, namespaces, owner) and run on demand. Why not
# `POST /pull`, and why the owner is set to the group's existing one: docs/conductor-pbs-api.md, "Stage 4:
# pulls". `remove-vanished` is never sent as true; no call here changes a group's owner.

_FILTER = re.compile(r"(exclude:)?group:(vm|ct|host)/[A-Za-z0-9_][A-Za-z0-9._\-]*")
# A filter taken over from an existing job (the emergency sync job keeps today's job's filters): also types.
_ANY_FILTER = re.compile(r"(exclude:)?(type:(vm|ct|host)|group:(vm|ct|host)/[A-Za-z0-9_][A-Za-z0-9._\-]*)")
_OWNER = re.compile(r"[^\s:!@]+@[^\s:!]+(![A-Za-z0-9_.-]+)?")
_PULL_KEYS_REMOVABLE = ("ns", "remote-ns", "rate-in")


def _owner(owner: str) -> str:
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise ValueError(f"owner {owner!r} is not an auth id (user@realm or user@realm!token)")
    return owner


def _filters(filters: Sequence[str], *, own: bool = True) -> list[str]:
    pattern = _FILTER if own else _ANY_FILTER
    if isinstance(filters, str):
        raise ValueError("group filters are a list, not one string")
    out = []
    for item in filters:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise ValueError(f"group filter {item!r} is not of the form [exclude:]group:vm/100")
        out.append(item)
    return out


def _rate(rate_in: str) -> str:
    try:
        return validate.rate_in(rate_in or "")
    except validate.Invalid as exc:
        raise ValueError(str(exc)) from None


def _prefixed(job_id: str, prefix: str) -> str:
    _name("job id", job_id)
    if not job_id.startswith(prefix):
        raise ValueError(f"the id of this job of Backup Sentinel's own starts with {prefix!r}: {job_id!r}")
    return job_id


def _flag(name: str, value: object) -> str:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return "1" if value else "0"


def create_pull_job(
    conn: Mapping[str, Any],
    job_id: str,
    *,
    store: str,
    remote: str,
    remote_store: str,
    owner: str,
    comment: str,
    encrypted_only: bool = True,
    verified_only: bool = True,
) -> None:
    """Create a pull slot job of Backup Sentinel's own (`bs-pull-…`): NO schedule (whatever state a crash leaves it in,
    it never fires by itself), `max-depth=0`, `transfer-last=1`, `remove-vanished=0`, `verified-only` and
    `encrypted-only` as the taken-over job had them (live: both true on every real job; default true), the
    comment with MARK. Group filter and namespaces come with `prepare_pull` before each run."""
    _prefixed(job_id, PULL_JOB_PREFIX)
    _name("datastore", store)
    _name("remote", remote)
    _name("remote datastore", remote_store)
    data = {
        "id": job_id,
        "store": store,
        "remote": remote,
        "remote-store": remote_store,
        "owner": _owner(owner),
        "max-depth": "0",
        "transfer-last": "1",
        "verified-only": _flag("verified_only", verified_only),
        "encrypted-only": _flag("encrypted_only", encrypted_only),
        "remove-vanished": "0",
        "comment": _comment(comment),
    }
    _send(conn, "POST", "/config/sync", "create own pull job", f"{store}/{job_id}", data)


def _own_pull_job(conn: Mapping[str, Any], job_id: str, prefix: str = PULL_JOB_PREFIX) -> tuple[dict[str, Any], str]:
    _prefixed(job_id, prefix)
    return _own_job(conn, "sync", job_id)


def prepare_pull(
    conn: Mapping[str, Any],
    job_id: str,
    *,
    store: str,
    remote: str,
    remote_store: str,
    ns: str,
    remote_ns: str,
    group: str,
    owner: str,
    rate_in: str,
    encrypted_only: bool = True,
    verified_only: bool = True,
) -> None:
    """Make an own pull slot job pull exactly ONE group, in ONE PUT (the read's digest): `store`, `remote`,
    `remote-store` (a route's remote may have been renamed since the job was made), `group-filter=group:<group>`,
    `owner` (the group's existing owner: PBS compares it exactly), `ns` / `remote-ns` when not the root, `rate-in`
    when set, `transfer-last=1`, `max-depth=0`, `remove-vanished=0`, `resync-corrupt=0`, and a repeated `delete`
    for each of `ns`, `remote-ns`, `rate-in` the job has but must not have. Refuses (nothing sent but the read) a
    job that is not ours and an own job that has a schedule (it could fire with this group by itself)."""
    _name("datastore", store)
    _name("remote", remote)
    _name("remote datastore", remote_store)
    _ns(ns)
    _ns(remote_ns)
    backup_type, backup_id = _group(group)
    who = _owner(owner)
    rate = _rate(rate_in)
    job, digest = _own_pull_job(conn, job_id)
    if str(job.get("schedule") or "").strip():
        raise ValueError(f"own pull job {job_id} has a schedule ({job['schedule']!r}); not prepared")
    data: list[tuple[str, str]] = [
        ("store", store),
        ("remote", remote),
        ("remote-store", remote_store),
        ("group-filter", f"group:{backup_type}/{backup_id}"),
        ("owner", who),
        ("transfer-last", "1"),
        ("max-depth", "0"),
        ("remove-vanished", "0"),
        ("resync-corrupt", "0"),
        ("verified-only", _flag("verified_only", verified_only)),
        ("encrypted-only", _flag("encrypted_only", encrypted_only)),
    ]
    if ns:
        data.append(("ns", ns))
    if remote_ns:
        data.append(("remote-ns", remote_ns))
    if rate:
        data.append(("rate-in", rate))
    wanted = {"ns": ns, "remote-ns": remote_ns, "rate-in": rate}
    data += [("delete", key) for key in _PULL_KEYS_REMOVABLE if str(job.get(key) or "") and not wanted[key]]
    data.append(("digest", digest))
    _send(conn, "PUT", _job_path("sync", job_id), f"prepare own pull of {group} as {who}", job_id, data)


_EXPECT_KEYS = (
    "store", "remote", "remote_store", "ns", "remote_ns", "group", "owner", "encrypted_only", "verified_only",
)  # fmt: skip


def _on(value: object) -> bool:
    return value in (True, 1, "1", "true", "True")


def run_pull(conn: Mapping[str, Any], job_id: str, *, expect: Mapping[str, str]) -> str | None:
    """Run an own pull slot job now (`POST /admin/sync/{id}/run`); its UPID, or None when PBS answers without
    one (the schema says `null`, LF 7/13). The job read right before the run must be exactly what was prepared
    (`expect`: store, remote, remote_store, ns, remote_ns, group, owner, encrypted_only, verified_only): one group
    filter `group:<group>`, that owner, those namespaces, `transfer-last=1`, `max-depth=0`, the two flags as
    prepared, no schedule, `remove-vanished` not set - else refused (ValueError, nothing sent): a
    human's edit between prepare and run must not make Backup Sentinel pull something else. Refused for a job that is
    not ours.

    An `APIError` without `.status` (timeout, connection lost) means "unknown": the PBS may have started it.
    Observe the task list; do not run again."""
    missing = [k for k in _EXPECT_KEYS if k not in expect]
    if missing:
        raise ValueError(f"run_pull needs what was prepared: {', '.join(missing)}")
    job, _digest = _own_pull_job(conn, job_id)
    found = {
        "store": str(job.get("store") or ""),
        "remote": str(job.get("remote") or ""),
        "remote_store": str(job.get("remote-store") or ""),
        "ns": str(job.get("ns") or ""),
        "remote_ns": str(job.get("remote-ns") or ""),
        "owner": str(job.get("owner") or ""),
    }
    differs = [k for k, v in found.items() if v != str(expect[k] or "")]
    filters = job.get("group-filter") or []
    if [str(f) for f in (filters if isinstance(filters, list) else [filters])] != [f"group:{expect['group']}"]:
        differs.append("group-filter")
    if str(job.get("schedule") or "").strip():
        differs.append("schedule")
    if job.get("remove-vanished") not in (None, False, 0, "0", "false"):
        differs.append("remove-vanished")
    if str(job.get("transfer-last")) != "1":
        differs.append("transfer-last")
    if str(job.get("max-depth")) != "0":
        differs.append("max-depth")
    for key, flag in (("encrypted-only", "encrypted_only"), ("verified-only", "verified_only")):
        if _on(job.get(key)) != bool(expect[flag]):
            differs.append(key)
    if differs:
        raise ValueError(f"own pull job {job_id} is not as prepared ({', '.join(differs)}); not run")
    answer = _send(conn, "POST", f"/admin/sync/{parse.quote(job_id, safe='')}/run", "run own pull job", job_id)
    if answer is None:
        return None
    return _upid(answer, "the pull job run")


def abort_own_pull(conn: Mapping[str, Any], upid: str, *, auth_id: str) -> None:
    """Abort a run of a sync JOB (worker type `syncjob`) that `auth_id` started (the connection that ran it).
    Every other task and a run of another auth-id (a scheduled run is root@pam's, live) is refused (ValueError,
    nothing sent)."""
    wtype = _upid_type(upid)
    if wtype != "syncjob":
        raise ValueError(f"only a sync job run is aborted here, not a {wtype!r} task")
    started_by = upid_auth_id(upid)
    if not isinstance(auth_id, str) or started_by != auth_id:
        raise ValueError(f"the pull was started by {started_by!r}, not by {auth_id!r}; not aborted")
    _send(conn, "DELETE", f"/nodes/localhost/tasks/{parse.quote(upid, safe='')}", "abort own pull", upid)


def create_emergency_sync_job(
    conn: Mapping[str, Any],
    job_id: str,
    *,
    store: str,
    ns: str,
    remote: str,
    remote_store: str,
    remote_ns: str,
    max_depth: int | None,
    owner: str,
    filters: Sequence[str],
    rate_in: str,
    schedule: str,
    comment: str,
    encrypted_only: bool = True,
) -> None:
    """Create a route's emergency sync job (`bs-esync-…`): it fires once at `schedule` (a date) if Backup Sentinel has
    gone silent. `transfer-last=1`, `encrypted-only` as today's job had it (default 1), `verified-only=0` (a fallback copies the newest encrypted
    snapshot even when its verify is due), `remove-vanished=0`; every filter as its own repeated `group-filter`
    key; `max-depth` as the taken-over job had it (None: not sent = full depth)."""
    _prefixed(job_id, EMERGENCY_SYNC_PREFIX)
    _name("datastore", store)
    _name("remote", remote)
    _name("remote datastore", remote_store)
    data: list[tuple[str, str]] = [
        ("id", job_id),
        ("store", store),
        ("remote", remote),
        ("remote-store", remote_store),
        ("owner", _owner(owner)),
        ("schedule", _schedule(schedule)),
        ("transfer-last", "1"),
        ("encrypted-only", _flag("encrypted_only", encrypted_only)),
        ("verified-only", "0"),
        ("remove-vanished", "0"),
    ]
    if _ns(ns):
        data.append(("ns", ns))
    if _ns(remote_ns):
        data.append(("remote-ns", remote_ns))
    if max_depth is not None:
        data.append(("max-depth", str(_whole("max-depth", max_depth, 0, 7))))
    data += [("group-filter", item) for item in _filters(filters, own=False)]
    rate = _rate(rate_in)
    if rate:
        data.append(("rate-in", rate))
    data.append(("comment", _comment(comment)))
    _send(conn, "POST", "/config/sync", "create emergency sync job", f"{store}/{job_id}", data)


def set_own_sync_filters(conn: Mapping[str, Any], job_id: str, filters: Sequence[str]) -> None:
    """Make the group filters of an own EMERGENCY sync job exactly `filters`; empty removes them
    (`delete=group-filter`). A pull slot job gets its one filter only through `prepare_pull`. The digest of the
    read goes with the write."""
    if not job_id.startswith(EMERGENCY_SYNC_PREFIX):
        raise ValueError(f"sync job {job_id!r} is not one of Backup Sentinel's own emergency sync jobs")
    wanted = _filters(filters, own=False)
    _, digest = _own_job(conn, "sync", job_id)
    path = _job_path("sync", job_id)
    if not wanted:
        _send(conn, "PUT", path, "remove group filters of own sync job", job_id,
              {"delete": "group-filter", "digest": digest})  # fmt: skip
        return
    data = [("group-filter", item) for item in wanted] + [("digest", digest)]
    _send(conn, "PUT", path, "set group filters of own sync job", job_id, data)
