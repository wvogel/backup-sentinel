"""A fake Proxmox Backup Server for the conductor's tests.

It answers the calls docs/conductor-pbs-api.md lists, with the parameter rules
of the PBS API schema (an unknown parameter is a 400, `keep-*` below 1 is a
400, a verify job has no `disable`, ...). Everything is in memory and
deterministic: tasks stay running until `finish()` is called.

    fake = FakePbs("pbs-frankfurt.example.com")
    fake.add_datastore("nas-a", **{"gc-schedule": "sat 03:00"})
    fake.patch(monkeypatch)     # api_send / the GET helpers now answer for that host
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    fake.finish(upid)

Anything not marked "schema" or "seen live" in the fact sheet is a guess of this
fake, not a fact about PBS: the status text of a failed task, the HTTP code of an
unknown datastore, the prune bucket arithmetic (UTC, simplified). The UPID
escaping and the worker types and ids are seen live (PBS 4.2).
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib import parse

from app.services import api_client
from app.services.api_client import APIError

API_PREFIX = "/api2/json"
KEEP_KEYS = ("keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly")
_BACKUP_TYPES = ("vm", "ct", "host")

# Parameters per call, from the schema (additionalProperties is false everywhere).
_VERIFY_PARAMS = {
    "backup-id",
    "backup-time",
    "backup-type",
    "ignore-verified",
    "max-depth",
    "ns",
    "outdated-after",
    "read-threads",
    "verify-threads",
}
_PRUNE_PARAMS = {"backup-id", "backup-type", "dry-run", "ns", "use-task", *KEEP_KEYS}
_JOB_PARAMS = {
    "prune": {"comment", "disable", "id", "schedule", "store", "max-depth", "ns", *KEEP_KEYS},
    "verify": {
        "comment",
        "id",
        "ignore-verified",
        "max-depth",
        "ns",
        "outdated-after",
        "read-threads",
        "schedule",
        "store",
        "verify-threads",
    },
    "sync": {
        "comment",
        "group-filter",
        "id",
        "max-depth",
        "ns",
        "owner",
        "remote",
        "remote-ns",
        "remote-store",
        "remove-vanished",
        "schedule",
        "store",
        "transfer-last",
        "verified-only",
        "encrypted-only",
        "rate-in",
        "rate-out",
        "burst-in",
        "burst-out",
        "run-on-mount",
        "unmount-on-done",
        "sync-direction",
        "worker-threads",
        "resync-corrupt",
    },
}
_JOB_DELETABLE = {
    "prune": {"comment", "disable", "ns", "max-depth", *KEEP_KEYS},  # not the schedule
    "verify": {
        "ignore-verified",
        "comment",
        "schedule",
        "outdated-after",
        "ns",
        "max-depth",
        "read-threads",
        "verify-threads",
    },
    "sync": {
        "remote",
        "owner",
        "comment",
        "schedule",
        "remove-vanished",
        "group-filter",
        "ns",
        "remote-ns",
        "max-depth",
        "transfer-last",
        "rate-in",
        "rate-out",
        "burst-in",
        "burst-out",
        "encrypted-only",
        "verified-only",
        "run-on-mount",
        "unmount-on-done",
        "resync-corrupt",
    },
}
_JOB_REQUIRED = {
    "prune": {"id", "schedule", "store"},
    "verify": {"id", "store"},
    "sync": {"id", "store", "remote-store"},
}
_DS_PARAMS = {
    "comment",
    "gc-schedule",
    "maintenance-mode",
    "prune-schedule",
    "verify-new",
    "notify-user",
    "notify",
    "notification-mode",
    "tuning",
    "max-snapshot-time-skew",
    "counter-reset-schedule",
    "gc-on-unmount",
    *KEEP_KEYS,
}
_DS_DELETABLE = {
    "comment",
    "gc-schedule",
    "gc-on-unmount",
    "prune-schedule",
    *KEEP_KEYS,
    "verify-new",
    "notify-user",
    "notify",
    "notification-mode",
    "tuning",
    "maintenance-mode",
    "notification-thresholds",
    "counter-reset-schedule",
    "max-snapshot-time-skew",
}
_BOOL_KEYS = {
    "disable",
    "ignore-verified",
    "dry-run",
    "use-task",
    "verify-new",
    "gc-on-unmount",
    "remove-vanished",
    "verified-only",
    "encrypted-only",
    "resync-corrupt",
    "run-on-mount",
    "unmount-on-done",
}
# A sync job's group filter (schema `group-filter`): `[exclude:]type:<t>`, `[exclude:]group:<t>/<id>` or
# `[exclude:]regex:<re>`; the property is an array and comes as repeated form keys.
_GROUP_FILTER = re.compile(r"^(exclude:)?(type:(vm|ct|host)|group:(vm|ct|host)/[A-Za-z0-9_][A-Za-z0-9._\-]*|regex:.+)$")
_ROOT_OWNER = "root@pam"  # a sync job without `owner` writes as root@pam (source: SyncJobConfig.owner default)
_INT_KEYS = {
    "max-depth",
    "outdated-after",
    "read-threads",
    "verify-threads",
    "transfer-last",
    "worker-threads",
    *KEEP_KEYS,
}
_RANGES = {"max-depth": (0, 7), "read-threads": (1, 32), "verify-threads": (1, 32), "outdated-after": (0, None)}
_SCHEDULE_KEYS = {"schedule", "gc-schedule", "prune-schedule", "counter-reset-schedule"}
_MAINTENANCE_TYPES = ("read-only", "offline", "delete", "unmount", "s3-refresh")
_INTERNAL = {"snapshots", "groups", "gc", "namespaces"}
_MAX_NS_DEPTH = 7  # PBS's MAX_NAMESPACE_DEPTH (pbs-api-types): a namespace path has at most 7 levels


def _escape(worker_id: str) -> str:
    """The worker id as a UPID carries it, systemd-style (seen live, PBS 4.2): `/` becomes `-`, `-` becomes
    `\\x2d`, `:` becomes `\\x3a`; letters, digits, `_` and `.` stay. `nas-off:site-a:vm/111` is
    `nas\\x2doff\\x3asite\\x2da\\x3avm-111`. Nobody parses a worker id out of a UPID."""
    return "".join(
        "-" if c == "/" else c if re.fullmatch(r"[A-Za-z0-9_.]", c) else f"\\x{ord(c):02x}" for c in worker_id
    )


def _bool(key: str, value: str) -> bool:
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    raise _Reject(400, f"parameter verification errors: {key}: type check ('boolean') failed - got '{value}'")


def _int(key: str, value: str, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        number = int(value)
    except ValueError:
        raise _Reject(400, f"parameter verification errors: {key}: type check ('integer') failed") from None
    if (minimum is not None and number < minimum) or (maximum is not None and number > maximum):
        raise _Reject(400, f"parameter verification errors: {key}: value out of range")
    return number


_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._\-]*$")
_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_WEEKDAYS = "(?:mon|tue|wed|thu|fri|sat|sun)"
_WEEKDAY_PART = re.compile(rf"^{_WEEKDAYS}(?:(?:,|\.\.){_WEEKDAYS})*$")
_DATE_PART = re.compile(r"^[0-9*,./]+(?:-[0-9*,./]+){1,2}$")
_TIME_PART = re.compile(r"^[0-9*,./]+:[0-9*,./]+(?::[0-9*,./]+)?$")
_SPECIAL = {
    "minutely",
    "hourly",
    "daily",
    "weekly",
    "monthly",
    "yearly",
    "annually",
    "quarterly",
    "semiannually",
    "semi-annually",
}


def _calendar(key: str, value: str) -> str:
    """A calendar event as PBS accepts it: [WEEKDAY] [[YEARS-]MONTHS-DAYS] [HH:MM[:SS]] or a special word."""
    parts = value.strip().lower().split()
    ok = bool(parts) and (len(parts) == 1 and parts[0] in _SPECIAL)
    if not ok and parts and len(parts) <= 3:
        kinds = [
            "w" if _WEEKDAY_PART.match(p) else "d" if _DATE_PART.match(p) else "t" if _TIME_PART.match(p) else "?"
            for p in parts
        ]
        ok = "?" not in kinds and "".join(kinds) in {"w", "d", "t", "wd", "wt", "dt", "wdt"}
    if not ok:
        raise _Reject(400, f"parameter verification errors: {key}: value does not look like a valid calendar event")
    return value


def _name(key: str, value: str) -> str:
    if not 3 <= len(value) <= 32 or not _NAME.match(value):
        raise _Reject(400, f"parameter verification errors: {key}: not a valid name (3..32 characters)")
    return value


def _digest(value: str) -> str:
    if not _DIGEST.match(value):
        raise _Reject(400, "parameter verification errors: digest: value does not match the regex pattern")
    return value


class _Reject(Exception):
    """A refusal inside a handler; `request` turns it into the client's APIError."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _error(status: int, method: str, path: str, detail: str) -> APIError:
    error = APIError(f"PBS API returned HTTP {status} for {method} {path}: {detail}")
    error.status = status
    return error


