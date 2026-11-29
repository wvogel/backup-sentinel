"""A minimal fake Proxmox VE for the conductor's one PVE writer (task 9d).

It answers exactly the calls docs/conductor-pve-api.md lists, with the rules marked "schema" or "source" there:

- `GET /storage/{storage}`: the storage's config with `storage` and the config file's `digest` IN the data
  (PVE puts it there for a storage, unlike PBS); an unknown storage is a 500 "storage '<id>' does not exist".
- `PUT /storage/{storage}`: the properties of that storage's TYPE only (a `pbs` storage: the schema's list),
  `delete`, `digest`; an unknown parameter is a 400; a stale digest is a 400; the change MERGES (what is not
  sent stays). `prune-backups` is checked as the schema's property string (`keep-all` conflicts with others).
- `GET /cluster/backup/{id}`: the job's config with `id` (no digest: PVE has none for a backup job), its
  `prune-backups` as a JSON OBJECT with string values (seen live, PVE 9; a storage's comes as a string); an
  unknown job is a 500 "no such vzdump job".
- `PUT /cluster/backup/{id}`: the schema's parameters, `delete`, no `digest` (the schema has none: a 400);
  the change MERGES (pve-manager `update_job`: `$job->{$k} = $param->{$k}` per sent key, the rest kept).
- `GET /access/permissions` (optional `path`): `{path: {privilege: propagate}}` from `self.permissions`.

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
from typing import Any
from urllib import parse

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
        self._denied: list[tuple[str, str | None]] = []
        self.fail_next: dict[str, APIError] = {}  # method -> raised once (e.g. a timeout without status)
        self._routes: list[tuple[re.Pattern[str], str, Callable[..., Any]]] = [
            (re.compile(r"/storage/(?P<storage>[^/]+)"), "GET", self._storage_get),
            (re.compile(r"/storage/(?P<storage>[^/]+)"), "PUT", self._storage_put),
            (re.compile(r"/cluster/backup/(?P<job>[^/]+)"), "GET", self._job_get),
            (re.compile(r"/cluster/backup/(?P<job>[^/]+)"), "PUT", self._job_put),
            (re.compile(r"/access/permissions"), "GET", self._permissions),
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
                    data = fake.request("GET", path, dict(query or {}))
                    if name == "api_get_payload":
                        return {"data": data}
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

    def _storage_get(self, params: dict[str, str], storage: str) -> Any:
        self._check(params, set())
        return {**self._storage(storage), "storage": storage, "digest": self.digest()}

    def _storage_put(self, params: dict[str, str], storage: str) -> Any:
        config = self._storage(storage)
        allowed = _PBS_STORAGE_PARAMS if config["type"] == "pbs" else {"prune-backups", "content", "disable"}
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
        # A job of jobs.cfg answers with `type: vzdump`; a legacy vzdump.cron job without a type.
        answer = {**{k: v for k, v in self._job(job).items() if k != "_legacy"}, "id": job}
        text = answer.get("prune-backups")
        if isinstance(text, str):  # seen live (PVE 9): a job's value comes as an object with string values
            answer["prune-backups"] = dict(part.split("=", 1) for part in text.split(",") if "=" in part)
        return answer

    def _job_put(self, params: dict[str, str], job: str) -> Any:
        config = self._job(job)
        self._check(params, _JOB_PARAMS)
        changes = {k: v for k, v in params.items() if k not in ("delete", "id")}
        deletions = self._deletions(params)
        if not changes and not deletions:
            raise _Reject(400, "no options specified")
        if "prune-backups" in changes:
            check_prune_backups(changes["prune-backups"])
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
