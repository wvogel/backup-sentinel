"""The ONE module of the conductor that writes to a Proxmox VE cluster (task 9d, amendment A9).

It switches off PVE's own pruning on the PBS - and puts it back. Nothing else: two calls, one parameter.

- `PUT /storage/{storage}` of a storage of type `pbs`, and `PUT /cluster/backup/{id}` of a vzdump backup job;
- with exactly `prune-backups=keep-all=1` ("switch off": set explicitly on the object, never deleted - a job
  without its own `prune-backups` falls back to the storage's rule), or on restore the remembered original
  string, or `delete=prune-backups` when the object had none.

Every call reads the object first (`GET` of the same path) and refuses (`ValueError`, nothing sent) anything
that is not exactly this change on an object of the expected kind: a storage that is not `pbs`, a storage with
the legacy `maxfiles`, an object that keeps everything already (switch off), an object no longer as Backup Sentinel
left it (restore: it must carry `keep-all=1`), an original that is not a plain `prune-backups` value. A storage's
read carries storage.cfg's `digest`, which goes with the write (PVE refuses a change made in between); a backup
job has none in PVE (schema and source), so it goes without. After the write the object is read again: the
`Change` says what is there now (`read_back`), so the caller can store it at once.

Errors: a failed read before the write is `NotSent` (an APIError: nothing was sent). PVE's refusal of the write
is an `APIError` with `.status`; one WITHOUT `.status` (timeout, connection lost) means the outcome is unknown -
the next sync shows the truth. One try, no retry; timeout 20 s; one INFO line per write, never the token.

Stage 3 (backups) adds exactly these calls, each as narrow, validated and refusing before it sends:

- `start_vzdump`: `POST /nodes/{node}/vzdump` for ONE guest - `vmid`, `storage`, `remove=0` ALWAYS (the node
  defaults would prune by the storage's rule), `lockwait=1`, the job's `mode`, `notes-template`, `performance`,
  `bwlimit`, `fleecing` where given, and NO `notification-mode` (PVE 9.2 refuses `none`; PVE reports the run itself). The answer must be a
  UPID of this guest on this node, else `NotStarted` (PVE answers "OK" for a guest on another node).
- `abort_backup`: `DELETE /nodes/{node}/tasks/{upid}` of a vzdump started by this connection's user/token only.
- `set_backup_job_enabled`: `PUT /cluster/backup/{id}` with only `enabled=0|1` (takeover / hand-back); never of
  one of Backup Sentinel's own jobs, never of a legacy `vzdump.cron` job.
- `create_own_backup_job`, `update_own_backup_job`, `delete_own_backup_job`: Backup Sentinel's emergency backup jobs
  (`POST /cluster/backup`, `PUT`, `DELETE /cluster/backup/{id}`), only an id with OWN_JOB_PREFIX whose comment
  starts with the MARK - a job of that id that exists and lacks the mark is never touched.

v4.20.0 adds one more: `storage_preallocation_off`, `PUT /storage/{storage}` with exactly `preallocation=off`
(and the digest) on a file-based storage the operator uses for fleecing, from the settings' warning; its only
user is app/services/conductor/fleecing_storage.py.

The facts behind this: docs/conductor-pve-api.md. tests/test_conductor_readonly.py allow-lists this file as the
second writer of the package and its users by path: app/services/conductor/pve_retention.py (stage 2),
backup_exec.py, cluster_takeover.py and emergency_backup.py (stage 3).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any
from urllib import parse

from app.services.api_client import APIError, api_send
from app.services.conductor.job_options import VzdumpOptions
from app.services.conductor.job_retention import prune_text
from app.services.conductor.settings import MARK
from app.services.proxmox import _pve_get_payload, build_token_header

logger = logging.getLogger(__name__)

__all__ = ["VzdumpOptions"]  # what a vzdump carries besides vmid/storage (defined with the job's options)

TIMEOUT = 20.0
KEEP_ALL = "keep-all=1"
_API = "/api2/json"
_FIELD = "prune-backups"
_KEEP = ("keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly")
# pve-storage-id (PVE::JSONSchema): lower case, starts with a letter, ends with a letter or digit.
_STORAGE_ID = re.compile(r"[a-z][a-z0-9\-_.]*[a-z0-9]")
# A backup job id: the schema says `\S+`, at most 50; PVE makes `backup-<hex>-<hex>`. Narrower here on purpose.
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,49}")


class NotSent(APIError):
    """The read before the write failed: nothing was sent to PVE."""


class LegacyJob(ValueError):
    """A job of the old `vzdump.cron` (its read has no `type: vzdump`): a PUT would rewrite it into jobs.cfg (PVE
    `update_job`); refused, nothing sent - it is changed in PVE by hand."""


class LegacyMaxfiles(ValueError):
    """A storage or backup job carrying the legacy `maxfiles`: refused, nothing sent - changed in PVE by hand."""


class AlreadyKeepAll(ValueError):
    """The object keeps everything already (`keep-all=1`): nothing to switch off, nothing sent."""


class NotAsLeft(ValueError):
    """Restore refused: the object no longer carries what Backup Sentinel set (a human changed it); nothing sent."""


@dataclass(frozen=True)
class Change:
    before: str | None  # the object's `prune-backups` before, canonical (None: it had none)
    after: str | None  # what the read after the write found (None: none - or unknown when not `read_back`)
    read_back: bool  # the read after the write answered
    sent: bool = True  # False: it was as wanted already, nothing sent
    before_raw: Any = None  # the value exactly as PVE answered it (a string, or an object for a job)


# ----- validation (a refusal here sends nothing) -----------------------------------------


def _storage_id(value: str) -> str:
    if not isinstance(value, str) or len(value) > 64 or not _STORAGE_ID.fullmatch(value):
        raise ValueError(f"storage id {value!r} is not a valid PVE storage id")
    return value


def _job_id(value: str) -> str:
    if not isinstance(value, str) or not _JOB_ID.fullmatch(value):
        raise ValueError(f"backup job id {value!r} is not a valid PVE backup job id")
    return value


def _original(value: str | None) -> str | None:
    """A remembered original: None (the object had none) or a plain `prune-backups` value - known options
    only, each once, keep-* whole numbers >= 0, keep-all 0/1 and alone when 1."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 200:
        raise ValueError(f"not a prune-backups value: {value!r}")
    seen: dict[str, str] = {}
    for part in value.split(","):
        key, sep, number = part.partition("=")
        if not sep or key not in ("keep-all", *_KEEP) or key in seen or not re.fullmatch(r"\d{1,6}", number):
            raise ValueError(f"not a prune-backups value: {value!r}")
        if key == "keep-all" and number not in ("0", "1"):
            raise ValueError(f"not a prune-backups value: {value!r}")
        seen[key] = number
    if seen.get("keep-all") == "1" and len(seen) > 1:
        raise ValueError(f"keep-all=1 cannot go with other options: {value!r}")
    return value


