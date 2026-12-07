"""PVE's own retention: switch it off in PVE, and put it back (task 9d, amendment A9).

The service behind `POST /conductor/pve-retention/off` and `POST /conductor/pve-retention/restore`, and the ONLY
module that uses the PVE writer (app/services/conductor/pve_write.py; tests/test_conductor_readonly.py
allow-lists exactly this file). What it does around the write:

- offers only what the box "PVE prunt selbst" shows (`pve_prune.entries`: a PBS storage or backup job that
  prunes, per the stored data) and only while the token has the rights (`rights`, read from
  `GET /access/permissions`, cached a minute per cluster and path);
- remembers the original BEFORE the write (`db.remember_pve_retention`, called by the writer between its read
  and its PUT; an open row of the object is kept, so its FIRST original stays when a human had switched it on
  again), closes a row made for a write PVE refused, keeps it when the outcome is unknown;
- stores the write's read-back at once (`pve_storages.prune_backups`, the job's stored raw config), so the box
  does not warn on for an hour; audits every write old -> new.

`cards` / `off_items` say per storage/job what the box shows (on, abgestellt, wieder eingeschaltet, ...);
`consequence` the numbers of the confirm box (all through `before_after`); `for_datastore` the rows a datastore's
hand-back lists (offered, never automatic).
"""

from __future__ import annotations

import logging
import re
import threading
import time as _time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services.api_client import APIError
from app.services.conductor import job_retention, proposal_store, pve_prune, pve_write
from app.services.proxmox import _pve_get_payload, build_token_header
from app.services.proxmox_progress import APP_TIMEZONE

logger = logging.getLogger(__name__)

KINDS = ("storage", "job")
RIGHTS_TTL = 60.0
RIGHTS_TIMEOUT = 5.0
SCRIPT = "proxmox-bootstrap.sh --conductor"
NOTICES = (
    "off", "off_unconfirmed", "unknown", "denied", "conflict", "failed", "not_sent", "refused",
    "restored", "restored_already", "changed", "legacy", "maxfiles", "already",
)  # fmt: skip
_OK = {"off", "off_unconfirmed", "restored", "restored_already", "already"}
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}")


@dataclass(frozen=True)
class Outcome:
    code: str  # one of NOTICES
    detail: str = ""
    what: str = ""  # "storage:<id>" / "job:<id>"

    @property
    def ok(self) -> bool:
        return self.code in _OK


def label(kind: str, ident: str) -> str:
    return t(f"pve_prune.kind_{kind}", id=ident)


def _when(value: datetime | None) -> str:
    return value.astimezone(APP_TIMEZONE).strftime("%d.%m.%Y %H:%M") if value else "–"


