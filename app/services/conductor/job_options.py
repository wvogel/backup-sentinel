"""The vzdump options Backup Sentinel's run of a guest carries over from the guest's PVE backup job (stage 3; no I/O).

Backup Sentinel's own run must make the snapshot the job would have made (live facts, "consequences" 2): the job's
`mode`, `notes-template`, `performance` and `bwlimit`, and its `fleecing` - unless the guest has a fleecing of
its own in Backup Sentinel, which wins; without one in the job the node's / cluster's applies. The job is the one of the
taken-over jobs (their configs as PVE answered them when they were disabled: `fleecing`/`performance` objects,
`exclude`/`vmid` comma strings) that writes to the guest's target storage and covers the guest, daily before
weekly as the guest's cadence asks, then the lowest id. A guest no job mentions (a guest added since) takes that
storage's `all` job; a guest a job EXCLUDES is not covered by it. Before a takeover there are no remembered jobs:
nothing is carried, only the fleecing chain.

The notes are the exception (v4.20.1): a run without a job, or with a job that has no `notes-template`, still
carries DEFAULT_NOTES - the guest's name, as PVE's own job dialog sets it. A snapshot without a comment is a
bare group on the PBS.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.services.proxmox import _parse_vmid_set, expand_job_vmids
from app.services.schedule import classify_schedule

_MODES = ("snapshot", "suspend", "stop")
DEFAULT_NOTES = "{{guestname}}"  # what PVE's job dialog puts into a new job


@dataclass(frozen=True)
class VzdumpOptions:
    """What a guest's run carries besides vmid/storage (the PVE writer validates and sends it; re-exported there)."""

    mode: str = "snapshot"
    notes_template: str | None = DEFAULT_NOTES
    performance: str | None = None  # "max-workers=<n>[,pbs-entries-max=<n>]"
    bwlimit: int | None = None  # KiB/s; None: not sent
    fleecing: str | None = None  # None: not sent; "0": off; "1,storage=<id>"


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _selects_all(job: Mapping[str, Any]) -> bool:
    return _truthy(job.get("all", 0)) or str(job.get("vmid") or "").strip().lower() == "all"


def _excluded(job: Mapping[str, Any]) -> set[int]:
    return _parse_vmid_set(str(job.get("exclude") or ""))


def covers(job: Mapping[str, Any], vmid: int, all_vmids: set[int]) -> bool:
    """Whether a backup job backs the guest up (`all` minus `exclude`, or its `vmid` list; a pool job: no)."""
    if job.get("pool"):
        return False
    if _selects_all(job):
        chosen = set(all_vmids) | {vmid}
    elif str(job.get("vmid") or "").strip():
        chosen = expand_job_vmids(str(job["vmid"]), set(all_vmids))
    else:
        return False
    return vmid in chosen - _excluded(job)


def covers_enabled(job: Mapping[str, Any]) -> bool:
    """Whether a job is enabled (`enabled` 0/1 seen live; absent = enabled)."""
    return str(job.get("enabled", 1)).strip().lower() not in ("0", "false", "no", "off")


def job_cadence(job: Mapping[str, Any]) -> str:
    return classify_schedule(str(job.get("schedule") or ""))


def job_for(
    vmid: int, storage: str, cadence: str, jobs: Iterable[Mapping[str, Any]], all_vmids: set[int]
) -> Mapping[str, Any] | None:
    """The job whose options the guest's run carries (see the module docstring), or None."""
    on_storage = [j for j in jobs if str(j.get("storage") or "") == storage]
    wanted = "weekly" if cadence == "weekly" else "daily"  # an hourly guest takes its daily job's options

    def rank(job: Mapping[str, Any]) -> tuple:
        kind = job_cadence(job)
        return (kind != wanted, kind != "daily", str(job.get("id") or ""))

    covering = sorted((j for j in on_storage if covers(j, vmid, all_vmids)), key=rank)
    if covering:
        return covering[0]
    if any(vmid in _excluded(j) for j in on_storage):
        return None  # excluded on purpose: not "new"
    fallback = sorted((j for j in on_storage if _selects_all(j)), key=rank)
    return fallback[0] if fallback else None


def performance_text(value: Any) -> str | None:
    """`performance` as vzdump takes it (`max-workers=<n>[,pbs-entries-max=<n>]`) from the job's object (seen
    live) or text; other keys are left out, nothing readable: None."""
    if isinstance(value, str):
        items = dict(p.partition("=")[::2] for p in value.split(",") if "=" in p)
    elif isinstance(value, Mapping):
        items = {str(k): str(v) for k, v in value.items()}
    else:
        return None
    parts = [f"{key}={items[key]}" for key in ("max-workers", "pbs-entries-max") if str(items.get(key, "")).isdigit()]
    return ",".join(parts) if parts and parts[0].startswith("max-workers=") else None


def fleecing_text(value: Any) -> str | None:
    """A job's `fleecing` (object `{"enabled": 1, "storage": "local-lvm"}` seen live, or text) as vzdump takes it:
    "0", "1,storage=<id>", or None (not set / not readable)."""
    if isinstance(value, str):
        parts = [p for p in value.split(",") if p]
        items: dict[str, Any] = {}
        for i, part in enumerate(parts):
            key, sep, val = part.partition("=")
            if not sep and i == 0:
                key, val = "enabled", key
            items[key] = val
    elif isinstance(value, Mapping):
        items = dict(value)
    else:
        return None
    if "enabled" not in items:
        return None
    if not _truthy(items["enabled"]):
        return "0"
    storage = str(items.get("storage") or "")
    return f"1,storage={storage}" if storage else None


def sentinel_fleecing(value: str | None) -> str | None:
    """A fleecing setting of Backup Sentinel's chain (a storage id, "" = off, None = not set) as vzdump takes it."""
    if value is None:
        return None
    return f"1,storage={value}" if value else "0"


def for_guest(
    vmid: int,
    storage: str,
    cadence: str,
    jobs: Iterable[Mapping[str, Any]],
    all_vmids: set[int],
    fleecing_override: str | None,
    fallback_fleecing: str,
) -> VzdumpOptions:
    """The options of the guest's run (see the module docstring). `fleecing_override`: the guest's own fleecing in
    Backup Sentinel (None: none); `fallback_fleecing`: the node's / cluster's ("" = off)."""
    job = job_for(vmid, storage, cadence, list(jobs), all_vmids)
    fleecing = sentinel_fleecing(fleecing_override)
    if job is None:
        return VzdumpOptions(fleecing=fleecing or sentinel_fleecing(fallback_fleecing))
    mode = str(job.get("mode") or "snapshot")
    notes = job.get("notes-template")
    bwlimit = job.get("bwlimit")
    try:
        limit = int(bwlimit) if bwlimit not in (None, "") else 0
    except TypeError, ValueError:
        limit = 0
    return VzdumpOptions(
        mode=mode if mode in _MODES else "snapshot",
        notes_template=str(notes) if notes else DEFAULT_NOTES,
        performance=performance_text(job.get("performance")),
        bwlimit=limit if limit > 0 else None,
        fleecing=fleecing or fleecing_text(job.get("fleecing")) or sentinel_fleecing(fallback_fleecing),
    )