# The ONE normaliser lives in the pure module job_retention (the sync and the box use it too).
canonical = prune_text


_text = canonical


def _keeps_all(text: str | None) -> bool:
    items = dict(part.partition("=")[::2] for part in (text or "").split(",") if part)
    return items.get("keep-all") in ("1", "true")


# ----- reading and sending ------------------------------------------------------------------


def _base(cluster: Mapping[str, Any]) -> str:
    return str(cluster["api_url"]).rstrip("/")


def _auth(cluster: Mapping[str, Any]) -> str:
    return build_token_header(str(cluster["api_user"]), str(cluster["token_id"]), str(cluster["token_secret"]))


def _read(cluster: Mapping[str, Any], path: str) -> dict[str, Any]:
    try:
        payload = _pve_get_payload(_base(cluster), _API + path, _auth(cluster), retries=0, timeout=TIMEOUT)
    except APIError as exc:
        raise NotSent(f"PVE {path} could not be read; nothing was sent: {exc}") from exc
    data = payload.get("data")
    if not isinstance(data, dict):
        raise NotSent(f"PVE answered {path} with something that is no configuration; nothing was sent")
    return data


def _send(cluster: Mapping[str, Any], path: str, what: str, data: dict[str, str], method: str = "PUT") -> Any:
    host = parse.urlsplit(_base(cluster)).hostname or "?"
    logger.info("conductor write: PVE %s %s%s", what, host, path)
    try:
        return api_send(method, _base(cluster), _API + path, _auth(cluster), data=data, timeout=TIMEOUT, label="PVE")
    except ValueError as exc:
        # The call went out; an answer that is no JSON says nothing about whether PVE did it: outcome unknown
        # (an APIError without a status), never "refused".
        raise APIError(f"PVE answered the {method} of {path} with something that is no JSON: {exc}") from exc


