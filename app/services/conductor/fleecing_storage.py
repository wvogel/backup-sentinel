"""A fleecing storage that preallocates its images: the warning in the cluster's settings and its one-click fix.

PVE creates a fleecing image per disk before a backup, under the storage's lock, which it holds for about a
minute at most. On a file-based storage (dir, NFS, CIFS, ...) the image is a qcow2 created with the storage's
`preallocation` - by default `metadata`: for a disk of several TiB that writes more than a gigabyte of tables
to the NAS first, outlasts the lock, and the backup aborts ("'storage-<id>'-locked command timed out"). With
`preallocation off` the image is there at once.

`warnings`: the storages the cluster's settings use for fleecing (default, per node, per guest) that are
file-based and not `off`, from the stored storage list (nothing asked of PVE). `switch_off`: the one write
(`pve_write.storage_preallocation_off`), after the same rights check as PVE's retention; audited; the stored
value follows what PVE answered. Only ever on the operator's click."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app import db
from app.i18n import t
from app.services.api_client import APIError
from app.services.conductor import pve_retention, pve_write

NOTICES = ("off", "off_unconfirmed", "already", "denied", "refused", "not_sent", "unknown", "failed")
_OK = {"off", "off_unconfirmed", "already"}
UNKNOWN = "?"  # not read since the column exists: no warning until the next sync


@dataclass(frozen=True)
class Outcome:
    code: str  # one of NOTICES
    detail: str = ""
    storage: str = ""


def used(default: str | None, nodes: Mapping[str, str | None], guests: Iterable[str | None]) -> set[str]:
    """The storage ids the settings name for fleecing ("", "default", "off" and None name none)."""
    return {v for v in (default, *nodes.values(), *guests) if v and v not in ("default", "off")}


def warnings(storages: Iterable[Mapping[str, Any]], used_ids: Iterable[str]) -> list[dict[str, str]]:
    """[{"storage", "value"}] of the used fleecing storages that preallocate, sorted ("value": as PVE has it,
    its default `metadata` when not set)."""
    wanted = set(used_ids)
    return [
        {"storage": s["storage_id"], "value": s.get("preallocation") or "metadata"}
        for s in sorted(storages, key=lambda s: s["storage_id"])
        if s["storage_id"] in wanted
        and s.get("type") in pve_write.FILE_STORAGE_TYPES
        and (s.get("preallocation") or "") not in (pve_write.PREALLOCATION_OFF, UNKNOWN)
    ]


def switch_off(cluster: Mapping[str, Any], storage_id: str, by: str) -> Outcome:
    """Set `preallocation=off` on one storage the warning offers."""
    rows = {s["storage_id"]: s for s in db.list_pve_storages(cluster["id"])}
    row = rows.get(storage_id)
    if row is None or row.get("type") not in pve_write.FILE_STORAGE_TYPES:
        return Outcome("refused", "not a file-based storage of this cluster", storage_id)
    reason = pve_retention.rights(cluster, [("storage", storage_id)]).reason("storage", storage_id)
    if reason:
        return Outcome("denied", reason, storage_id)
    target = f"{cluster.get('name') or cluster['id']} · {storage_id}"
    try:
        change = pve_write.storage_preallocation_off(cluster, storage_id)
    except pve_write.AlreadyOff:
        db.set_pve_storage_preallocation(cluster["id"], storage_id, pve_write.PREALLOCATION_OFF)
        return Outcome("already", "", storage_id)
    except ValueError as exc:
        return Outcome("refused", str(exc), storage_id)
    except pve_write.NotSent as exc:
        return Outcome("not_sent", pve_retention._short(exc), storage_id)
    except APIError as exc:
        unknown = getattr(exc, "status", None) is None
        outcome = "outcome UNKNOWN" if unknown else "NOT changed: PVE refused"
        pve_retention._audit(by, "conductor.fleecing_preallocation_off", target,
                             f"preallocation {outcome} ({pve_retention._short(exc)})")  # fmt: skip
        return Outcome("unknown" if unknown else "failed", pve_retention._short(exc), storage_id)
    if change.read_back:
        db.set_pve_storage_preallocation(cluster["id"], storage_id, change.after or "")
    else:
        db.set_pve_storage_preallocation(cluster["id"], storage_id, pve_write.PREALLOCATION_OFF)
    details = f"preallocation {change.before or '(default: metadata)'} -> off"
    details += f"; read back: {change.after or '(none)'}" if change.read_back else "; not read back"
    pve_retention._audit(by, "conductor.fleecing_preallocation_off", target, details)
    return Outcome("off" if change.read_back else "off_unconfirmed", "", storage_id)


def notice(query: Mapping[str, str]) -> dict[str, Any] | None:
    """The toast after the click (`?fleecing_pre=<code>&fleecing_storage=<id>`)."""
    code = query.get("fleecing_pre")
    if code not in NOTICES:
        return None
    storage = str(query.get("fleecing_storage") or "")
    if not pve_write._STORAGE_ID.fullmatch(storage):
        storage = "?"
    return {"ok": code in _OK, "title": t("conductor.prealloc_title", storage=storage),
            "msg": t(f"conductor.prealloc_{code}")}  # fmt: skip
