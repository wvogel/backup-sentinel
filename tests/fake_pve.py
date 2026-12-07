"""A minimal fake Proxmox VE for the conductor's one PVE writer (task 9d).

It answers exactly the calls docs/conductor-pve-api.md lists, with the rules marked "schema" or "source" there:

- `GET /storage/{storage}`: the storage's config with `storage` and the config file's `digest` IN the data
  (PVE puts it there for a storage, unlike PBS); an unknown storage is a 500 "storage '<id>' does not exist".
- `PUT /storage/{storage}`: the properties of that storage's TYPE only (a `pbs` storage: the schema's list),
  `delete`, `digest`; an unknown parameter is a 400; a stale digest is a 400; the change MERGES (what is not
  sent stays). `prune-backups` is checked as the schema's property string (`keep-all` conflicts with others).
- `GET /cluster/backup/{id}`: the job's config with `id` (no digest: PVE has none for a backup job), its
  `prune-backups` as a JSON OBJECT with string values (seen live, PVE 9; a storage's comes as a string); an
  unknown job is a 400 "Parameter verification failed. id: No such job '<id>'" (source read_job); a PUT or
  DELETE of an unknown job a 500 "no such vzdump job" (source update_job).
- `PUT /cluster/backup/{id}`: the schema's parameters, `delete`, no `digest` (the schema has none: a 400);
  the change MERGES (pve-manager `update_job`: `$job->{$k} = $param->{$k}` per sent key, the rest kept).
- `GET /access/permissions` (optional `path`): `{path: {privilege: propagate}}` from `self.permissions`.

Stage 3 (backups; docs/conductor-pve-api.md, section "Stage 3"): nodes, guests and tasks.

- `POST /nodes/{node}/vzdump`: exactly `_VZDUMP_PARAMS`; `performance`/`bwlimit` need `Sys.Modify` on `/`
  (source `assert_param_permission_common`); `notification-mode=none` is a 400 on a node below PVE 9; a guest on
  another node answers `"OK"` and starts nothing (source); a vzdump WITHOUT `remove` prunes the group by the
  storage's `prune-backups` (recorded in `self.prunes`: the trap for a writer that forgets `remove=0`); a locked
  guest's task ends `job errors`, a task started while another vzdump runs on the node ends with the lock timeout.
- `GET /nodes/{node}/tasks`, `GET /nodes/{node}/tasks/{upid}/status`, `DELETE /nodes/{node}/tasks/{upid}` (owner,
  else `Sys.Modify` on `/nodes/{node}`), `GET /cluster/resources`, `GET|POST /cluster/backup`,
  `DELETE /cluster/backup/{id}`, `GET /cluster/jobs/schedule-analyze` (the calendar forms Backup Sentinel writes),
  `GET /nodes/{node}/time`, `GET /version`.
- Job configs answer as seen live (PVE 9.2): `enabled` 0/1, `fleecing` and `performance` as JSON objects.

    fake = FakePve("pve-berlin.example.com")
    fake.add_storage("pbs-a", "pbs", **{"prune-backups": "keep-last=3"})
    fake.add_job("backup-1", storage="pbs-a", schedule="21:00", vmid="100")
    fake.patch(monkeypatch)
    fake.calls  # [(method, path, params), ...]
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from urllib import parse
from zoneinfo import ZoneInfo

from app.services import api_client
from app.services.api_client import APIError

API_PREFIX = "/api2/json"
_KEEP = ("keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly")
# PUT /storage/{storage}, type pbs (schema: the `pbs` instance of the oneOf).
_PBS_STORAGE_PARAMS = {
    "content",
    "disable",
    "encryption-key",
    "fingerprint",
    "master-pubkey",
    "max-protected-backups",
    "namespace",
    "nodes",
    "password",
    "port",
    "prune-backups",
    "username",
}
# PUT /cluster/backup/{id} (schema; no `digest`).
_JOB_PARAMS = {
    "all", "bwlimit", "comment", "compress", "delete", "dow", "dumpdir", "enabled", "exclude", "exclude-path",
    "fleecing", "id", "ionice", "lockwait", "mailnotification", "mailto", "mode", "node", "notes-template",
    "notification-mode", "pbs-change-detection-mode", "performance", "pigz", "pool", "protected",
    "prune-backups", "quiet", "remove", "repeat-missed", "schedule", "script", "starttime", "stdexcludes", "stop",
    "stopwait", "storage", "tmpdir", "vmid", "zstd",
}  # fmt: skip
# POST /nodes/{node}/vzdump: what Backup Sentinel may send (a narrower set than the schema on purpose: anything else, e.g.
# `job-id`, `ionice`, `prune-backups`, `all`, `stop`, is a 400 here, so a test catches a writer that sends it).
_VZDUMP_PARAMS = {
    "vmid", "storage", "mode", "remove", "fleecing", "lockwait", "notification-mode", "notes-template",
    "performance", "bwlimit",
}  # fmt: skip
_NOTIFICATION_MODES = ("auto", "legacy-sendmail", "notification-system", "none")
_LOCK_TIMEOUT = "can't acquire lock '/var/run/vzdump.lock' - got timeout"
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HM = r"(?P<h>\d{1,2}):(?P<m>\d{2})"
# The calendar forms the fake evaluates (pve_cal.adoc; the ones Backup Sentinel writes and the ones seen on real jobs).
_CALENDAR = (
    re.compile(rf"{_HM}"),
    re.compile(rf"(?P<wd>{'|'.join(_WEEKDAYS)}) {_HM}"),
    re.compile(rf"(?P<y>\d{{4}})-(?P<mo>\d{{2}})-(?P<d>\d{{2}}) {_HM}"),
    re.compile(rf"(?P<y>\d{{4}})-(?P<mo>\d{{2}})-(?P<d>\d{{2}})\.\.(?P<d2>\d{{2}}) {_HM}"),
    re.compile(
        rf"(?P<wd>{'|'.join(_WEEKDAYS)}) (?P<y>\d{{4}})-(?P<mo>\d{{2}})-(?P<d>\d{{2}})\.\.(?P<d2>\d{{2}}) {_HM}"
    ),
)


class _Reject(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _error(status: int, method: str, path: str, detail: str) -> APIError:
    error = APIError(f"PVE API returned HTTP {status} for {method} {path}: {detail}")
    error.status = status
    return error


def check_prune_backups(text: str) -> None:
    """The schema's `prune-backups` property string: keep-all=<1|0>, keep-*=<N> (N >= 0); keep-all conflicts with
    every other option when true."""
    seen: dict[str, str] = {}
    for part in str(text).split(","):
        key, sep, value = part.strip().partition("=")
        if not sep or key not in ("keep-all", *_KEEP) or key in seen:
            raise _Reject(400, f"prune-backups: invalid format - unknown or repeated option '{part}'")
        if key == "keep-all" and value not in ("0", "1"):
            raise _Reject(400, "prune-backups: keep-all: type check ('boolean') failed")
        if key != "keep-all" and not re.fullmatch(r"\d+", value):
            raise _Reject(400, f"prune-backups: {key}: type check ('integer') failed")
        seen[key] = value
    if seen.get("keep-all") == "1" and len(seen) > 1:
        raise _Reject(400, "prune-backups: keep-all cannot be set together with other options")


class FakePve:
    def __init__(self, host: str) -> None:
        self.host = host
        self.storages: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        # Effective privileges per ACL path, as /access/permissions answers them (the value is the propagate bit).
        self.permissions: dict[str, dict[str, int]] = {
            "/": {"Sys.Audit": 1, "Sys.Modify": 1},
            "/storage": {"Datastore.Allocate": 1, "Datastore.Audit": 1},
        }
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.answer_total: int | None = None  # the `total` of the last task log answer (next to `data`)
        self._denied: list[tuple[str, str | None]] = []
        self.fail_next: dict[str, APIError] = {}  # method -> raised once (e.g. a timeout without status)
        # Stage 3: the cluster's nodes, guests and tasks, the caller's user and a clock of its own.
        self.now = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
        self.nodes: dict[str, dict[str, Any]] = {}
        self.guests: dict[int, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.token_user = "backup-sentinel@pve!sentinel"
        self.prunes: list[tuple[str, int, str]] = []  # (storage, vmid, rule) a vzdump without remove=0 pruned by
        # Called with (method, path, params) before a call is answered (a test looks at the database at that moment).
        self.before: list[Callable[[str, str, dict[str, Any]], None]] = []
        self._seq = 0
        self._routes: list[tuple[re.Pattern[str], str, Callable[..., Any]]] = [
            (re.compile(r"/storage"), "GET", self._storage_list),
            (re.compile(r"/storage/(?P<storage>[^/]+)"), "GET", self._storage_get),
            (re.compile(r"/storage/(?P<storage>[^/]+)"), "PUT", self._storage_put),
            (re.compile(r"/cluster/backup"), "GET", self._job_list),
            (re.compile(r"/cluster/backup"), "POST", self._job_create),
            (re.compile(r"/cluster/backup/(?P<job>[^/]+)"), "GET", self._job_get),
            (re.compile(r"/cluster/backup/(?P<job>[^/]+)"), "PUT", self._job_put),
            (re.compile(r"/cluster/backup/(?P<job>[^/]+)"), "DELETE", self._job_delete),
            (re.compile(r"/cluster/jobs/schedule-analyze"), "GET", self._schedule_analyze),
            (re.compile(r"/cluster/resources"), "GET", self._resources),
            (re.compile(r"/access/permissions"), "GET", self._permissions),
            (re.compile(r"/version"), "GET", self._version),
            (re.compile(r"/nodes/(?P<node>[^/]+)/time"), "GET", self._time),
            (re.compile(r"/nodes/(?P<node>[^/]+)/vzdump"), "POST", self._vzdump),
            (re.compile(r"/nodes/(?P<node>[^/]+)/vzdump/defaults"), "GET", self._vzdump_defaults),
            (re.compile(r"/nodes/(?P<node>[^/]+)/tasks"), "GET", self._tasks_list),
            (re.compile(r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)/status"), "GET", self._task_status),
            (re.compile(r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)/log"), "GET", self._task_log),
            (re.compile(r"/nodes/(?P<node>[^/]+)/tasks/(?P<upid>[^/]+)"), "DELETE", self._task_abort),
        ]

    # ----- set-up --------------------------------------------------------------------

    def add_storage(self, storage: str, kind: str = "pbs", **config: Any) -> None:
        self.storages[storage] = {"type": kind, "content": "backup", **config}

    def add_job(self, job_id: str, **config: Any) -> None:
        self.jobs[job_id] = {"type": "vzdump", "enabled": 1, **config}

    def add_legacy_job(self, job_id: str, **config: Any) -> None:
        """A job of the old `/etc/pve/vzdump.cron`: listed and readable, but its GET carries no `type`; a PUT would
        rewrite it into jobs.cfg (PVE `update_job`)."""
        self.jobs[job_id] = {"_legacy": True, "enabled": 1, **config}

    def add_node(self, name: str, *, timezone: str = "Europe/Berlin", version: str = "9.0.3") -> None:
        self.nodes[name] = {"timezone": timezone, "version": version}

    def add_guest(
        self,
        vmid: int,
        node: str,
        *,
        kind: str = "qemu",
        template: bool = False,
        lock: str | None = None,
        name: str = "",
    ) -> None:
        self.guests[vmid] = {
            "node": node,
            "type": kind,
            "template": template,
            "lock": lock,
            "name": name or f"guest{vmid}",
        }

    def move_guest(self, vmid: int, node: str) -> None:
        self.guests[vmid]["node"] = node

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def _new_task(self, node: str, vmid: int | None, user: str, outcome: str | None = None) -> str:
        self._seq += 1
        start = int(self.now.timestamp())
        pid, pstart = 0x4000 + self._seq, 0x8000 + self._seq
        upid = f"UPID:{node}:{pid:08X}:{pstart:08X}:{start:08X}:vzdump:{'' if vmid is None else vmid}:{user}:"
        self.tasks[upid] = {
            "upid": upid,
            "node": node,
            "pid": pid,
            "pstart": pstart,
            "starttime": start,
            "type": "vzdump",
            "id": "" if vmid is None else str(vmid),
            "user": user,
            "_outcome": outcome,  # how it ends on `finish`, whatever the test says (lock timeout, guest locked)
        }
        return upid

    def start_foreign_vzdump(self, node: str, vmid: int | None, user: str = "root@pam") -> str:
        """A vzdump someone else started (a scheduled job run: vmid None, id "", user root@pam - seen live)."""
        return self._new_task(node, vmid, user)

    def finish(self, upid: str, exitstatus: str = "OK", log: list[str] | None = None) -> None:
        task = self.tasks[upid]
        assert "endtime" not in task, f"{upid} has finished already"
        task["_log"] = list(log or [])
        task["endtime"] = int(self.now.timestamp())
        task["status"] = task.pop("_outcome", None) or exitstatus

    def running(self, node: str | None = None) -> list[str]:
        return [u for u, t in self.tasks.items() if "endtime" not in t and node in (None, t["node"])]

    def deny(self, path_prefix: str, method: str | None = None) -> None:
        """Every call at or below `path_prefix` (any method, or only `method`) answers 403."""
        self._denied.append((path_prefix.removeprefix(API_PREFIX), method))

    def digest(self) -> str:
        """storage.cfg's digest (SHA-1 of the file, as PVE's SectionConfig): changes with every change."""
        return hashlib.sha1(json.dumps(self.storages, sort_keys=True).encode()).hexdigest()

    # ----- the client side -----------------------------------------------------------

    def request(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        norm, _, raw_query = path.removeprefix(API_PREFIX).partition("?")
        params = {**dict(parse.parse_qsl(raw_query)), **{k: str(v) for k, v in (data or {}).items()}}
        self.calls.append((method, norm, dict(params)))
        for hook in list(self.before):
            hook(method, norm, dict(params))
        if method in self.fail_next:
            raise self.fail_next.pop(method)
        for prefix, only in self._denied:
            if (norm == prefix or norm.startswith(prefix.rstrip("/") + "/")) and only in (None, method):
                raise _error(403, method, API_PREFIX + norm, "Permission check failed")
        for pattern, route_method, handler in self._routes:
            found = pattern.fullmatch(norm)
            if found and route_method == method:
                try:
                    return handler(params, **found.groupdict())
                except _Reject as refusal:
                    raise _error(refusal.status, method, API_PREFIX + norm, refusal.detail) from None
        raise _error(501, method, API_PREFIX + norm, f"Method '{method} {norm}' not implemented")

    def writes(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] != "GET"]

    def patch(self, monkeypatch: Any) -> None:
        """Route api_send and the GET helpers for this host here (every app module that imported them)."""
        fake = self

        def mine(base_url: str) -> bool:
            return (parse.urlsplit(base_url).hostname or "") == fake.host

        def make(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
            if name == "api_send":

                def send(method, base_url, path, auth_header, *, data=None, timeout=0.0, label="API"):
                    if mine(base_url):
                        fake.last_auth = auth_header
                        fake.last_timeout = timeout
                        return fake.request(method, path, data)
                    return original(method, base_url, path, auth_header, data=data, timeout=timeout, label=label)

                wrapper: Callable[..., Any] = send
            else:

                def get(base_url, path, auth_header, *, query=None, **kw):
                    if not mine(base_url):
                        return original(base_url, path, auth_header, query=query, **kw)
                    fake.last_auth = auth_header
                    fake.answer_total = None
                    data = fake.request("GET", path, dict(query or {}))
                    if name == "api_get_payload":
                        return {"data": data} | ({"total": fake.answer_total} if fake.answer_total is not None else {})
                    if name == "api_get_dict" and not isinstance(data, dict):
                        raise APIError(f"Unexpected PVE response for {path}")
                    return data

                wrapper = get
            wrapper.__name__ = name
            wrapper._fake_api = True  # type: ignore[attr-defined]
            return wrapper

        for name in ("api_send", "api_get_payload", "api_get", "api_get_dict"):
            for module_name, module in list(sys.modules.items()):
                if not (module_name == "app" or module_name.startswith("app.")):
                    continue
                current = getattr(module, name, None)
                if not callable(current):
                    continue
                if (
                    getattr(current, "_fake_api", False)
                    or getattr(current, "_fake_pbs", False)
                    or getattr(current, "__module__", "") == api_client.__name__
                ):
                    monkeypatch.setattr(module, name, make(name, current))

    # ----- handlers ------------------------------------------------------------------

    @staticmethod
    def _check(params: dict[str, str], allowed: set[str]) -> None:
        for key in sorted(set(params) - allowed):
            raise _Reject(400, f"{key}: property is not defined in schema and the schema does not allow additional")

    @staticmethod
    def _deletions(params: dict[str, str]) -> list[str]:
        return [k for k in re.split(r"[,;\s]+", params.get("delete", "")) if k]

    def _storage(self, storage: str) -> dict[str, Any]:
        if storage not in self.storages:
            raise _Reject(500, f"storage '{storage}' does not exist")
        return self.storages[storage]

    def _storage_list(self, params: dict[str, str]) -> Any:
        """`GET /storage`: every storage with its full config and the digest (PVE: Datastore.Audit or
        Datastore.AllocateSpace suffice, pvestorage Config.pm index)."""
        self._check(params, {"type"})
        return [
            {**config, "storage": sid, "digest": self.digest()}
            for sid, config in sorted(self.storages.items())
            if not params.get("type") or config.get("type") == params["type"]
        ]

    def _storage_get(self, params: dict[str, str], storage: str) -> Any:
        self._check(params, set())
        return {**self._storage(storage), "storage": storage, "digest": self.digest()}

    def _storage_put(self, params: dict[str, str], storage: str) -> Any:
        config = self._storage(storage)
        allowed = _PBS_STORAGE_PARAMS if config["type"] == "pbs" else {"prune-backups", "content", "disable"}
        if config["type"] in ("dir", "nfs", "cifs", "glusterfs", "btrfs"):  # the file-based plugins' own option
            allowed = allowed | {"preallocation"}
            if params.get("preallocation", "off") not in ("off", "metadata", "falloc", "full"):
                raise _Reject(400, "preallocation: value does not have a value in the enumeration")
        self._check(params, allowed | {"delete", "digest"})
        if "digest" in params and params["digest"] != self.digest():
            raise _Reject(400, "detected modified configuration - file changed by other user? Try again.")
        changes = {k: v for k, v in params.items() if k not in ("delete", "digest")}
        deletions = self._deletions(params)
        if not changes and not deletions:
            raise _Reject(400, "no options specified")
        for key in deletions:
            if key not in allowed or key in changes:
                raise _Reject(400, f"delete: cannot delete '{key}'")
        if "prune-backups" in changes:
            check_prune_backups(changes["prune-backups"])
        for key in deletions:
            config.pop(key, None)
        config.update(changes)  # merges: what is not sent stays
        return None

    def _job(self, job: str) -> dict[str, Any]:
        found = self.jobs.get(job)
        if not found or (found.get("type") != "vzdump" and not found.get("_legacy")):
            raise _Reject(500, "no such vzdump job")
        return found

    def _job_get(self, params: dict[str, str], job: str) -> Any:
        self._check(params, set())
        if job not in self.jobs:  # source API2/Backup.pm read_job: a parameter error, not "no such vzdump job"
            raise _Reject(400, f"Parameter verification failed. id: No such job '{job}'")
        # A job of jobs.cfg answers with `type: vzdump`; a legacy vzdump.cron job without a type.
        answer = {**{k: v for k, v in self._job(job).items() if k != "_legacy"}, "id": job}
        text = answer.get("prune-backups")
        if isinstance(text, str):  # seen live (PVE 9): a job's value comes as an object with string values
            answer["prune-backups"] = dict(part.split("=", 1) for part in text.split(",") if "=" in part)
        # Seen live (PVE 9.2): `enabled` 0/1, `fleecing` and `performance` as JSON objects.
        if "enabled" in answer:
            answer["enabled"] = 0 if str(answer["enabled"]) in ("0", "false") else 1
        for key in ("fleecing", "performance"):
            if isinstance(answer.get(key), str):
                answer[key] = self._property_object(key, answer[key])
        return answer

    @staticmethod
    def _property_object(key: str, text: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i, part in enumerate(p for p in text.split(",") if p):
            name, sep, value = part.partition("=")
            if not sep and key == "fleecing" and i == 0:  # `fleecing=1,storage=x`: the default key is `enabled`
                name, value = "enabled", name
            out[name] = int(value) if key == "fleecing" and name == "enabled" else value
        return out

    def _job_list(self, params: dict[str, str]) -> Any:
        self._check(params, set())
        return [self._job_get({}, job) for job in sorted(self.jobs)]

    def _job_create(self, params: dict[str, str]) -> Any:
        self._check(params, _JOB_PARAMS - {"delete"})
        job = params.get("id")
        if not job:
            raise _Reject(
                400, "id: property is missing and it is not optional"
            )  # the fake insists (PVE would make one)
        if job in self.jobs:
            raise _Reject(500, f"Job '{job}' already exists")
        if not self._effective("/").get("Sys.Modify"):
            raise _Reject(403, "Permission check failed (/, Sys.Modify)")
        if "prune-backups" in params:
            check_prune_backups(params["prune-backups"])
        self.jobs[job] = {"type": "vzdump", **{k: v for k, v in params.items() if k != "id"}}
        return None

    def _job_delete(self, params: dict[str, str], job: str) -> Any:
        self._check(params, set())
        self._job(job)
        del self.jobs[job]
        return None

    def _job_put(self, params: dict[str, str], job: str) -> Any:
        config = self._job(job)
        self._check(params, _JOB_PARAMS)
        changes = {k: v for k, v in params.items() if k not in ("delete", "id")}
        deletions = self._deletions(params)
        if not changes and not deletions:
            raise _Reject(400, "no options specified")
        if "prune-backups" in changes:
            check_prune_backups(changes["prune-backups"])
        if "notes-template" in changes and "storage" not in changes:
            # Seen live 2026-12-07 (v4.20.1 sent the template alone): the schema checks the REQUEST, not the
            # stored job - `{"errors":{"storage":"missing property required by 'notes-template'"}}`.
            raise _Reject(400, "Parameter verification failed. storage: missing property required by 'notes-template'")
        for key in deletions:
            config.pop(key, None)
        config.update(changes)  # pve-manager update_job: merges, unsent properties stay
        return None

    def _permissions(self, params: dict[str, str]) -> Any:
        self._check(params, {"path", "userid"})
        path = params.get("path")
        if path:
            return {path: dict(self._effective(path))} if self._effective(path) else {}
        return {p: dict(v) for p, v in self.permissions.items()}

    def _effective(self, path: str) -> dict[str, int]:
        """The privileges at `path`: its own entry, else the nearest parent's propagating ones."""
        probe = path
        while True:
            if probe in self.permissions:
                own = self.permissions[probe]
                return own if probe == path else {k: v for k, v in own.items() if v}
            if probe == "/":
                return {}
            probe = probe.rsplit("/", 1)[0] or "/"

    # ----- stage 3: nodes, guests, tasks, the calendar ------------------------------

    def _node(self, node: str) -> dict[str, Any]:
        if node not in self.nodes:
            raise _Reject(500, f"hostname lookup '{node}' failed - failed to get address info")
        return self.nodes[node]

    def _version(self, params: dict[str, str]) -> Any:
        self._check(params, set())
        version = next(iter(self.nodes.values()), {"version": "9.0.3"})["version"]
        return {"version": version, "release": ".".join(version.split(".")[:2]), "repoid": "0" * 8}

    def _time(self, params: dict[str, str], node: str) -> Any:
        self._check(params, set())
        zone = self._node(node)["timezone"]
        stamp = int(self.now.timestamp())
        offset = self.now.astimezone(ZoneInfo(zone)).utcoffset()
        return {"time": stamp, "localtime": stamp + int(offset.total_seconds()), "timezone": zone}

    def _resources(self, params: dict[str, str]) -> Any:
        self._check(params, {"type"})
        if params.get("type", "vm") != "vm":
            raise _Reject(400, "type: the fake answers type=vm only")
        rows = []
        for vmid, g in sorted(self.guests.items()):
            row = {"vmid": vmid, "node": g["node"], "type": g["type"], "name": g["name"], "id": f"{g['type']}/{vmid}",
                   "status": "running"}  # fmt: skip
            if g["template"]:
                row["template"] = 1
            if g["lock"]:
                row["lock"] = g["lock"]
            rows.append(row)
        return rows

    def _vzdump(self, params: dict[str, str], node: str) -> Any:
        self._check(params, _VZDUMP_PARAMS)
        self._node(node)
        if "vmid" not in params or not re.fullmatch(r"\d+", params["vmid"]):
            raise _Reject(400, "vmid: the fake starts one guest per call")
        mode = params.get("notification-mode")
        if mode is not None and mode not in _NOTIFICATION_MODES:
            raise _Reject(400, f"notification-mode: value '{mode}' does not have a value in the enumeration")
        if mode == "none":  # seen live on PVE 9.2: vzdump's enumeration has no `none`
            raise _Reject(
                400,
                "notification-mode: value 'none' does not have a value in the enumeration "
                "'auto, legacy-sendmail, notification-system'",
            )
        if params.get("mode", "snapshot") not in ("snapshot", "suspend", "stop"):
            raise _Reject(400, "mode: value does not have a value in the enumeration")
        if ("performance" in params or "bwlimit" in params) and not self._effective("/").get("Sys.Modify"):
            raise _Reject(403, "Permission check failed (/, Sys.Modify)")
        if "notes-template" in params and "storage" not in params:
            raise _Reject(400, "notes-template: requires option 'storage'")
        vmid = int(params["vmid"])
        guest = self.guests.get(vmid)
        if guest is not None and guest["node"] != node:
            return "OK"  # source API2/VZDump.pm: "silent exit if specified VMs run on other nodes"
        storage = params.get("storage", "")
        if params.get("remove", "1") != "0":
            rule = str(self.storages.get(storage, {}).get("prune-backups") or "")
            if rule:
                self.prunes.append((storage, vmid, rule))  # node default remove=1: PVE prunes after the backup
        outcome = None
        if any(t["node"] == node and "endtime" not in t for t in self.tasks.values()):
            outcome = _LOCK_TIMEOUT  # lockwait minutes for the node's vzdump lock, then this (source getlock)
        elif guest is None or guest["lock"]:
            outcome = "job errors"
        return self._new_task(node, vmid, self.token_user, outcome)

    @staticmethod
    def _row(task: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in task.items() if not k.startswith("_")}

    def _vzdump_defaults(self, params: dict[str, str], node: str) -> Any:
        """Seen live: the node's defaults with the storage's `prune-backups` (a string), else the node's
        vzdump.conf one (`nodes[node]["prune-backups"]`); without `storage` it fails on 'local'."""
        self._check(params, {"storage"})
        info = self._node(node)
        if "storage" not in params:
            raise _Reject(500, "can't use storage 'local' for backups - wrong content type")
        storage = self.storages.get(params["storage"], {})
        prune = storage.get("prune-backups") or info.get("prune-backups") or "keep-all=1"
        return {"storage": params["storage"], "remove": 1, "mode": "snapshot", "prune-backups": prune, "lockwait": 180}

    def _tasks_list(self, params: dict[str, str], node: str) -> Any:
        self._check(params, {"source", "typefilter", "vmid", "since", "limit", "start", "userfilter", "errors"})
        self._node(node)
        rows = [t for t in self.tasks.values() if t["node"] == node]
        source = params.get("source", "archive")
        if source == "active":
            rows = [t for t in rows if "endtime" not in t]
        elif source == "archive":
            rows = [t for t in rows if "endtime" in t]
        elif source != "all":
            raise _Reject(400, "source: value does not have a value in the enumeration")
        if "typefilter" in params:
            rows = [t for t in rows if t["type"] == params["typefilter"]]
        if "vmid" in params:
            rows = [t for t in rows if t["id"] == params["vmid"]]
        if "since" in params:
            rows = [t for t in rows if t["starttime"] >= int(params["since"])]
        if "userfilter" in params:
            rows = [t for t in rows if params["userfilter"] in t["user"]]
        rows.sort(key=lambda t: t["starttime"], reverse=True)
        rows = rows[int(params.get("start", "0")) :]
        limit = int(params.get("limit", "50"))
        return [self._row(t) for t in rows[:limit]]

    def _task(self, node: str, upid: str) -> dict[str, Any]:
        upid = parse.unquote(upid)  # one percent-encoded path segment
        task = self.tasks.get(upid)
        if task is None or task["node"] != node:
            raise _Reject(500, f"unable to parse worker upid '{upid}'")
        return task

    def _task_status(self, params: dict[str, str], node: str, upid: str) -> Any:
        self._check(params, set())
        task = self._task(node, upid)
        out = {k: task[k] for k in ("upid", "node", "pid", "pstart", "starttime", "type", "id", "user")}
        out["status"] = "stopped" if "endtime" in task else "running"
        if "endtime" in task:
            out["exitstatus"] = task["status"]
        return out

    def _task_log(self, params: dict[str, str], node: str, upid: str) -> Any:
        self._check(params, {"start", "limit"})
        task = self._task(node, upid)
        lines = ["INFO: starting new backup job", *task.get("_log", [])]
        if "endtime" in task:
            lines.append("TASK OK" if task["status"] == "OK" else f"TASK ERROR: {task['status']}")
        # PVE (Tools::dump_logfile): `start` skips lines, `limit` caps them (default 50), `total` the line count
        start = int(params.get("start", "0"))
        limit = int(params.get("limit", "50"))
        self.answer_total = len(lines)
        return [{"n": i + 1, "t": line} for i, line in enumerate(lines) if start <= i < start + limit]

    def _task_abort(self, params: dict[str, str], node: str, upid: str) -> Any:
        self._check(params, set())
        task = self._task(node, upid)
        if task["user"] != self.token_user and not self._effective(f"/nodes/{node}").get("Sys.Modify"):
            raise _Reject(403, f"Permission check failed (/nodes/{node}, Sys.Modify)")
        if "endtime" not in task:
            task.pop("_outcome", None)
            task["endtime"] = int(self.now.timestamp())
            task["status"] = "interrupted by signal"
        return None

    def _zone(self) -> ZoneInfo:
        return ZoneInfo(next(iter(self.nodes.values()), {"timezone": "Europe/Berlin"})["timezone"])

    def _schedule_analyze(self, params: dict[str, str]) -> Any:
        self._check(params, {"schedule", "starttime", "iterations"})
        text = params.get("schedule", "").strip()
        found = next((m for m in (c.fullmatch(text) for c in _CALENDAR) if m), None)
        if found is None:
            raise _Reject(400, "schedule: value does not match the regex pattern")
        parts = found.groupdict()
        at = dtime(int(parts["h"]), int(parts["m"]))
        zone = self._zone()
        start = datetime.fromtimestamp(int(params.get("starttime") or self.now.timestamp()), UTC)
        iterations = int(params.get("iterations", "10"))
        if parts.get("y"):
            first = date(int(parts["y"]), int(parts["mo"]), int(parts["d"]))
            last = date(first.year, first.month, int(parts["d2"])) if parts.get("d2") else first
        else:
            first, last = start.astimezone(zone).date() - timedelta(days=1), date.max - timedelta(days=1)
        events = []
        day = first
        while day <= last and len(events) < iterations:
            if not parts.get("wd") or _WEEKDAYS[day.weekday()] == parts["wd"]:
                when = datetime.combine(day, at, zone).astimezone(UTC)
                if when > start:
                    events.append({"timestamp": int(when.timestamp()), "utc": when.strftime("%a %b %d %H:%M:%S %Y")})
            day += timedelta(days=1)
        return events