def _read_back(cluster: Mapping[str, Any], path: str) -> tuple[str | None, bool]:
    try:
        return _text(_read(cluster, path).get(_FIELD)), True
    except APIError as exc:
        logger.warning("PVE %s not read back after the write: %s", path, exc)
        return None, False


def _storage(cluster: Mapping[str, Any], storage_id: str) -> tuple[str, dict[str, Any], dict[str, str]]:
    """(path, config, the digest to send) of a PBS storage; refuses anything else."""
    path = f"/storage/{parse.quote(_storage_id(storage_id), safe='')}"
    config = _read(cluster, path)
    if config.get("type") != "pbs":
        raise ValueError(f"storage {storage_id} is not a PBS storage (type {config.get('type')!r}); not changed")
    if str(config.get("storage") or storage_id) != storage_id:
        raise ValueError(f"PVE answered {path} with storage {config.get('storage')!r}; not changed")
    if str(config.get("maxfiles") or "").strip() not in ("", "0"):
        raise LegacyMaxfiles(f"storage {storage_id} carries the legacy maxfiles; change it in PVE by hand")
    digest = config.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{40,64}", digest):
        raise ValueError(f"PVE answered {path} without a valid configuration digest; not changing it unguarded")
    return path, config, {"digest": digest}


def _job(cluster: Mapping[str, Any], job_id: str) -> tuple[str, dict[str, Any]]:
    path = f"/cluster/backup/{parse.quote(_job_id(job_id), safe='')}"
    config = _read(cluster, path)
    if str(config.get("id") or "") != job_id:
        raise ValueError(f"PVE answered {path} with job {config.get('id')!r}; not changed")
    if config.get("type") != "vzdump":
        raise LegacyJob(f"backup job {job_id} is an older vzdump.cron job; change it in PVE by hand")
    if str(config.get("maxfiles") or "").strip() not in ("", "0"):
        raise LegacyMaxfiles(f"backup job {job_id} carries the legacy maxfiles; change it in PVE by hand")
    if config.get("dumpdir"):
        raise ValueError(f"backup job {job_id} has a dumpdir; PVE refuses to update such a job")
    return path, config


Remember = Callable[[str | None, Any], object]  # (canonical original, the raw value as read)


def _keep_all(
    cluster: Mapping[str, Any],
    path: str,
    config: Mapping[str, Any],
    guard: dict[str, str],
    remember: Remember | None,
) -> Change:
    raw = config.get(_FIELD)
    before = canonical(raw)
    if _keeps_all(before):
        raise AlreadyKeepAll(f"{path} keeps everything already ({before}); nothing to switch off")
    if remember is not None:
        remember(before, raw)  # BEFORE the write: if it raises, nothing is sent
    _send(cluster, path, f"switch off prune-backups ({before or 'none'} -> {KEEP_ALL})", {_FIELD: KEEP_ALL, **guard})
    after, read_back = _read_back(cluster, path)
    return Change(before, after, read_back, before_raw=raw)


def _restore(
    cluster: Mapping[str, Any], path: str, config: Mapping[str, Any], guard: dict[str, str], original: str | None
) -> Change:
    now = canonical(config.get(_FIELD))
    original = canonical(original)
    if now == original:
        return Change(now, now, True, sent=False)
    if now != KEEP_ALL:
        raise NotAsLeft(
            f"{path} is not as Backup Sentinel left it (now {now or 'none'}, not {KEEP_ALL}); not overwritten"
        )
    data = {_FIELD: original} if original is not None else {"delete": _FIELD}
    _send(cluster, path, f"restore prune-backups ({now} -> {original or 'none'})", {**data, **guard})
    after, read_back = _read_back(cluster, path)
    return Change(now, after, read_back)


# ----- a fleecing storage's preallocation (v4.20.0) ---------------------------------------