def _short(exc: BaseException, limit: int = 160) -> str:
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _audit(by: str, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(by, event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


def _cluster_by_id(cluster_id: int | None) -> dict[str, Any] | None:
    return next((dict(c) for c in db.list_clusters() if c["id"] == cluster_id), None)


# ----- rights ------------------------------------------------------------------------------

_cache: dict[tuple[int, str], tuple[float, Any]] = {}
_lock = threading.Lock()


def reset_rights() -> None:
    with _lock:
        _cache.clear()


def _privileges(cluster: Mapping[str, Any], path: str) -> set[str]:
    """The token's privileges at `path` (a listed privilege is granted). Cached a minute, failures as well; a
    cluster that does not answer at all is not asked for its other paths in that minute."""
    now = _time.monotonic()
    with _lock:
        for key in ((cluster["id"], path), (cluster["id"], "*down*")):
            hit = _cache.get(key)
            if hit and now - hit[0] < RIGHTS_TTL:
                if isinstance(hit[1], BaseException):
                    raise hit[1]
                if key[1] == path:
                    return set(hit[1])
    try:
        if not (cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret")):
            raise APIError(t("pve_retention.no_token"))
        auth = build_token_header(str(cluster["api_user"]), str(cluster["token_id"]), str(cluster["token_secret"]))
        payload = _pve_get_payload(
            str(cluster["api_url"]).rstrip("/"), "/api2/json/access/permissions", auth,
            query={"path": path}, retries=0, timeout=RIGHTS_TIMEOUT,
        )  # fmt: skip
    except APIError as exc:
        with _lock:
            _cache[(cluster["id"], path)] = (now, exc)
            if "returned HTTP" not in str(exc):
                _cache[(cluster["id"], "*down*")] = (now, exc)
        raise
    data = payload.get("data")
    entry = data.get(path) if isinstance(data, dict) else None
    found = set(entry) if isinstance(entry, dict) else set()
    with _lock:
        _cache[(cluster["id"], path)] = (now, found)
    return found


def _needs(kind: str, ident: str, storage: str = "") -> list[list[tuple[str, str]]]:
    """What a write needs, in steps: a later step is checked only when the earlier one is granted (a right on
    /storage covers /storage/<id> by propagation; naming both would say the same twice). A job write also needs
    `Datastore.Allocate` on the job's storage (PVE `update_job` checks it for a non-root user)."""
    if kind == "storage":
        return [[("Datastore.Allocate", "/storage")], [("Datastore.Allocate", f"/storage/{ident}")]]
    steps = [[("Sys.Modify", "/"), ("Sys.Audit", "/")]]
    if storage:
        steps.append([("Datastore.Allocate", f"/storage/{storage}")])
    return steps


def _job_storages(cluster_id: int) -> dict[str, str]:
    """job id -> its storage, from the stored backup jobs."""
    return {
        str(j["job_id"]): str(j.get("storage") or (j.get("raw") or {}).get("storage") or "")
        for j in db.list_scheduled_jobs(cluster_id)
        if j["owner_kind"] == "cluster" and j["kind"] == "backup"
    }


def _cached(cluster: Mapping[str, Any], path: str) -> bool:
    """Whether the rights at `path` are in the cache and fresh (an answer or a failure)."""
    now = _time.monotonic()
    with _lock:
        for key in ((cluster["id"], path), (cluster["id"], "*down*")):
            hit = _cache.get(key)
            if hit and now - hit[0] < RIGHTS_TTL:
                return True
    return False


_filling: dict[int, threading.Thread] = {}


def _fill(cluster: Mapping[str, Any], paths: list[str]) -> None:
    """Fill the rights cache in the background, one thread per cluster at a time (single flight)."""
    with _lock:
        running = _filling.get(cluster["id"])
        if running is not None and running.is_alive():
            return

        def work() -> None:
            for path in paths:
                try:
                    _privileges(cluster, path)
                except APIError:
                    pass  # cached as a failure: the next page shows the reason

        thread = threading.Thread(target=work, name=f"pve-rights-{cluster['id']}", daemon=True)
        _filling[cluster["id"]] = thread
    thread.start()


def wait_for_rights(timeout: float = 10.0) -> None:
    """Wait for the background fills (tests)."""
    for thread in list(_filling.values()):
        thread.join(timeout)


@dataclass
class Rights:
    missing: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict)
    unreadable: str = ""
    no_token: bool = False
    pending: set[tuple[str, str]] = field(default_factory=set)  # not in the cache yet: checked on the click

    def note(self, kind: str, ident: str) -> str:
        """'' or the hint that the rights are checked when the button is clicked (the cache was cold)."""
        return t("pve_retention.rights_pending") if (kind, ident) in self.pending else ""

    def reason(self, kind: str, ident: str) -> str:
        """'' when the token may do it; else why not, with the command that grants it."""
        if self.no_token:
            return t("pve_retention.no_token_reason")
        if self.unreadable:
            return t("pve_retention.rights_unreadable", why=self.unreadable)
        miss = self.missing.get((kind, ident)) or []
        if not miss:
            return ""
        listed = ", ".join(t("readiness.right_on", right=right, path=path) for right, path in miss)
        return t("pve_retention.rights_missing", list=listed, script=SCRIPT)


def rights(cluster: Mapping[str, Any], objects: Iterable[tuple[str, str]], *, cached_only: bool = False) -> Rights:
    """The token's rights for each (kind, id). `cached_only` (a page render): never waits on PVE - an object whose
    rights are not in the cache is `pending` (the button stays enabled, the POST checks live) and the cache is
    filled in the background."""
    if not (cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret")):
        return Rights(no_token=True)
    objects = list(objects)
    storages = _job_storages(cluster["id"]) if any(kind == "job" for kind, _ in objects) else {}
    result = Rights()
    if cached_only:
        cold = []
        for kind, ident in objects:
            paths = [p for step in _needs(kind, ident, storages.get(ident, "")) for _r, p in step]
            missing = [p for p in paths if not _cached(cluster, p)]
            if missing:
                result.pending.add((kind, ident))
                cold += missing
        if cold:
            _fill(cluster, list(dict.fromkeys(cold)))
        objects = [o for o in objects if o not in result.pending]
    for kind, ident in objects:
        missing: list[tuple[str, str]] = []
        try:
            for step in _needs(kind, ident, storages.get(ident, "")):
                missing = [(r, p) for r, p in step if r not in _privileges(cluster, p)]
                if missing:
                    break
        except APIError as exc:
            return Rights(unreadable=_short(exc, 120))
        result.missing[(kind, ident)] = missing
    return result


# ----- the consequence: before / after -------------------------------------------------------


def before_after(
    rules: list[Mapping[str, int]], without: Mapping[str, int], now: datetime, cadence: str
) -> tuple[job_retention.Kept, job_retention.Kept | None]:
    """The ONE place this module simulates: what all `rules` keep together today (BEFORE, `without` among
    them) and what the others keep once `without` is gone (AFTER; None: no rule prunes there any more). On the
    regular history of `job_retention.history`, by `job_retention.replay` (each rule prunes what the others left,
    in the order the backups come; PVE's rule - `without`, first - right after each one)."""
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    times = job_retention.history(now, cadence, tz)
    pruning = [r for r in rules if r]
    others = list(pruning)
    if without in others:
        others.remove(without)
        pruning = [without, *others]  # PVE prunes right after the backup, the others later
    before = job_retention.replay(times, pruning, tz)
    after = job_retention.replay(times, others, tz) if others else None

    def summary(found: set[datetime]) -> job_retention.Kept:
        return job_retention.Kept(len(found), min(found) if found else None)

    return summary(before), (summary(after) if after is not None else None)


def consequence(entry: pve_prune.Entry, now: datetime | None = None) -> list[dict[str, Any]]:
    """Per cadence of the guests covered: BEFORE (all rules that prune there) and AFTER (without this PVE
    rule), as numbers and a sentence, with the two warnings (AFTER keeps more; nothing prunes any more).
    Backup Sentinel's retention counts only where the datastore is active (a dry run prunes nothing)."""
    now = now or datetime.now(UTC)
    pbs = [(job_id, keep) for job_id, keep in pve_prune.pbs_rules(entry.place) if keep]
    mode = pve_prune.mode_of(entry.place)
    lines = []
    for cadence in sorted(entry.cadences):
        sentinel = pve_prune.sentinel_keep(entry.place, cadence) if mode == "active" else None
        names = [t("pve_retention.rule_pbs", id=job_id, keep=pve_prune.keep_text(keep)) for job_id, keep in pbs]
        if sentinel:
            names.append(t("pve_retention.rule_sentinel", keep=pve_prune.keep_text(sentinel)))
        rules = [dict(entry.keep), *(keep for _job_id, keep in pbs), *([sentinel] if sentinel else [])]
        before, after = before_after(rules, dict(entry.keep), now, cadence)
        if after is None:
            text = t("pve_retention.after_none", before=before.count)
            warning, more = t("pve_retention.warn_nothing"), False
        else:
            age = pve_prune.age_text(now - after.oldest) if after.oldest else "–"
            text = t("pve_retention.after", rules=", ".join(names), after=after.count, before=before.count, age=age)
            more = after.count > before.count
            warning = t("pve_retention.warn_more") if more else ""
        lines.append(
            {
                "cadence": cadence,
                "cadence_text": t(f"pve_prune.cadence_{cadence}"),
                "cadence_short": t(f"conductor.cadence_{cadence}"),
                "place": entry.place,
                "before": before.count,
                "after": after.count if after is not None else None,
                "more": more,
                "nothing": after is None,
                "text": text,
                "warning": warning,
                "dry_run": t("pve_retention.dry_run_note") if mode == "dry_run" else "",
                "note": pve_prune.note(cadence),
            }
        )
    return lines


# ----- what the box shows per storage/job -----------------------------------------------------


def _rows(cluster_id: int) -> dict[tuple[str, str], dict[str, Any]]:
    found = {}
    for row in db.list_pve_retention(cluster_id):
        original = row.get("original") or {}
        found[(str(original.get("object_kind")), str(original.get("object_id")))] = row
    return found


def _off_at(row: Mapping[str, Any]) -> datetime:
    value = (row.get("original") or {}).get("off_at")
    try:
        return datetime.fromisoformat(value) if value else row["taken_at"]
    except TypeError, ValueError:
        return row["taken_at"]


def _off_by(row: Mapping[str, Any]) -> str:
    original = row.get("original") or {}
    return str(original.get("off_by") or original.get("by") or "?")


def _synced_after(cluster: Mapping[str, Any], at: datetime) -> bool:
    synced = cluster.get("last_pve_sync_success_at")
    return bool(synced and synced > at)


def _original_text(row: Mapping[str, Any]) -> str:
    original = row.get("original") or {}
    value = original.get("prune_backups")
    if value:
        return t("pve_retention.original", text=value)
    return t(f"pve_retention.original_none_{original.get('object_kind') or 'storage'}")


def cards(
    cluster: Mapping[str, Any], entries: Iterable[pve_prune.Entry], granted: Rights | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    """Per storage/job that prunes now: the state of its card. `on` (never switched off by Backup Sentinel),
    `re_enabled` (Backup Sentinel switched it off and a sync since shows a retention again), `pending` (switched off,
    not confirmed by a sync yet), `not_taken` (the outcome of Backup Sentinel's write was unknown and a sync since shows
    it still prunes). `reason`: why the button is disabled ('' = it is not; an older vzdump.cron job and a
    storage with the legacy `maxfiles` are changed in PVE by hand)."""
    rows = _rows(cluster["id"])
    backup_jobs = [
        j for j in db.list_scheduled_jobs(cluster["id"]) if j["owner_kind"] == "cluster" and j["kind"] == "backup"
    ]
    legacy = {
        str(j["job_id"])
        for j in backup_jobs
        if "type" in (j.get("raw") or {}) and (j.get("raw") or {}).get("type") != "vzdump"
    }
    maxfiles_jobs = {
        str(j["job_id"])
        for j in backup_jobs
        if str((j.get("raw") or {}).get("maxfiles") or "").strip() not in ("", "0")
    }
    found = {}
    for entry in entries:
        key = (entry.kind, entry.ident)
        row = rows.get(key)
        card: dict[str, Any] = {"kind": entry.kind, "id": entry.ident, "row_id": None, "state": "on", "text": ""}
        if row is not None:
            at, by = _off_at(row), _off_by(row)
            unknown = (row.get("original") or {}).get("outcome") == "unknown"
            if _synced_after(cluster, at):
                card["state"] = "not_taken" if unknown else "re_enabled"
            else:
                card["state"] = "pending"
            card["row_id"] = row["id"]
            card["text"] = t(f"pve_retention.state_{card['state']}", when=_when(at), by=by)
        card["reason"] = granted.reason(*key) if granted else ""
        card["note"] = granted.note(*key) if granted else ""
        if entry.kind == "job" and entry.ident in legacy:
            card["reason"] = t("pve_retention.legacy_reason")
        if (entry.kind == "storage" and entry.text.startswith("maxfiles=")) or (
            entry.kind == "job" and entry.ident in maxfiles_jobs
        ):
            # The legacy `maxfiles` (the stored text has it only when no `prune-backups` is set): the writer
            # refuses such a storage, so the button says why instead of failing on the click.
            card["reason"] = t("pve_retention.maxfiles_reason")
        found[key] = card
    return found


def off_items(
    cluster: Mapping[str, Any], entries: Iterable[pve_prune.Entry], granted: Rights | None = None
) -> list[dict[str, Any]]:
    """The storages/jobs Backup Sentinel switched off that keep everything now (per the stored data): `off` (a sync
    since confirms it) or `off_unconfirmed`; each with its row to restore."""
    pruning = {(e.kind, e.ident) for e in entries}
    items = []
    for key, row in sorted(_rows(cluster["id"]).items(), key=lambda kv: (kv[0][0] != "storage", kv[0][1])):
        if key in pruning:
            continue
        at = _off_at(row)
        state = "off" if _synced_after(cluster, at) else "off_unconfirmed"
        text = t("pve_retention.state_off", when=_when(at), by=_off_by(row))
        if state == "off_unconfirmed":
            text += t("pve_retention.state_off_unconfirmed")
        items.append(
            {
                "kind": key[0],
                "id": key[1],
                "title": label(*key),
                "row_id": row["id"],
                "state": state,
                "text": text,
                "original": _original_text(row),
                "restore_confirm": restore_confirm(row),
                "reason": granted.reason(*key) if granted else "",
                "note": granted.note(*key) if granted else "",
            }
        )
    return items


def restore_confirm(row: Mapping[str, Any]) -> str:
    """The small confirmation of a restore: the value that comes back (or, for a job that had none, that the
    storage's rule applies again)."""
    original = row.get("original") or {}
    value = original.get("prune_backups")
    if value:
        return t("pve_retention.restore_confirm", value=value)
    return t(f"pve_retention.restore_confirm_none_{original.get('object_kind') or 'storage'}")


def close_gone(cluster_id: int, now: datetime) -> int:
    """Close the open pve_retention rows whose storage/job no longer exists per the stored data (the sync just
    stored it): such a row could never be restored. Audited; returns how many."""
    storages = {s["storage_id"] for s in db.list_pve_storages(cluster_id)}
    jobs = set(_job_storages(cluster_id))
    closed = 0
    for row in db.list_pve_retention(cluster_id):
        original = row.get("original") or {}
        kind, ident = str(original.get("object_kind")), str(original.get("object_id"))
        if (kind == "storage" and ident in storages) or (kind == "job" and ident in jobs):
            continue
        db.mark_restored(row["id"], now)
        _audit("backup-sentinel", "conductor.pve_retention_gone", f"{cluster_id} · {label(kind, ident)}",
               "the object no longer exists in PVE; its remembered original is dropped")  # fmt: skip
        closed += 1
    return closed


# ----- where an object backs up to (the hand-back list) ---------------------------------------


def _places(cluster_id: int) -> dict[tuple[str, str], tuple[str, str]]:
    """(kind, id) -> (pbs host, datastore) of the cluster's PBS storages and backup jobs, from stored data."""
    hosts = proposal_store.pbs_hosts()
    targets = {}
    for target in db.list_pve_pbs_targets(cluster_id):
        targets[target["storage_id"]] = (proposal_store.target_host(target, hosts), str(target["datastore"]))
    found = {("storage", s): place for s, place in targets.items()}
    for job in db.list_scheduled_jobs(cluster_id):
        if job["owner_kind"] != "cluster" or job["kind"] != "backup":
            continue
        storage = str(job.get("storage") or (job.get("raw") or {}).get("storage") or "")
        if storage in targets:
            found[("job", str(job["job_id"]))] = targets[storage]
    return found


def for_datastore(host: str, store: str) -> list[dict[str, Any]]:
    """The open pve_retention rows of every cluster whose storage/job backs up into (host, store): what a
    hand-back of that datastore OFFERS to restore ("PVE-Aufbewahrung wiederherstellen"), never does by itself."""
    return by_datastore().get((host, store), [])


def by_datastore() -> dict[tuple[str, str], list[dict[str, Any]]]:
    """`for_datastore` of every datastore at once (a page builds all its dialogs from one call)."""
    result: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_cluster: dict[int, list[dict[str, Any]]] = {}
    for row in db.list_pve_retention():
        by_cluster.setdefault(row["cluster_id"], []).append(row)
    for cluster in db.list_clusters():
        rows = by_cluster.get(cluster["id"])
        if not rows:
            continue
        places = _places(cluster["id"])
        for row in rows:
            original = row.get("original") or {}
            key = (str(original.get("object_kind")), str(original.get("object_id")))
            if key not in places:
                continue
            result.setdefault(places[key], []).append(
                {
                    "id": row["id"],
                    "label": f"{cluster['name']} · {label(*key)}",
                    "original": _original_text(row),
                    "restore_confirm": restore_confirm(row),
                    "next": f"/clusters/{cluster['slug']}#pve-prune",
                    "when": t("pve_retention.state_off", when=_when(_off_at(row)), by=_off_by(row)),
                }
            )
    return result


# ----- the two writes -------------------------------------------------------------------------


def _store(cluster_id: int, kind: str, ident: str, value: str | None) -> None:
    if kind == "storage":
        db.set_pve_storage_prune(cluster_id, ident, value or "")
    else:
        db.set_backup_job_prune(cluster_id, ident, value)


def _note(row_id: int, **fields: Any) -> None:
    row = db.get_takeover(row_id) or {}
    db.update_takeover_original(row_id, {**dict(row.get("original") or {}), **fields})


def _refusal(exc: APIError) -> str:
    if "modified configuration" in str(exc):
        return "conflict"
    if getattr(exc, "status", None) in (401, 403):
        return "denied"
    return "failed"


def _reset_readiness() -> None:
    from app.services.conductor import readiness  # it reads pve_prune; imported late

    readiness.reset()


def switch_off(cluster: Mapping[str, Any], kind: str, ident: str, by: str, now: datetime | None = None) -> Outcome:
    """Set `prune-backups=keep-all=1` on one storage/job the box offers (see the module docstring)."""
    now = now or datetime.now(UTC)
    what = f"{kind}:{ident}"
    if kind not in KINDS or not any((e.kind, e.ident) == (kind, ident) for e in pve_prune.entries(cluster["id"])):
        return Outcome("refused", "not offered: it does not prune per the stored data", what)
    reason = rights(cluster, [(kind, ident)]).reason(kind, ident)
    if reason:
        return Outcome("denied", reason, what)
    target = f"{cluster.get('name') or cluster['id']} · {label(kind, ident)}"
    made: dict[str, Any] = {}

    def remember(original: str | None, raw: Any) -> None:
        row_id, created = db.remember_pve_retention(cluster["id"], kind, ident, original, by, now, raw)
        made.update(row_id=row_id, created=created)

    write = pve_write.storage_keep_all if kind == "storage" else pve_write.job_keep_all
    try:
        change = write(cluster, ident, remember)
    except pve_write.LegacyJob as exc:
        if made.get("created"):
            db.mark_restored(made["row_id"], now)
        return Outcome("legacy", str(exc), what)
    except pve_write.LegacyMaxfiles as exc:
        if made.get("created"):
            db.mark_restored(made["row_id"], now)
        return Outcome("maxfiles", str(exc), what)
    except pve_write.AlreadyKeepAll as exc:
        # PVE keeps everything there already (the stored value was stale or unknown): nothing to do,
        # and the box stops offering it at once.
        _store(cluster["id"], kind, ident, pve_write.KEEP_ALL)
        return Outcome("already", str(exc), what)
    except ValueError as exc:
        if made.get("created"):
            db.mark_restored(made["row_id"], now)
        return Outcome("refused", str(exc), what)
    except pve_write.NotSent as exc:
        return Outcome("not_sent", _short(exc), what)
    except APIError as exc:
        if getattr(exc, "status", None) is None:
            _note(made["row_id"], off_at=now.isoformat(), off_by=by, outcome="unknown")
            _audit(
                by,
                "conductor.pve_retention_off",
                target,
                f"prune-backups -> keep-all=1: outcome UNKNOWN ({_short(exc)})",
            )
            return Outcome("unknown", _short(exc), what)
        if made.get("created"):
            db.mark_restored(made["row_id"], now)  # refused by PVE: nothing changed there
        _audit(by, "conductor.pve_retention_off", target, f"prune-backups NOT changed: PVE refused ({_short(exc)})")
        return Outcome(_refusal(exc), _short(exc), what)
    _note(made["row_id"], off_at=now.isoformat(), off_by=by, outcome="ok")
    if change.read_back:
        _store(cluster["id"], kind, ident, change.after)
    details = f"prune-backups {change.before or '(none)'} -> {pve_write.KEEP_ALL}"
    details += f"; read back: {change.after or '(none)'}" if change.read_back else "; not read back"
    if not made.get("created"):
        stored = (db.get_takeover(made["row_id"]) or {}).get("original") or {}
        details += (
            f"; remembered original replaced: {stored.get('previous_prune_backups') or '(none)'}"
            f" -> {stored.get('prune_backups') or '(none)'}"
        )
    _audit(by, "conductor.pve_retention_off", target, details)
    _reset_readiness()
    return Outcome("off" if change.read_back else "off_unconfirmed", "", what)


def restore(takeover_id: int, by: str, now: datetime | None = None) -> Outcome:
    """Put back the remembered original of one open pve_retention row (the string, or delete when it had none)."""
    now = now or datetime.now(UTC)
    row = db.get_takeover(takeover_id)
    if not row or row["kind"] != db.PVE_RETENTION or row.get("restored_at") is not None:
        return Outcome("refused", "no open PVE retention row")
    cluster = _cluster_by_id(row.get("cluster_id"))
    original = row.get("original") or {}
    kind, ident = str(original.get("object_kind")), str(original.get("object_id"))
    what = f"{kind}:{ident}"
    if cluster is None or kind not in KINDS:
        return Outcome("refused", "the cluster or the object is gone", what)
    reason = rights(cluster, [(kind, ident)]).reason(kind, ident)
    if reason:
        return Outcome("denied", reason, what)
    value = original.get("prune_backups")
    target = f"{cluster.get('name') or cluster['id']} · {label(kind, ident)}"
    write = pve_write.restore_storage if kind == "storage" else pve_write.restore_job
    try:
        change = write(cluster, ident, value)
    except pve_write.NotAsLeft as exc:
        return Outcome("changed", str(exc), what)
    except ValueError as exc:
        return Outcome("refused", str(exc), what)
    except pve_write.NotSent as exc:
        return Outcome("not_sent", _short(exc), what)
    except APIError as exc:
        if getattr(exc, "status", None) is None:
            _audit(by, "conductor.pve_retention_restore", target, f"restore: outcome UNKNOWN ({_short(exc)})")
            return Outcome("unknown", _short(exc), what)
        _audit(
            by, "conductor.pve_retention_restore", target, f"prune-backups NOT restored: PVE refused ({_short(exc)})"
        )
        return Outcome(_refusal(exc), _short(exc), what)
    db.mark_restored(row["id"], now)
    if change.read_back:
        _store(cluster["id"], kind, ident, change.after)
    none = "(none: the storage's rule applies)" if kind == "job" else "(none)"
    if change.sent:
        details = f"prune-backups {change.before} -> {value or none}"
    else:
        details = f"prune-backups was {value or none} already; nothing sent"
    _audit(by, "conductor.pve_retention_restore", target, details)
    _reset_readiness()
    return Outcome("restored" if change.sent else "restored_already", "", what)


def notice(query: Mapping[str, str]) -> dict[str, Any] | None:
    """The result line after a write (`?pve=<code>&pve_what=<kind>:<id>`)."""
    code = query.get("pve")
    if code not in NOTICES:
        return None
    kind, _, ident = str(query.get("pve_what") or "").partition(":")
    what = label(kind, ident) if kind in KINDS and _IDENT.fullmatch(ident) else t("pve_retention.this_object")
    return {"ok": code in _OK, "text": t(f"pve_retention.notice_{code}", what=what)}
