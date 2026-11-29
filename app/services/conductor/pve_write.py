"""The ONE module of the conductor that writes to a Proxmox VE cluster (task 9d, amendment A9).

It switches off PVE's own pruning on the PBS - and puts it back. Nothing else: two calls, one parameter.

- `PUT /storage/{storage}` of a storage of type `pbs`, and `PUT /cluster/backup/{id}` of a vzdump backup job;
- with exactly `prune-backups=keep-all=1` ("switch off": set explicitly on the object, never deleted - a job
  without its own `prune-backups` falls back to the storage's rule), or on restore the remembered original
  string, or `delete=prune-backups` when the object had none.

Every call reads the object first (`GET` of the same path) and refuses (`ValueError`, nothing sent) anything
that is not exactly this change on an object of the expected kind: a storage that is not `pbs`, a storage with
the legacy `maxfiles`, an object that keeps everything already (switch off), an object no longer as Sentinel
left it (restore: it must carry `keep-all=1`), an original that is not a plain `prune-backups` value. A storage's
read carries storage.cfg's `digest`, which goes with the write (PVE refuses a change made in between); a backup
job has none in PVE (schema and source), so it goes without. After the write the object is read again: the
`Change` says what is there now (`read_back`), so the caller can store it at once.

Errors: a failed read before the write is `NotSent` (an APIError: nothing was sent). PVE's refusal of the write
is an `APIError` with `.status`; one WITHOUT `.status` (timeout, connection lost) means the outcome is unknown -
the next sync shows the truth. One try, no retry; timeout 20 s; one INFO line per write, never the token.

The facts behind this: docs/conductor-pve-api.md. tests/test_conductor_readonly.py allow-lists this file as the
second writer of the package and app/services/conductor/pve_retention.py as its only user.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib import parse

from app.services.api_client import APIError, api_send
from app.services.conductor.job_retention import prune_text
from app.services.proxmox import _pve_get_payload, build_token_header

logger = logging.getLogger(__name__)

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
    """Restore refused: the object no longer carries what Sentinel set (a human changed it); nothing sent."""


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


def _send(cluster: Mapping[str, Any], path: str, what: str, data: dict[str, str]) -> None:
    host = parse.urlsplit(_base(cluster)).hostname or "?"
    logger.info("conductor write: PVE %s %s%s", what, host, path)
    try:
        api_send("PUT", _base(cluster), _API + path, _auth(cluster), data=data, timeout=TIMEOUT, label="PVE")
    except ValueError as exc:
        # The PUT went out; an answer that is no JSON says nothing about whether PVE did it: outcome unknown
        # (an APIError without a status), never "refused".
        raise APIError(f"PVE answered the PUT of {path} with something that is no JSON: {exc}") from exc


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
        raise NotAsLeft(f"{path} is not as Sentinel left it (now {now or 'none'}, not {KEEP_ALL}); not overwritten")
    data = {_FIELD: original} if original is not None else {"delete": _FIELD}
    _send(cluster, path, f"restore prune-backups ({now} -> {original or 'none'})", {**data, **guard})
    after, read_back = _read_back(cluster, path)
    return Change(now, after, read_back)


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