_PREALLOCATION = "preallocation"
PREALLOCATION_OFF = "off"
# The file-based storage types that take `preallocation` (PVE::Storage::DirPlugin and its children).
FILE_STORAGE_TYPES = ("dir", "nfs", "cifs", "glusterfs", "btrfs")


class AlreadyOff(ValueError):
    """The storage does not preallocate already: nothing sent."""


def storage_preallocation_off(cluster: Mapping[str, Any], storage_id: str) -> Change:
    """Set `preallocation=off` on ONE file-based storage (with the digest of the read) - nothing else of it.
    Refuses (nothing sent) a storage of another type, one answered under another name or without a digest;
    `AlreadyOff` when it is off already. `Change.before`/`after`: the value before and as read back
    (None: not set, PVE's default `metadata`)."""
    path = f"/storage/{parse.quote(_storage_id(storage_id), safe='')}"
    config = _read(cluster, path)
    if config.get("type") not in FILE_STORAGE_TYPES:
        raise ValueError(f"storage {storage_id} is of type {config.get('type')!r}, which has no preallocation")
    if str(config.get("storage") or storage_id) != storage_id:
        raise ValueError(f"PVE answered {path} with storage {config.get('storage')!r}; not changed")
    digest = config.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{40,64}", digest):
        raise ValueError(f"PVE answered {path} without a valid configuration digest; not changing it unguarded")
    before = str(config.get(_PREALLOCATION) or "") or None
    if before == PREALLOCATION_OFF:
        raise AlreadyOff(f"storage {storage_id} does not preallocate already")
    _send(
        cluster,
        path,
        f"preallocation ({before or 'default'} -> off)",
        {_PREALLOCATION: PREALLOCATION_OFF, "digest": digest},
    )
    try:
        return Change(before, str(_read(cluster, path).get(_PREALLOCATION) or "") or None, True)
    except APIError as exc:
        logger.warning("PVE %s not read back after the write: %s", path, exc)
        return Change(before, None, False)


# ----- the four calls -----------------------------------------------------------------------


def storage_keep_all(cluster: Mapping[str, Any], storage_id: str, remember: Remember | None = None) -> Change:
    """Set `prune-backups=keep-all=1` on a PBS storage (with the digest of the read). `remember(original)` is
    called with the value read (None: it had none) after every check and BEFORE the write; `Change.before` is
    the same value."""
    path, config, guard = _storage(cluster, storage_id)
    return _keep_all(cluster, path, config, guard, remember)


def job_keep_all(cluster: Mapping[str, Any], job_id: str, remember: Remember | None = None) -> Change:
    """Set `prune-backups=keep-all=1` on a backup job (explicitly: without its own value the storage's applies).
    `remember` as for a storage."""
    path, config = _job(cluster, job_id)
    return _keep_all(cluster, path, config, {}, remember)


def restore_storage(cluster: Mapping[str, Any], storage_id: str, original: str | None) -> Change:
    """Put a PBS storage's `prune-backups` back to `original` (None: delete it), only from `keep-all=1`."""
    original = _original(original)
    path, config, guard = _storage(cluster, storage_id)
    return _restore(cluster, path, config, guard, original)


def restore_job(cluster: Mapping[str, Any], job_id: str, original: str | None) -> Change:
    """Put a backup job's `prune-backups` back to `original` (None: delete it, the storage's rule applies again),
    only from `keep-all=1`."""
    original = _original(original)
    path, config = _job(cluster, job_id)
    return _restore(cluster, path, config, {}, original)


# ----- stage 3: backups ---------------------------------------------------------------------

OWN_JOB_PREFIX = "bs-emg-"
# A PVE node name (pve-manager: a host name label).
_NODE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?")
_MODES = ("snapshot", "suspend", "stop")
_PERFORMANCE = re.compile(r"max-workers=\d{1,3}(?:,pbs-entries-max=\d{1,9})?")
_FLEECING_ON = re.compile(r"1,storage=(?P<storage>[^,]+)")
_UPID = re.compile(r"UPID:([^:]+):[0-9A-Fa-f]{8}:[0-9A-Fa-f]{8,9}:[0-9A-Fa-f]{8}:([^:]+):([^:]*):([^:]+):")
_VMID_LIST = re.compile(r"\d{1,9}(?:,\d{1,9})*")
_SCHEDULE = re.compile(r"[A-Za-z0-9 :.,*/\-]{1,128}")
_NOTIFICATION = ("auto", "legacy-sendmail", "notification-system")
_CREATE_KEYS = frozenset({"storage", "schedule", "all", "exclude", "vmid", "mode", "fleecing", "remove", "repeat-missed",
                          "notification-mode", "comment", "enabled", "notes-template", "performance"})  # fmt: skip