class FakePbs:
    def __init__(self, host: str, *, node: str | None = None, authid: str = "sentinel@pbs!conductor") -> None:
        self.host = host
        self.node = node or host.split(".")[0]
        self.authid = authid
        self.now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
        self.tasks: list[dict[str, Any]] = []
        self.jobs: dict[str, dict[str, dict[str, Any]]] = {"prune": {}, "verify": {}, "sync": {}}
        self.datastores: dict[str, dict[str, Any]] = {}
        self.permissions: dict[str, dict[str, int]] = {"/system/tasks": {"Sys.Audit": 0}}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.version = {"version": "4.0", "release": "1", "repoid": "0000000000000000000000000000000000000000"}
        self.timezone = "Europe/Berlin"  # `GET /nodes/{node}/time` (schema: time, localtime, timezone)
        self._denied: list[tuple[str, str | None]] = []
        self._seq = 0
        self._answer_digest: str | None = None  # the top-level `digest` of the last config answer
        self._answer_total: int | None = None  # the top-level `total` of the last task log answer
        self._answer_active: bool | None = None  # its `active` (test-status)
        self._routes: list[tuple[re.Pattern[str], str, Callable[..., Any]]] = []
        # Remotes of this PBS (`GET /config/remote`): name -> (the source fake, its host).
        self.remotes: dict[str, tuple[FakePbs, str]] = {}
        # What `POST /admin/sync/{id}/run` answers: the UPID, or null (the schema says `returns: null`; LF 7/13).
        self.run_answer: str = "upid"
        self._route("GET", r"/version", self._version)
        self._route("GET", r"/nodes/(?P<node>[^/]+)/time", self._time)
        self._route("GET", r"/access/permissions", self._permissions)
        self._route("GET", r"/nodes/(?P<node>[^/]+)/tasks", self._tasks_list)
        self._route("GET", r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)/status", self._task_status)
        self._route("GET", r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)/log", self._task_log)
        self._route("DELETE", r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)", self._task_abort)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/gc", self._gc_status)
        self._route("POST", r"/admin/datastore/(?P<store>[^/]+)/gc", self._gc_start)
        self._route("POST", r"/admin/datastore/(?P<store>[^/]+)/verify", self._verify)
        self._route("POST", r"/admin/datastore/(?P<store>[^/]+)/prune", self._prune)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/protected", self._protection_get)
        self._route("PUT", r"/admin/datastore/(?P<store>[^/]+)/protected", self._protection_put)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/notes", self._notes_get)
        self._route("PUT", r"/admin/datastore/(?P<store>[^/]+)/notes", self._notes_put)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/groups", self._groups)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/snapshots", self._snapshots)
        self._route("GET", r"/admin/datastore/(?P<store>[^/]+)/namespace", self._namespaces)
        self._route("GET", r"/config/datastore", self._ds_list)
        self._route("GET", r"/config/datastore/(?P<store>[^/]+)", self._ds_get)
        self._route("PUT", r"/config/datastore/(?P<store>[^/]+)", self._ds_put)
        for kind in self.jobs:
            self._route("GET", rf"/config/(?P<kind>{kind})", self._job_list)
            self._route("POST", rf"/config/(?P<kind>{kind})", self._job_create)
            self._route("GET", rf"/config/(?P<kind>{kind})/(?P<job>[^/]+)", self._job_get)
            self._route("PUT", rf"/config/(?P<kind>{kind})/(?P<job>[^/]+)", self._job_put)
        for kind in ("prune", "verify", "sync"):
            self._route("DELETE", rf"/config/(?P<kind>{kind})/(?P<job>[^/]+)", self._job_delete)
        self._route("GET", r"/config/remote", self._remote_list)
        self._route("POST", r"/admin/sync/(?P<job>[^/]+)/run", self._sync_run)

    # ----- set-up helpers for tests ---------------------------------------------------

    def add_datastore(self, store: str, **config: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"path": f"/mnt/{store}", "snapshots": [], "groups": {}, "gc": {}}
        entry.update(config)
        self.datastores[store] = entry
        return entry

    def add_snapshot(
        self,
        store: str,
        backup_type: str,
        backup_id: str,
        when: datetime | int,
        *,
        ns: str = "",
        protected: bool = False,
        verified: str | None = None,
        verified_at: datetime | None = None,
        verified_upid: str = "",
        owner: str | None = None,
        encrypted: bool = False,
        comment: str = "",
    ) -> int:
        stamp = int(when.timestamp()) if isinstance(when, datetime) else int(when)
        entry = self.datastores[store]
        entry["groups"].setdefault((ns, backup_type, backup_id), {"owner": owner or self.authid})
        files: list[dict[str, Any]] = [{"filename": "index.json.blob", "size": 400}]
        if encrypted:  # seen live: every data file of an encrypted snapshot says `crypt-mode: encrypt`
            files = [
                {"filename": "index.json.blob", "crypt-mode": "encrypt", "size": 400},
                {"filename": "drive-scsi0.img.fidx", "crypt-mode": "encrypt", "size": 1 << 30},
            ]
        snapshot: dict[str, Any] = {
            "ns": ns,
            "backup-type": backup_type,
            "backup-id": backup_id,
            "backup-time": stamp,
            "protected": protected,
            "size": 1 << 30,
            "files": files,
            "owner": owner or self.authid,
        }
        if comment:
            snapshot["comment"] = comment
        if verified:
            # Seen live: a pulled snapshot may carry the SOURCE's verification (its UPID names the source's node),
            # a locally verified one this PBS's, and some carry no `verification` at all (leave `verified` unset).
            snapshot["verification"] = {"state": verified, "upid": verified_upid}
            snapshot["_verified_at"] = int((verified_at or self.now).timestamp())
        entry["snapshots"].append(snapshot)
        return stamp

    def pull_from(
        self, source: FakePbs, src_store: str, store: str, backup_type: str, backup_id: str, when: datetime | int,
        *, src_ns: str = "", ns: str = "",
    ) -> int:  # fmt: skip
        """What a sync job's pull leaves on this PBS: a copy of one snapshot of `source` with the source's
        manifest (its verification) but NOT its protection - seen live (PBS 4.2): a sync does not carry the
        `protected` flag."""
        stamp = int(when.timestamp()) if isinstance(when, datetime) else int(when)
        (snap,) = [
            s
            for s in source.datastores[src_store]["snapshots"]
            if (s["ns"], s["backup-type"], s["backup-id"], s["backup-time"]) == (src_ns, backup_type, backup_id, stamp)
        ]
        entry = self.datastores[store]
        entry["groups"].setdefault((ns, backup_type, backup_id), {"owner": self.authid})
        entry["snapshots"].append({**snap, "ns": ns, "protected": False, "owner": self.authid})
        return stamp

    def add_remote(self, name: str, source: FakePbs, *, host: str) -> None:
        """A remote of this PBS (`/config/remote`): a sync job naming it pulls from `source`."""
        self.remotes[name] = (source, host)

    def add_namespace(self, store: str, ns: str) -> None:
        """An (empty) namespace; namespaces holding snapshots are listed anyway."""
        self.datastores[store].setdefault("namespaces", set()).add(ns)

    def add_job(self, kind: str, job_id: str, **config: Any) -> None:
        self.jobs[kind][job_id] = {"id": job_id, **config}

    def run_job(self, kind: str, job_id: str) -> str:
        """A scheduled job run, as PBS records it (seen live): a prune job run is `prunejob` with the STORE as
        worker id (no job id, no namespace), a verify job run `verificationjob` with `store:job-id`."""
        config = self.jobs[kind][job_id]
        if kind == "prune":
            return self._new_task("prunejob", config["store"], lambda task, ok: ok and self._run_prune_job(config))[
                "upid"
            ]
        if kind == "verify":
            return self._new_task("verificationjob", f"{config['store']}:{job_id}")["upid"]
        raise ValueError(f"no run helper for {kind} jobs")

    def _run_prune_job(self, config: dict[str, Any]) -> None:
        """What a prune job does when its task ends OK: every group of its namespace `ns` and of the namespaces
        below it down to `max-depth` (absent = full depth, 7) is pruned by the job's keep values; a job without any
        keep-* prunes nothing; protected snapshots stay."""
        keep = {k: int(config[k]) for k in KEEP_KEYS if k in config}
        if not keep:
            return
        base = str(config.get("ns") or "")
        depth = int(config["max-depth"]) if "max-depth" in config else 7
        entry = self.datastores[config["store"]]

        def covered(ns: str) -> bool:
            if ns == base:
                return True
            if base and not ns.startswith(base + "/"):
                return False
            below = (ns[len(base) + 1 :] if base else ns).split("/")
            return len(below) <= depth

        groups = {(s["ns"], s["backup-type"], s["backup-id"]) for s in entry["snapshots"] if covered(s["ns"])}
        doomed = set()
        for key in groups:
            rows = sorted(
                (s for s in entry["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"]) == key),
                key=lambda s: s["backup-time"],
                reverse=True,
            )
            marks = self._marks(rows, keep)
            doomed |= {(*key, t) for t, kept in marks.items() if not kept}
        entry["snapshots"] = [
            s for s in entry["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"], s["backup-time"]) not in doomed
        ]

    def deny(self, path_prefix: str, method: str | None = None) -> None:
        """Every call at or below `path_prefix` (any method, or only `method`) answers 403."""
        self._denied.append((self._strip(path_prefix), method))

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def progress(self, upid: str, backup_times: list[int], state: str = "ok") -> None:
        """A running verify has written the state of these snapshots already (an abort keeps them)."""
        task = self._task(upid)
        assert task is not None and "endtime" not in task, f"{upid} is not running"
        for snap in self.datastores[task["_store"]]["snapshots"]:
            if snap["backup-time"] in backup_times:
                self._write_verification(snap, state, task)

    @staticmethod
    def _write_verification(snap: dict[str, Any], state: str, task: dict[str, Any]) -> None:
        snap["verification"] = {"state": state, "upid": task["upid"]}
        snap["_verified_at"] = task["starttime"]

    def finish(
        self,
        upid: str,
        ok: bool = True,
        status: str | None = None,
        failed: set[int] | None = None,
        log: list[str] | None = None,
    ) -> None:
        """End a running task: it moves to the history, its effect is applied. `log`: its log lines between the
        first ("starting ...") and the last ("TASK OK" / "TASK ERROR: <status>")."""
        task = self._task(upid)
        assert task is not None, f"unknown task {upid}"
        assert "endtime" not in task, f"task {upid} has finished already"
        if log is not None:
            task["_log"] = list(log)
        task["endtime"] = int(self.now.timestamp())
        task["status"] = status or ("OK" if ok else "Error: task failed")
        effect = task.pop("_effect", None)
        task["_failed"] = failed
        if effect:
            effect(task, task["status"] == "OK" or task["status"].startswith("WARNINGS"))

    # ----- the client side ------------------------------------------------------------

    def request(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        norm, _, raw_query = self._strip(path).partition("?")
        self._answer_digest = None
        self._answer_total = None
        self._answer_active = None
        query = dict(parse.parse_qsl(raw_query, keep_blank_values=True))  # PBS reads the query of every method
        if method == "GET":
            params = {k: str(v) for k, v in {**query, **(data or {})}.items()}
        else:
            # api_send form-encodes without doseq: a list VALUE becomes its repr, which PBS refuses; a body given
            # as a list of pairs repeats a key, and an array property (`group-filter`) keeps every value.
            pairs = parse.parse_qsl(parse.urlencode(data or {}), keep_blank_values=True)
            params = {**query, **dict(pairs)}
            if any(k == "group-filter" for k, _v in pairs):
                params["group-filter"] = [v for k, v in pairs if k == "group-filter"]
            if sum(1 for k, _v in pairs if k == "delete") > 1:  # `delete` is an array too (repeated keys)
                params["delete"] = [v for k, v in pairs if k == "delete"]
        self.calls.append((method, norm, dict(params)))
        if len([part for part in params.get("ns", "").split("/") if part]) > _MAX_NS_DEPTH:
            raise _error(400, method, API_PREFIX + norm, "parameter verification errors: ns: namespace too deep")
        for prefix, only in self._denied:
            if (norm == prefix or norm.startswith(prefix.rstrip("/") + "/")) and only in (None, method):
                raise _error(403, method, API_PREFIX + norm, "permission check failed.")
        known = False
        for pattern, route_method, handler in self._routes:
            found = pattern.fullmatch(norm)
            if not found:
                continue
            known = True
            if route_method == method:
                try:
                    return handler(params=params, **found.groupdict())
                except _Reject as refusal:
                    raise _error(refusal.status, method, API_PREFIX + norm, refusal.detail) from None
        raise _error(404 if not known else 501, method, API_PREFIX + norm, f"Path '{norm}' not found.")

    def pbs(self, conn_row: Any, path: str, query: dict[str, Any] | None = None) -> Any:
        """The signature of the readiness checklist's `_pbs_get`."""
        return self.request("GET", path, query)

    def patch(self, monkeypatch: Any) -> None:
        """Route api_send and the GET helpers of this host here (every app module that imported them);
        other hosts still reach whatever was installed before."""
        fake = self

        def mine(base_url: str) -> bool:
            return (parse.urlsplit(base_url).hostname or "") == fake.host

        def payload_of(path: str, query: dict[str, str] | None) -> dict[str, Any]:
            data = fake.request("GET", path, dict(query or {}))
            body: dict[str, Any] = {"data": data}
            if fake._answer_digest is not None:
                body["digest"] = fake._answer_digest  # PBS puts it at the top level, next to `data`
            if isinstance(data, list) and "/tasks" in path:
                body["total"] = len(data)
            if fake._answer_total is not None:  # a task log: the whole log's line count
                body["total"] = fake._answer_total
            if fake._answer_active is not None:
                body["active"] = fake._answer_active
            return body

        def make(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
            if name == "api_send":

                def send(method, base_url, path, auth_header, *, data=None, timeout=0.0, label="API"):
                    if mine(base_url):
                        return fake.request(method, path, data)
                    return original(method, base_url, path, auth_header, data=data, timeout=timeout, label=label)

                wrapper: Callable[..., Any] = send
            elif name == "api_get_payload":

                def get_payload(base_url, path, auth_header, *, query=None, **kw):
                    if mine(base_url):
                        return payload_of(path, query)
                    return original(base_url, path, auth_header, query=query, **kw)

                wrapper = get_payload
            elif name == "api_get":

                def get(base_url, path, auth_header, *, query=None, **kw):
                    if mine(base_url):
                        return payload_of(path, query)["data"]
                    return original(base_url, path, auth_header, query=query, **kw)

                wrapper = get
            else:

                def get_json(base_url, path, auth_header, *, query=None, label="API", **kw):
                    if mine(base_url):
                        data = payload_of(path, query)["data"]
                        if not isinstance(data, list):
                            raise APIError(f"Unexpected {label} response for {path}")
                        return data
                    return original(base_url, path, auth_header, query=query, label=label, **kw)

                wrapper = get_json
            wrapper.__name__ = name
            wrapper._fake_pbs = True  # type: ignore[attr-defined]
            return wrapper

        for name in ("api_send", "api_get_payload", "api_get", "api_get_json"):
            for module_name, module in list(sys.modules.items()):
                if not (module_name == "app" or module_name.startswith("app.")):
                    continue
                current = getattr(module, name, None)
                if not callable(current):
                    continue
                if getattr(current, "_fake_pbs", False) or getattr(current, "__module__", "") == api_client.__name__:
                    monkeypatch.setattr(module, name, make(name, current))

    # ----- internals ------------------------------------------------------------------

    @staticmethod
    def _strip(path: str) -> str:
        return path[len(API_PREFIX) :] if path.startswith(API_PREFIX) else path

    def _route(self, method: str, pattern: str, handler: Callable[..., Any]) -> None:
        self._routes.append((re.compile(pattern), method, handler))

    def digest(self, file: str) -> str:
        """The SHA-256 of one configuration file as PBS reports it (`prune`, `verify`, `sync`, `datastore`):
        it changes with every change of that file's content."""
        if file == "datastore":
            content: Any = {k: {a: b for a, b in v.items() if a not in _INTERNAL} for k, v in self.datastores.items()}
        else:
            content = self.jobs[file]
        return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()

    def _expect_digest(self, file: str, params: dict[str, str]) -> None:
        """A stale `digest` is refused with the source's text (detect_modified_configuration_file)."""
        if "digest" in params:
            _digest(params["digest"])
            if params["digest"] != self.digest(file):
                raise self._fail(400, "detected modified configuration - file changed by other user? Try again.")

    def _fail(self, status: int, detail: str) -> _Reject:
        return _Reject(status, detail)

    def _store(self, store: str, data: bool = True) -> dict[str, Any]:
        """The datastore; `data=False` for its configuration, which an `offline` store still serves."""
        if store not in self.datastores:
            raise self._fail(400, f"datastore '{store}' does not exist.")
        entry = self.datastores[store]
        mode = str(entry.get("maintenance-mode") or "")
        if data and mode.split(",")[0].removeprefix("type=") == "offline":
            raise self._fail(400, f"datastore '{store}' is in maintenance mode: {mode}")
        return entry

    def _task(self, upid: str) -> dict[str, Any] | None:
        return next((t for t in self.tasks if t["upid"] == upid), None)

    def _check(self, params: dict[str, str], allowed: set[str], required: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        for key in sorted(set(params) - allowed):
            raise self._fail(400, f"parameter verification errors: {key}: schema does not allow additional properties")
        for key in sorted(required - set(params)):
            raise self._fail(400, f"parameter verification errors: {key}: property is missing and it is not optional")

    def _maintenance_blocks_write(self, store: str, entry: dict[str, Any]) -> None:
        mode = str(entry.get("maintenance-mode") or "")
        if mode.split(",")[0].removeprefix("type=") in ("read-only", "offline"):
            raise self._fail(400, f"datastore '{store}' is in maintenance mode: {mode}")

    def _new_task(self, worker_type: str, worker_id: str, effect: Callable[..., None] | None = None) -> dict[str, Any]:
        self._seq += 1
        start = int(self.now.timestamp())
        upid = (
            f"UPID:{self.node}:{0x1000 + self._seq:08X}:{0x2000 + self._seq:08X}:{self._seq:08X}:{start:08X}:"
            f"{worker_type}:{_escape(worker_id)}:{self.authid}:"
        )
        task: dict[str, Any] = {
            "upid": upid,
            "node": self.node,
            "pid": 0x1000 + self._seq,
            "pstart": 0x2000 + self._seq,
            "starttime": start,
            "user": self.authid,
            "worker_type": worker_type,
            "worker_id": worker_id,
            "_seq": self._seq,
        }
        if effect:
            task["_effect"] = effect
        self.tasks.append(task)
        return task

    @staticmethod
    def _public(task: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in task.items() if not k.startswith("_")}

    # ----- handlers -------------------------------------------------------------------

    def _version(self, params: dict[str, str]) -> Any:
        return dict(self.version)

    def _time(self, params: dict[str, str], node: str) -> Any:
        """The node's clock and timezone (`localtime` is the epoch shifted by the zone's offset, as PBS does)."""
        from zoneinfo import ZoneInfo

        stamp = int(self.now.timestamp())
        offset = self.now.astimezone(ZoneInfo(self.timezone)).utcoffset()
        return {"time": stamp, "localtime": stamp + int(offset.total_seconds()), "timezone": self.timezone}

    def _permissions(self, params: dict[str, str]) -> Any:
        path = params.get("path")
        return {path: self.permissions[path]} if path in self.permissions else {}

    def _tasks_list(self, params: dict[str, str], node: str) -> Any:
        rows = list(self.tasks)
        if _bool("running", params.get("running", "0")):
            rows = [t for t in rows if "endtime" not in t]
        if _bool("errors", params.get("errors", "0")):
            rows = [t for t in rows if "endtime" in t and t["status"] != "OK"]
        if "since" in params:
            rows = [t for t in rows if t["starttime"] >= _int("since", params["since"])]
        if "until" in params:
            rows = [t for t in rows if t["starttime"] <= _int("until", params["until"])]
        if "typefilter" in params:
            rows = [t for t in rows if params["typefilter"] in t["worker_type"]]
        if "userfilter" in params:
            rows = [t for t in rows if params["userfilter"] in t["user"]]
        if "store" in params:
            rows = [
                t for t in rows if t["worker_id"] == params["store"] or t["worker_id"].startswith(params["store"] + ":")
            ]
        rows.sort(key=lambda t: (t["starttime"], t["_seq"]), reverse=True)
        start = _int("start", params.get("start", "0"), 0)
        limit = _int("limit", params.get("limit", "50"), 0)
        rows = rows[start:]
        return [self._public(t) for t in (rows[:limit] if limit else rows)]

    def _task_status(self, params: dict[str, str], node: str, upid: str) -> Any:
        upid = parse.unquote(upid)  # the client sends the UPID as one percent-encoded path segment
        task = self._task(upid)
        if task is None:
            raise self._fail(400, f"no such task '{upid}'")
        out = {
            "upid": upid,
            "node": task["node"],
            "pid": task["pid"],
            "pstart": task["pstart"],
            "starttime": task["starttime"],
            "type": task["worker_type"],
            "id": task["worker_id"],
            "user": task["user"],
            "status": "stopped" if "endtime" in task else "running",
        }
        if "endtime" in task:
            out["endtime"] = task["endtime"]
            out["exitstatus"] = task["status"]
        return out

    def _task_log(self, params: dict[str, str], node: str, upid: str) -> Any:
        upid = parse.unquote(upid)  # the client sends the UPID as one percent-encoded path segment
        task = self._task(upid)
        if task is None:
            raise self._fail(400, f"no such task '{upid}'")
        # PBS (api2/node/tasks.rs read_task_log): `start` skips lines, `limit` caps them (default 50), the
        # answer's `total` is the log's line count and, with test-status, `active` whether the task still runs.
        texts = [f"starting {task['worker_type']}", *task.get("_log", [])]
        if "endtime" in task:
            texts.append("TASK OK" if task["status"] == "OK" else f"TASK ERROR: {task['status']}")
        start = _int("start", params.get("start", "0"), 0)
        limit = _int("limit", params.get("limit", "50"), 0)
        self._answer_total = len(texts)
        self._answer_active = "endtime" not in task if _bool("test-status", params.get("test-status", "0")) else None
        return [{"n": i + 1, "t": text} for i, text in enumerate(texts) if start <= i < start + limit]

    def _task_abort(self, params: dict[str, str], node: str, upid: str) -> Any:
        upid = parse.unquote(upid)  # the client sends the UPID as one percent-encoded path segment
        task = self._task(upid)
        if task is None:
            raise self._fail(400, f"no such task '{upid}'")
        if task["user"] != self.authid:  # the caller (`authid`) may abort only its own tasks (no Sys.Modify)
            raise self._fail(403, "permission check failed.")
        if "endtime" not in task:
            task["endtime"] = int(self.now.timestamp())
            # seen live: an aborted sync job run ends with "sync aborted"; other kinds: a guess
            task["status"] = "sync aborted" if task["worker_type"] == "syncjob" else "Error: aborted"
            task.pop("_effect", None)  # an aborted task applies nothing
        return None

    # -- GC

    def _gc_status(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        out: dict[str, Any] = {"store": store}
        if entry.get("gc-schedule"):
            out["schedule"] = entry["gc-schedule"]
        out.update(entry["gc"])
        return out

    def _gc_start(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        self._check(params, set())
        self._maintenance_blocks_write(store, entry)
        if any(
            t["worker_type"] == "garbage_collection" and t["worker_id"] == store and "endtime" not in t
            for t in self.tasks
        ):
            raise self._fail(400, "garbage collection already running")

        def done(task: dict[str, Any], ok: bool) -> None:
            entry["gc"] = {
                "last-run-endtime": task["endtime"],
                "last-run-state": task["status"],
                "duration": task["endtime"] - task["starttime"],
                "upid": task["upid"],
            }

        return self._new_task("garbage_collection", store, done)["upid"]

    # -- verify

    def _verify(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        self._check(params, _VERIFY_PARAMS)
        ns = params.get("ns", "")
        btype, bid, btime = params.get("backup-type"), params.get("backup-id"), params.get("backup-time")
        if btype is not None and btype not in _BACKUP_TYPES:
            raise self._fail(400, "parameter verification errors: backup-type: value is not a valid backup type")
        for key, (low, high) in _RANGES.items():
            if key in params:
                _int(key, params[key], low, high)
        stamp = _int("backup-time", btime, 1) if btime is not None else None
        ignore = _bool("ignore-verified", params.get("ignore-verified", "1"))
        max_depth = _int("max-depth", params.get("max-depth", "7"), 0, 7)
        if (btype, bid, stamp) == (None, None, None):
            worker_type, worker_id = "verify", (store if not ns else f"{store}:{ns}")
        elif btype and bid and stamp is None:
            # Root namespace seen live (PBS 4.2): no empty ns part. A nested namespace: source, not seen.
            worker_type, worker_id = "verify_group", f"{store}:{ns + '/' if ns else ''}{btype}/{bid}"
        elif btype and bid and stamp is not None:
            worker_type = "verify_snapshot"
            worker_id = f"{store}:{ns + '/' if ns else ''}{btype}/{bid}/{stamp:08X}"
            if not any(
                s["ns"] == ns and (s["backup-type"], s["backup-id"], s["backup-time"]) == (btype, bid, stamp)
                for s in entry["snapshots"]
            ):
                raise self._fail(400, "snapshot does not exist")
        else:
            raise self._fail(400, "parameters do not specify a backup group or snapshot")

        outdated = _int("outdated-after", params["outdated-after"], 0) if "outdated-after" in params else None

        def in_scope(snap: dict[str, Any]) -> bool:
            if snap["ns"] != ns and not (max_depth and snap["ns"].startswith(ns + "/" if ns else "")):
                return False
            if btype and (snap["backup-type"], snap["backup-id"]) != (btype, bid):
                return False
            if stamp is not None and snap["backup-time"] != stamp:
                return False
            # PBS's verify filter, at every scope (a named snapshot too): any stored state, ok or failed,
            # skips the snapshot silently while ignore-verified is on and outdated-after is unset, or
            # while the last verify is younger than outdated-after days.
            last = snap.get("verification")
            if ignore and last:
                if outdated is None:
                    return False
                # PBS: verified again only when floor(elapsed days) > outdated-after (a boundary of exactly N days
                # and a fraction does not count yet).
                if int((self.now.timestamp() - snap.get("_verified_at", 0)) // 86400) <= outdated:
                    return False
            return True

        def done(task: dict[str, Any], ok: bool) -> None:
            failed = task.get("_failed")
            for snap in entry["snapshots"]:
                if in_scope(snap):
                    bad = (not ok) if failed is None else snap["backup-time"] in failed
                    self._write_verification(snap, "failed" if bad else "ok", task)

        task = self._new_task(worker_type, worker_id, done)
        task["_store"] = store
        return task["upid"]

    # -- prune

    def _prune(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        self._check(params, _PRUNE_PARAMS, {"backup-type", "backup-id"})
        self._maintenance_blocks_write(store, entry)
        btype, bid, ns = params["backup-type"], params["backup-id"], params.get("ns", "")
        if btype not in _BACKUP_TYPES:
            raise self._fail(400, "parameter verification errors: backup-type: value is not a valid backup type")
        keep = {k: _int(k, params[k], 1) for k in KEEP_KEYS if k in params}
        dry_run = _bool("dry-run", params.get("dry-run", "0"))
        use_task = _bool("use-task", params.get("use-task", "0"))
        group = sorted(
            (s for s in entry["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"]) == (ns, btype, bid)),
            key=lambda s: s["backup-time"],
            reverse=True,
        )
        marks = self._marks(group, keep)
        results = []
        for snap in sorted(group, key=lambda s: s["backup-time"]):
            row: dict[str, Any] = {
                "backup-type": btype,
                "backup-id": bid,
                "backup-time": snap["backup-time"],
                "keep": marks[snap["backup-time"]],
                "protected": snap["protected"],
            }
            if ns and dry_run:
                row["ns"] = ns  # source: only the dry-run rows carry the namespace
            results.append(row)
        if dry_run:
            return results  # PBS returns before it opens a task
        doomed = {r["backup-time"] for r in results if not r["keep"]}

        def remove() -> None:
            entry["snapshots"] = [
                s
                for s in entry["snapshots"]
                if not ((s["ns"], s["backup-type"], s["backup-id"]) == (ns, btype, bid) and s["backup-time"] in doomed)
            ]

        worker_id = f"{store}:{ns}:{btype}/{bid}"
        if use_task:
            return self._new_task("prune", worker_id, lambda task, ok: remove())["upid"]
        remove()
        task = self._new_task("prune", worker_id)  # the synchronous prune is a task too, finished at once
        task["endtime"] = task["starttime"]
        task["status"] = "OK"
        return results

    @staticmethod
    def _marks(group: list[dict[str, Any]], keep: dict[str, int], tz: Any = UTC) -> dict[int, bool]:
        """Which snapshots (newest first in `group`) the retention keeps. No keep-* keeps all. As PBS's
        `compute_prune_info` / `mark_selections` (pbs-datastore src/prune.rs): per option the periods already
        holding a KEPT snapshot are skipped; the newest of each new period is kept up to N (then the option stops);
        further snapshots of a chosen period are marked REMOVE and every later option skips any marked snapshot.
        Protected snapshots are always kept and take no slot. Periods in `tz` (PBS: local time; UTC here)."""
        if not keep:
            return {s["backup-time"]: True for s in group}
        formats = {
            "keep-last": None,
            "keep-hourly": "%Y/%m/%d/%H",
            "keep-daily": "%Y/%m/%d",
            "keep-weekly": "%G/%V",
            "keep-monthly": "%Y/%m",
            "keep-yearly": "%Y",
        }
        mark: dict[int, str] = {}
        for option, fmt in formats.items():
            if option not in keep:
                continue

            def select(snap: dict[str, Any], fmt: str | None = fmt) -> str:
                if fmt is None:
                    return str(snap["backup-time"])
                return datetime.fromtimestamp(snap["backup-time"], tz).strftime(fmt)

            already = {select(s) for s in group if mark.get(s["backup-time"]) == "keep"}
            chosen: set[str] = set()
            for snap in group:
                stamp = snap["backup-time"]
                if stamp in mark:
                    continue
                if snap["protected"]:
                    mark[stamp] = "protected"
                    continue
                period = select(snap)
                if period in already:
                    continue
                if period not in chosen:
                    if len(chosen) >= keep[option]:
                        break
                    chosen.add(period)
                    mark[stamp] = "keep"
                else:
                    mark[stamp] = "remove"
        return {s["backup-time"]: s["protected"] or mark.get(s["backup-time"]) == "keep" for s in group}

    # -- protection (schema + source: PUT/GET /admin/datastore/{store}/protected)

    def _snapshot_of(self, store: str, params: dict[str, str], required: set[str]) -> dict[str, Any]:
        entry = self._store(store)
        self._check(
            params,
            {"ns", "backup-type", "backup-id", "backup-time"} | required,
            {"backup-type", "backup-id", "backup-time"} | required,
        )
        btype, bid = params["backup-type"], params["backup-id"]
        if btype not in _BACKUP_TYPES:
            raise self._fail(400, "parameter verification errors: backup-type: value is not a valid backup type")
        stamp, ns = _int("backup-time", params["backup-time"], 1), params.get("ns", "")
        for snap in entry["snapshots"]:
            if (snap["ns"], snap["backup-type"], snap["backup-id"], snap["backup-time"]) == (ns, btype, bid, stamp):
                return snap
        when = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        raise self._fail(400, f"snapshot {btype}/{bid}/{when} does not exist!")  # source: update_protection

    def _protection_put(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        snap = self._snapshot_of(store, params, {"protected"})
        self._maintenance_blocks_write(store, entry)
        snap["protected"] = _bool("protected", params["protected"])
        return None

    def _protection_get(self, params: dict[str, str], store: str) -> Any:
        # The schema says `returns: null`; the source returns the flag (a bool). The fake follows the source.
        return bool(self._snapshot_of(store, params, set())["protected"])

    # -- notes (schema: GET/PUT /admin/datastore/{store}/notes; the listing shows their first line as `comment`)

    def _notes_put(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        snap = self._snapshot_of(store, params, {"notes"})
        self._maintenance_blocks_write(store, entry)
        snap["_notes"] = params["notes"]
        first = params["notes"].splitlines()[0] if params["notes"] else ""
        snap.pop("comment", None)
        if first:
            snap["comment"] = first
        return None

    def _notes_get(self, params: dict[str, str], store: str) -> Any:
        snap = self._snapshot_of(store, params, set())
        return snap.get("_notes", snap.get("comment", ""))

    # -- listings

    def _groups(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        self._check(params, {"ns"})
        ns = params.get("ns", "")
        known = {""} | set(entry.get("namespaces", set())) | {n for n, _t, _i in entry["groups"]}
        if ns not in known and not any(k.startswith(ns + "/") for k in known):
            raise self._fail(400, f"namespace '{ns}' does not exist")  # guess of the text; 400 as a lookup error
        out = []
        for (g_ns, btype, bid), info in sorted(entry["groups"].items()):
            snaps = [s for s in entry["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"]) == (g_ns, btype, bid)]
            if g_ns != ns or not snaps:
                continue
            out.append(
                {
                    "backup-type": btype,
                    "backup-id": bid,
                    "backup-count": len(snaps),
                    "last-backup": max(s["backup-time"] for s in snaps),
                    "files": ["index.json.blob"],
                    "owner": info["owner"],
                }
            )
        return out

    def _snapshots(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store)
        self._check(params, {"ns", "backup-type", "backup-id"})
        ns = params.get("ns", "")
        out = []
        for snap in entry["snapshots"]:
            if snap["ns"] != ns:
                continue
            if "backup-type" in params and snap["backup-type"] != params["backup-type"]:
                continue
            if "backup-id" in params and snap["backup-id"] != params["backup-id"]:
                continue
            out.append({k: v for k, v in snap.items() if k != "ns" and not k.startswith("_")})
        return out

    def _namespaces(self, params: dict[str, str], store: str) -> Any:
        """`GET /admin/datastore/{store}/namespace`: every namespace with its parents, the root included, as
        rows `{"ns": ...}` (the shape app.services.pbs.fetch_pbs_namespaces reads)."""
        entry = self._store(store)
        self._check(params, {"parent", "max-depth"})
        found = {""} | set(entry.get("namespaces", set())) | {ns for ns, _t, _i in entry["groups"]}
        for ns in list(found):
            parts = ns.split("/") if ns else []
            found |= {"/".join(parts[:i]) for i in range(1, len(parts))}
        return [{"ns": ns} for ns in sorted(found)]

    # -- configuration

    def _ds_public(self, store: str) -> dict[str, Any]:
        entry = self.datastores[store]
        return {"name": store, **{k: v for k, v in entry.items() if k not in _INTERNAL}}

    def _ds_list(self, params: dict[str, str]) -> Any:
        self._answer_digest = self.digest("datastore")
        return [self._ds_public(s) for s in self.datastores]

    def _ds_get(self, params: dict[str, str], store: str) -> Any:
        self._store(store, data=False)
        self._answer_digest = self.digest("datastore")
        return self._ds_public(store)

    def _ds_put(self, params: dict[str, str], store: str) -> Any:
        entry = self._store(store, data=False)
        self._check(params, _DS_PARAMS | {"delete", "digest"})
        deletions = self._deletions(params, _DS_DELETABLE)
        self._expect_digest("datastore", params)
        if "maintenance-mode" in params:
            kind = params["maintenance-mode"].split(",")[0].removeprefix("type=")
            if kind not in _MAINTENANCE_TYPES:
                raise self._fail(400, "parameter verification errors: maintenance-mode: invalid maintenance type")
        if "digest" in params:
            _digest(params["digest"])
        changes = {
            k: (_calendar(k, v) if k in _SCHEDULE_KEYS else self._typed(k, v))
            for k, v in params.items()
            if k not in ("delete", "digest")
        }
        entry.update(changes)
        for key in deletions:
            entry.pop(key, None)
        return None

    def _deletions(self, params: dict[str, str], allowed: set[str]) -> list[str]:
        if "delete" not in params:
            return []
        values = params["delete"] if isinstance(params["delete"], list) else [params["delete"]]
        for value in values:
            if value not in allowed:
                raise self._fail(400, f"parameter verification errors: delete: '{value}' is not a deletable property")
        return list(values)

    def _typed(self, key: str, value: Any) -> Any:
        if key == "group-filter":
            values = value if isinstance(value, list) else [value]
            for item in values:
                if not isinstance(item, str) or not _GROUP_FILTER.match(item):
                    raise self._fail(400, f"parameter verification errors: group-filter: invalid filter {item!r}")
            return list(values)
        if key == "owner" and not re.fullmatch(r"[^\s:!@]+@[^\s:!]+(![A-Za-z0-9_.-]+)?", str(value)):
            raise self._fail(400, "parameter verification errors: owner: value does not match the regex pattern")
        if key in _BOOL_KEYS:
            return _bool(key, value)
        if key in _INT_KEYS:
            low, high = _RANGES.get(key, (1 if key in KEEP_KEYS else 0, None))
            return _int(key, value, low, high)
        if key in _SCHEDULE_KEYS:
            return _calendar(key, value)
        if key == "store":
            return _name(key, value)
        return value

    def _job_list(self, params: dict[str, str], kind: str) -> Any:
        self._check(params, {"sync-direction"} if kind == "sync" else set())
        self._answer_digest = self.digest(kind)
        jobs = [dict(job) for job in self.jobs[kind].values()]
        if kind == "sync":  # schema: `sync-direction` (pull | push | all), default pull
            wanted = params.get("sync-direction", "pull")
            if wanted not in ("pull", "push", "all"):
                raise self._fail(400, "parameter verification errors: sync-direction: value is not one of the enum")
            jobs = [j for j in jobs if wanted == "all" or str(j.get("sync-direction") or "pull") == wanted]
        return jobs

    def _job_create(self, params: dict[str, str], kind: str) -> Any:
        self._check(params, _JOB_PARAMS[kind], _JOB_REQUIRED[kind])
        if params["id"] in self.jobs[kind]:
            raise self._fail(400, f"{kind} job '{params['id']}' already exists")
        _name("id", params["id"])
        _name("store", params["store"])
        self._store(params["store"], data=False)
        self.jobs[kind][params["id"]] = {k: self._typed(k, v) for k, v in params.items()}
        return None

    def _job(self, kind: str, job: str) -> dict[str, Any]:
        if job not in self.jobs[kind]:
            # A plain error of the config lookup: HTTP 400, not 404 (the exact text is a guess).
            raise self._fail(400, f"no such entry '{job}'")
        return self.jobs[kind][job]

    def _job_get(self, params: dict[str, str], kind: str, job: str) -> Any:
        found = dict(self._job(kind, job))
        self._answer_digest = self.digest(kind)
        return found

    def _job_put(self, params: dict[str, str], kind: str, job: str) -> Any:
        config = self._job(kind, job)
        self._check(params, (_JOB_PARAMS[kind] - {"id"}) | {"delete", "digest"})
        deletions = self._deletions(params, _JOB_DELETABLE[kind])
        self._expect_digest(kind, params)
        changes = {k: self._typed(k, v) for k, v in params.items() if k not in ("delete", "digest")}
        config.update(changes)
        for key in deletions:
            config.pop(key, None)
        return None

    def _job_delete(self, params: dict[str, str], kind: str, job: str) -> Any:
        self._job(kind, job)
        self._check(params, {"digest"})
        self._expect_digest(kind, params)
        del self.jobs[kind][job]
        return None

    # -- remotes and sync job runs (stage 4)

    def _remote_list(self, params: dict[str, str]) -> Any:
        self._check(params, set())
        return [{"name": name, "host": host, "auth-id": "sync@pbs"} for name, (_src, host) in self.remotes.items()]

    def _sync_run(self, params: dict[str, str], job: str) -> Any:
        """`POST /admin/sync/{id}/run`: a running `syncjob` task, worker id `remote:remote-store:store:ns:job-id`
        (source server/sync.rs `do_sync_job`), started as the CALLER (`authid`). The pull happens at `finish`."""
        self._check(params, set())
        config = self._job("sync", job)
        if any(t["worker_type"] == "syncjob" and t["worker_id"].endswith(f":{job}") and "endtime" not in t
               for t in self.tasks):  # fmt: skip
            raise self._fail(400, f"unable to start job - job 'syncjob/{job}' is already running")
        worker_id = (
            f"{config.get('remote') or '-'}:{config['remote-store']}:{config['store']}:{config.get('ns') or ''}:{job}"
        )
        snapshot = dict(config)  # the job as it was when the run started
        task = self._new_task("syncjob", worker_id, lambda task, ok: self._pull(task, snapshot) if ok else None)
        return task["upid"] if self.run_answer == "upid" else None

    @staticmethod
    def _filters_allow(filters: list[str] | None, btype: str, bid: str) -> bool:
        """PBS's `apply_filters` (pbs-api-types): no include filter = every group; an exclude always wins."""
        if not filters:
            return True

        def hit(rule: str) -> bool:
            kind, _, value = rule.partition(":")
            if kind == "type":
                return value == btype
            if kind == "group":
                return value == f"{btype}/{bid}"
            return re.search(value, f"{btype}/{bid}") is not None  # regex

        includes = [f for f in filters if not f.startswith("exclude:")]
        excludes = [f.removeprefix("exclude:") for f in filters if f.startswith("exclude:")]
        if any(hit(f) for f in excludes):
            return False
        return not includes or any(hit(f) for f in includes)

    def _pull(self, task: dict[str, Any], config: dict[str, Any]) -> None:
        """What a pull job run does (source server/pull.rs, PBS 4.1): per source group in `remote-ns` (and below,
        down to `max-depth`; absent = full depth) that the group filters let through: the local group must be
        owned by EXACTLY the job's owner (absent = root@pam), else "owner check failed" and the run ends with
        errors; a new group gets the job's owner. Of the group's snapshots, first `verified-only` and
        `encrypted-only` filter, then `transfer-last` keeps the newest N; nothing older than the newest local
        snapshot is copied (that one is re-synced). A copy carries the source's verification, never `protected`."""
        source, _host = self.remotes[config["remote"]]
        src = source.datastores[config["remote-store"]]
        dst = self.datastores[config["store"]]
        remote_ns, ns = str(config.get("remote-ns") or ""), str(config.get("ns") or "")
        depth = int(config["max-depth"]) if "max-depth" in config else 7
        owner = str(config.get("owner") or _ROOT_OWNER)
        errors = False
        groups = sorted({(s["ns"], s["backup-type"], s["backup-id"]) for s in src["snapshots"]})
        for g_ns, btype, bid in groups:
            if g_ns != remote_ns and not (remote_ns == "" or g_ns.startswith(remote_ns + "/")):
                continue
            rest = g_ns[len(remote_ns) :].strip("/")
            if len(rest.split("/") if rest else []) > depth:
                continue
            if not self._filters_allow(config.get("group-filter"), btype, bid):
                continue
            target_ns = "/".join(p for p in (ns, rest) if p)
            key = (target_ns, btype, bid)
            existing = dst["groups"].get(key)
            if existing is not None and any(
                (s["ns"], s["backup-type"], s["backup-id"]) == key for s in dst["snapshots"]
            ):
                if existing["owner"] != owner:
                    errors = True  # "sync group … failed - owner check failed (A != B)"
                    continue
            else:
                dst["groups"][key] = {"owner": owner}
            rows = sorted(
                (s for s in src["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"]) == (g_ns, btype, bid)),
                key=lambda s: s["backup-time"],
            )
            if config.get("verified-only"):
                rows = [s for s in rows if (s.get("verification") or {}).get("state") == "ok"]
            if config.get("encrypted-only"):
                rows = [s for s in rows if any(f.get("crypt-mode") == "encrypt" for f in s["files"])]
            local = [s["backup-time"] for s in dst["snapshots"] if (s["ns"], s["backup-type"], s["backup-id"]) == key]
            last = max(local, default=None)
            cutoff = max(0, len(rows) - int(config["transfer-last"])) if config.get("transfer-last") else 0
            for pos, snap in enumerate(rows):
                stamp = snap["backup-time"]
                if last is not None and last > stamp:
                    continue
                if pos < cutoff and last != stamp:
                    continue
                if stamp in local:
                    continue  # re-synced: nothing changes in the fake
                copy = {k: v for k, v in snap.items() if not k.startswith("_")}
                copy.update({"ns": target_ns, "protected": False, "owner": owner})
                dst["snapshots"].append(copy)
        if errors and task["status"] == "OK":
            task["status"] = "sync failed with some errors."