_UPDATE_KEYS = frozenset({"schedule", "all", "exclude", "vmid", "fleecing", "storage", "notes-template"})
# performance: what an emergency job once took over from a former PVE job; removed again when the cluster's
# hand-back is closed (emergency_backup: the job is then Backup Sentinel's own from end to end). Its notes-template
# is then set back to the guest's name (v4.20.1), never removed: a snapshot without a comment is a bare group.
_DELETE_KEYS = frozenset({"exclude", "vmid", "fleecing", "performance"})


class NotStarted(Exception):
    """The vzdump call went out and PVE answered, but no backup of the guest was started (`detail`: the answer)."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"PVE started no backup: {detail}")
        self.detail = detail


class NotOwn(ValueError):
    """A backup job that is not Backup Sentinel's own (id prefix AND comment mark): refused, nothing sent."""


class OwnJob(ValueError):
    """One of Backup Sentinel's own backup jobs (id prefix AND comment mark): not switched on/off as a takeover."""


@dataclass(frozen=True)
class JobSwitch:
    before: bool  # enabled before
    after: bool | None  # enabled as read back (None: not read back)
    read_back: bool
    sent: bool
    config: dict[str, Any]  # the job as read before


def _node_name(value: str) -> str:
    if not isinstance(value, str) or not _NODE.fullmatch(value):
        raise ValueError(f"node {value!r} is not a valid PVE node name")
    return value


def _vmid(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 999_999_999:
        raise ValueError(f"vmid {value!r} is not a valid guest id")
    return value


def _fleecing(value: str | None) -> str | None:
    if value is None or value == "0":
        return value
    found = _FLEECING_ON.fullmatch(value) if isinstance(value, str) else None
    if not found:
        raise ValueError(f"fleecing {value!r} is neither 0 nor 1,storage=<id>")
    _storage_id(found.group("storage"))
    return value


def _options(options: VzdumpOptions) -> dict[str, str]:
    if not isinstance(options.mode, str) or options.mode not in _MODES:
        raise ValueError(f"backup mode {options.mode!r} is not one of {', '.join(_MODES)}")
    out = {"mode": options.mode}
    if options.notes_template is not None:
        notes = options.notes_template
        if not isinstance(notes, str) or "\n" in notes or "\r" in notes or len(notes) > 1024:
            raise ValueError("notes-template must be one line of at most 1024 characters")
        out["notes-template"] = notes
    if options.performance is not None:
        if not isinstance(options.performance, str) or not _PERFORMANCE.fullmatch(options.performance):
            raise ValueError(f"performance {options.performance!r} is not max-workers=<n>[,pbs-entries-max=<n>]")
        out["performance"] = options.performance
    if options.bwlimit is not None:
        if isinstance(options.bwlimit, bool) or not isinstance(options.bwlimit, int) or options.bwlimit < 0:
            raise ValueError(f"bwlimit {options.bwlimit!r} is not a whole number >= 0")
        out["bwlimit"] = str(options.bwlimit)
    fleecing = _fleecing(options.fleecing)
    if fleecing is not None:
        out["fleecing"] = fleecing
    return out


def _parse_upid(upid: str) -> tuple[str, str, str, str]:
    """(node, type, id, user) of a PVE UPID; refuses anything else."""
    found = _UPID.fullmatch(upid) if isinstance(upid, str) else None
    if not found:
        raise ValueError(f"{upid!r} is not a PVE task id")
    return found.group(1), found.group(2), found.group(3), found.group(4)


def start_vzdump(
    cluster: Mapping[str, Any], node: str, vmid: int, storage: str, options: VzdumpOptions, *, notify_none: bool
) -> str:
    """Start the backup of ONE guest on its node to `storage` (see the module docstring); returns the UPID.
    `notify_none` is ignored (kept for callers): no `notification-mode` is sent. PVE's answer must be a vzdump UPID of this
    guest on this node, else `NotStarted` (the call went out, nothing runs)."""
    node = _node_name(node)
    vmid = _vmid(vmid)
    data = {"vmid": str(vmid), "storage": _storage_id(storage), "remove": "0", "lockwait": "1", **_options(options)}
    # `notification-mode=none` is NOT sent: PVE 9.2 refuses it for vzdump ("value 'none' does not have a value in
    # the enumeration 'auto, legacy-sendmail, notification-system'", seen live 2026-11-29 on every start). Without the
    # parameter PVE's default applies (auto: its notification system reports the run).
    _ = notify_none
    path = f"/nodes/{parse.quote(node, safe='')}/vzdump"
    answer = _send(cluster, path, f"start backup of guest {vmid} to {storage}", data, method="POST")
    text = answer if isinstance(answer, str) else repr(answer)
    try:
        found = _parse_upid(text)
    except ValueError:
        raise NotStarted(text[:200]) from None
    if found[:3] != (node, "vzdump", str(vmid)):
        raise NotStarted(text[:200])
    return text


def abort_backup(cluster: Mapping[str, Any], node: str, upid: str, *, auth_user: str, token_id: str) -> None:
    """Abort a running vzdump that THIS connection started: its UPID names the node and the connection's token
    (`user@realm!token`). Anything else - also the bare `user@realm` - is refused, nothing sent."""
    node = _node_name(node)
    task_node, kind, _id, user = _parse_upid(upid)
    if kind != "vzdump":
        raise ValueError(f"{upid} is not a backup task; not aborted")
    if task_node != node:
        raise ValueError(f"{upid} runs on {task_node}, not on {node}; not aborted")
    if user != f"{auth_user}!{token_id}":  # a token's task always carries the token (PVE source)
        raise ValueError(f"{upid} was started by {user}, not by this connection; not aborted")
    path = f"/nodes/{parse.quote(node, safe='')}/tasks/{parse.quote(upid, safe='')}"
    _send(cluster, path, "abort own backup", {}, method="DELETE")


def _enabled(config: Mapping[str, Any]) -> bool:
    """A job's `enabled` (0/1 seen live; absent = enabled)."""
    return str(config.get("enabled", 1)).strip().lower() not in ("0", "false", "no", "off")


def is_own_job(config: Mapping[str, Any]) -> bool:
    """Backup Sentinel's own backup job: id prefix AND a comment starting with the mark."""
    return str(config.get("id") or "").startswith(OWN_JOB_PREFIX) and str(config.get("comment") or "").startswith(MARK)


def set_backup_job_enabled(cluster: Mapping[str, Any], job_id: str, enabled: bool) -> JobSwitch:
    """Switch a (foreign) backup job on or off - only `enabled=0|1` is sent. Read first; a job that looks like
    Backup Sentinel's own (`OwnJob`), a legacy one (`LegacyJob`) or one with a dumpdir is refused. Already as wanted:
    nothing sent."""
    path, config = _job(cluster, job_id)
    if is_own_job(config):  # prefix AND mark, as the takeover's list (a look-alike is foreign: switched like any)
        raise OwnJob(f"backup job {job_id} is Backup Sentinel's own; not switched")
    before = _enabled(config)
    if before == bool(enabled):
        return JobSwitch(before, before, True, False, dict(config))
    _send(cluster, path, f"switch backup job {'on' if enabled else 'off'}", {"enabled": "1" if enabled else "0"})
    try:
        after: bool | None = _enabled(_read(cluster, path))
        read_back = True
    except APIError as exc:
        logger.warning("PVE %s not read back after the write: %s", path, exc)
        after, read_back = None, False
    return JobSwitch(before, after, read_back, True, dict(config))


def _own_spec(spec: Mapping[str, str], allowed: Collection[str]) -> dict[str, str]:
    unknown = set(spec) - set(allowed)
    if unknown:
        raise ValueError(f"backup job properties not allowed: {', '.join(sorted(unknown))}")
    out: dict[str, str] = {}
    for key, value in spec.items():
        if not isinstance(value, str) or "\n" in value or "\r" in value or len(value) > 4096:
            raise ValueError(f"{key}: not a one-line value")
        if key == "storage":
            _storage_id(value)
        elif key in ("vmid", "exclude") and not _VMID_LIST.fullmatch(value):
            raise ValueError(f"{key}: {value!r} is not a list of guest ids")
        elif key == "schedule" and not _SCHEDULE.fullmatch(value):
            raise ValueError(f"schedule: {value!r} is not a calendar event Backup Sentinel writes")
        elif key == "mode" and value not in _MODES:
            raise ValueError(f"mode: {value!r}")
        elif key == "fleecing":
            _fleecing(value)
        elif key in ("all", "enabled", "repeat-missed") and value not in ("0", "1"):
            raise ValueError(f"{key}: {value!r} is not 0 or 1")
        elif key == "remove" and value != "0":
            raise ValueError("remove: Backup Sentinel's jobs never prune (remove=0)")
        elif key == "notification-mode" and value not in _NOTIFICATION:
            raise ValueError(f"notification-mode: {value!r}")
        elif key == "performance" and not _PERFORMANCE.fullmatch(value):
            raise ValueError(f"performance: {value!r}")
        elif key == "comment" and not value.startswith(MARK):
            raise ValueError(f"comment must start with {MARK!r}")
        out[key] = value
    return out


def _own_id(job_id: str) -> str:
    if not _job_id(job_id).startswith(OWN_JOB_PREFIX):
        raise NotOwn(f"backup job id {job_id!r} does not start with {OWN_JOB_PREFIX}")
    return job_id


def create_own_backup_job(cluster: Mapping[str, Any], job_id: str, spec: Mapping[str, str]) -> None:
    """Create one of Backup Sentinel's own backup jobs. Refused (nothing sent): an id without OWN_JOB_PREFIX, a spec key
    outside the list, a comment without the mark, an existing job of that id (the job list is read first)."""
    _own_id(job_id)
    data = _own_spec(spec, _CREATE_KEYS)
    if "comment" not in data:
        raise ValueError(f"comment must start with {MARK!r}")
    # Existence from the LIST, never from an error text (PVE's read_job answers an unknown id with a parameter
    # error whose words may change).
    try:
        payload = _pve_get_payload(_base(cluster), _API + "/cluster/backup", _auth(cluster), retries=0, timeout=TIMEOUT)
    except APIError as exc:
        raise NotSent(f"PVE /cluster/backup could not be read; nothing was sent: {exc}") from exc
    jobs = payload.get("data")
    if not isinstance(jobs, list):
        raise NotSent("PVE answered /cluster/backup with something that is no list; nothing was sent")
    if any(isinstance(j, dict) and str(j.get("id")) == job_id for j in jobs):
        raise ValueError(f"backup job {job_id} exists already; not created again")
    _send(cluster, "/cluster/backup", f"create own backup job {job_id}", {"id": job_id, **data}, method="POST")


def _own_job(cluster: Mapping[str, Any], job_id: str) -> tuple[str, dict[str, Any]]:
    _own_id(job_id)
    path, config = _job(cluster, job_id)
    if not is_own_job(config):
        raise NotOwn(f"backup job {job_id} does not carry Backup Sentinel's mark; not touched")
    return path, config


def update_own_backup_job(
    cluster: Mapping[str, Any], job_id: str, changes: Mapping[str, str], delete: Collection[str] = ()
) -> None:
    """Change one of Backup Sentinel's own backup jobs (read first; only an own job; only the listed keys)."""
    data = _own_spec(changes, _UPDATE_KEYS)
    gone = sorted(set(delete))
    if set(gone) - _DELETE_KEYS or set(gone) & set(data):
        raise ValueError(f"cannot delete {', '.join(gone)}")
    if not data and not gone:
        raise ValueError("nothing to change")
    path, _config = _own_job(cluster, job_id)
    if gone:
        data["delete"] = ",".join(gone)
    _send(cluster, path, f"update own backup job ({', '.join(sorted(data))})", data)


def delete_own_backup_job(cluster: Mapping[str, Any], job_id: str) -> None:
    """Delete one of Backup Sentinel's own backup jobs (read first; refused unless own)."""
    path, _config = _own_job(cluster, job_id)
    _send(cluster, path, f"delete own backup job {job_id}", {}, method="DELETE")
