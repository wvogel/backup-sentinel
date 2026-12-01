"""Conductor activity for the reports (stage 5): what Sentinel ran itself, what it held back on purpose,
and every switch and takeover — per datastore, for a period.

`summarize(...)` is pure; `section(...)` reads (no call to PVE or PBS) and summarizes. Counting rules (the
operator's report rules):

- per datastore and kind: carried out (ok), failed, aborted, outcome unknown — from Sentinel's own tasks
  (`conductor_tasks`) started in the period; a running one is not counted. A failed, aborted or unknown
  attempt followed later in the period by a successful one of the same group, kind and snapshot is
  superseded and not counted at all;
- held: the moments the executor or the restore gate waited on purpose (`conductor_decision_days`, mode
  'active'); for restore tests: released (`restore_start`) and held (a wait);
- percent: whole and truncated (`nis2_metrics.whole_pct`), never for restore tests;
- events: every switch, activation, hand-back and change of mode, with its date only and without any
  detail text (no failure text reaches a report); a cluster's take and hand-back (stage 3) also list the
  PVE backup jobs switched off/on and the emergency backup jobs created/removed, by id.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.config import DEFAULT_TIMEZONE
from app.services.nis2_metrics import whole_pct

DsKey = tuple[str, str]

ROLLUP_DAYS = 12  # the decisions are kept 14 days: the last 12 local days are rebuilt each time
REPORT_HORIZON_DAYS = 85  # own tasks are kept 90 days: an older period shows no section rather than a wrong one
KIND_ORDER = ("backup", "sync", "verify", "gc", "prune", "protect", "unprotect", "restore_test")
RESTORE_KIND = "restore_test"
RESTORE_START = "restore_start"
# Decision kind -> task kind (dryrun.TASK_KIND; restore_test stays itself). abort and restore_test_manual
# rows are not counted.
_DECISION_KIND = {
    "start_backup": "backup",
    "start_sync": "sync",
    "start_verify": "verify",
    "start_gc": "gc",
    "prune": "prune",
    "protect": "protect",
    "unprotect": "unprotect",
    RESTORE_KIND: RESTORE_KIND,
}
_FAILED_OUTCOMES = ("failed", "aborted", "unknown")
_EVENT_KEYS = {
    "conductor.switch": "switch",
    "conductor.activate": "activate",
    "conductor.hand_back": "hand_back",
    "conductor.datastore": "datastore_mode",
    "conductor.cluster": "cluster_mode",
    "conductor.pve_retention_off": "pve_off",
    "conductor.pve_retention_restore": "pve_restore",
    # stage 3: a cluster's own backups (target = the cluster's slug; see _cluster_events)
    "conductor.cluster_activate": "cluster_activate",
    "conductor.cluster_hand_back": "cluster_hand_back",
    "conductor.cluster_hand_back_item": "pve_jobs_on",
    "conductor.cluster_switch": "cluster_switch",
    # a cluster's maintenance windows (target = the cluster's slug; details "<action>: <window> — <reason>")
    "conductor.maintenance_created": "maintenance_created",
    "conductor.maintenance_changed": "maintenance_changed",
    "conductor.maintenance_deleted": "maintenance_deleted",
    "conductor.maintenance_ended": "maintenance_ended",
    "conductor.maintenance_extended": "maintenance_extended",
    # stage 4: a route's own pulls (target "<src host>/<store>[/ns] -> <dst host>/<store>[/ns]"; see _route_events)
    "conductor.route_activate": "route_activate",
    "conductor.route_hand_back": "route_hand_back",
    "conductor.route_mode": "route_mode",
}
# Audit keys that are never an event: a refused take changed nothing on PVE.
_NOT_EVENTS = frozenset({"conductor.cluster_activate_refused"})
# Every event the report can list (labels nis2.conductor_event_<event>, de and en).
EVENTS = (
    "switch", "activate", "hand_back", "datastore_mode", "cluster_mode", "pve_off", "pve_restore",
    "cluster_activate", "cluster_hand_back", "cluster_switch", "pve_jobs_off", "pve_jobs_on",
    "emergency_backup_created", "emergency_backup_removed",
    "route_activate", "route_hand_back", "route_mode", "sync_jobs_off", "sync_jobs_on", "emergency_sync_created",
    "emergency_sync_removed", "other_takeover",
    "maintenance_created", "maintenance_changed", "maintenance_deleted", "maintenance_ended",
    "maintenance_extended",
)  # fmt: skip
_MAINTENANCE_EVENTS = ("maintenance_created", "maintenance_changed", "maintenance_deleted", "maintenance_ended",
                       "maintenance_extended")  # fmt: skip
# The job lists a cluster's take / hand-back names in its audit details ("<label>: a, b; ..."): only the job
# ids are shown, never a reason or a failure (the "skipped" part is not read at all).
_CLUSTER_LISTS = {
    "cluster_activate": (("disabled", "pve_jobs_off"), ("emergency created", "emergency_backup_created")),
    "cluster_hand_back": (("restored", "pve_jobs_on"), ("emergency removed", "emergency_backup_removed")),
}
_JOB_ID = re.compile(r"[\w.:-]+")
_MODE = re.compile(r"(?:^|[,;]\s*)mode=(\w+)")
_MODE_CHANGE = re.compile(r"\bmode (\w+) -> (\w+)")
# A PVE write that did not take effect (refused, outcome unknown) is not an event of the report.
_PVE_NOT_DONE = ("NOT changed", "NOT restored", "UNKNOWN")


def held_reasons() -> frozenset[str]:
    """Reasons of a decision that held something back on purpose: something else was running or chosen, a
    switch held it, a guard limited it, every wait of the restore gate except its own failure, and (stage 3)
    a backup waiting for its node, a slot, its last run's result, the night window, PVE's lock or a maintenance
    window of its cluster. A backup
    that cannot happen at all (guest gone, moved, no target, refused) is not a hold. (Stage 4) a pull waiting
    for its route's switch, a free slot, a namespace pull, a busy end, its back-off or a stopped cluster; a
    pull not needed (`offsite_pulled_this_cycle`) is neither held nor failed."""
    from app.services.conductor import backup_exec, executor, planner, restore_gate, sync_exec

    pull_waits = {
        sync_exec.ROUTE_NOT_ACTIVE, sync_exec.NO_FREE_SLOT, sync_exec.NAMESPACE_PULL_RUNNING, sync_exec.END_BUSY,
        sync_exec.BACKED_OFF, sync_exec.CLUSTER_STOP,
    }  # fmt: skip
    backup_waits = {
        backup_exec.NODE_BUSY, backup_exec.SLOT_FULL, backup_exec.OWN_OPEN, backup_exec.OUTSIDE_NIGHT,
        backup_exec.GUEST_LOCKED, backup_exec.CLUSTER_MAINTENANCE,
    }  # fmt: skip

    waits = {
        executor.ALREADY_RUNNING, executor.GC_RUNNING, executor.VERIFY_RUNNING, executor.PRUNE_RUNNING,
        executor.HELD_BY_SWITCH, executor.SWITCHED_OFF, executor.GUARD_ONE_START, executor.GUARD_PRUNE_LIMIT,
        executor.GUARD_PROTECT_LIMIT,
    }  # fmt: skip
    return frozenset(waits | backup_waits | pull_waits | set(planner.RESTORE_WAITS) | {restore_gate.WAIT_UNKNOWN})


def failed_reasons() -> frozenset[str]:
    """Reasons of a decision that could not be carried out (counted as failed, not as held)."""
    from app.services.conductor import executor, restore_gate, sync_exec

    return frozenset(
        {executor.NO_CONNECTION, executor.RECHECK_FAILED, executor.PERMISSION_HELD, restore_gate.WAIT_ERROR,
         sync_exec.OWNER_UNREADABLE, sync_exec.SLOT_SCHEDULED}
    )  # fmt: skip


def outcome(task: Mapping[str, Any]) -> str:
    """ok | failed | aborted | unknown | running of an own task's row."""
    from app.services.conductor.executor import ABORT_PREFIX

    if task.get("ended_at") is None:
        return "running"
    if task.get("ok") is True:
        return "ok"
    if task.get("ok") is False:
        return "failed"
    return "aborted" if str(task.get("detail") or "").startswith(ABORT_PREFIX) else "unknown"


def _kind_sort(kind: str) -> tuple[int, str]:
    return (KIND_ORDER.index(kind), "") if kind in KIND_ORDER else (len(KIND_ORDER), kind)


def _attempt_key(task: Mapping[str, Any]) -> tuple:
    return (
        task["pbs_host"],
        task["store"],
        task.get("ns") or "",
        task.get("grp") or "",
        task["kind"],
        task.get("snapshot_time"),
    )


# Kinds whose task names its snapshot: an attempt is the same attempt only for the same snapshot.
_SNAPSHOT_KINDS = ("verify", "protect", "unprotect")
# Other kinds (backup, GC, prune, sync): a failure counts as retried only by a success this soon after it.
RETRY_WINDOW = timedelta(hours=24)


def _counted(tasks: Iterable[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], str]]:
    """(task, outcome) of the ended tasks that count. A failed/aborted/unknown attempt is superseded (not
    counted) by a later success of the same group and kind — for a kind that names its snapshot, of the same
    snapshot; for the others only within RETRY_WINDOW after the failure."""
    ended = [(t, outcome(t)) for t in sorted(tasks, key=lambda t: t["started_at"]) if outcome(t) != "running"]
    oks: dict[tuple, list[datetime]] = {}
    for t, result in ended:
        if result == "ok":
            oks.setdefault(_attempt_key(t), []).append(t["started_at"])

    def superseded(t: Mapping[str, Any]) -> bool:
        later = [at for at in oks.get(_attempt_key(t), ()) if at > t["started_at"]]
        if t["kind"] in _SNAPSHOT_KINDS:
            return bool(later)
        return any(at - t["started_at"] <= RETRY_WINDOW for at in later)

    return [(t, result) for t, result in ended if result == "ok" or not superseded(t)]


def _date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()


def _pbs_name(names: Mapping[str, str], host: str) -> str:
    return names.get(host) or names.get(host.lower()) or host


def _job_ids(details: str, label: str) -> list[str]:
    """The job ids of the part `<label>: a, b (note), ...` of a cluster's audit details ("-" = none)."""
    for part in details.split(";"):
        name, sep, items = part.strip().partition(": ")
        if sep and name == label:
            ids = [m.group(0) for item in items.split(",") if (m := _JOB_ID.match(item.strip()))]
            return [i for i in ids if i != "-"]
    return []


def _cluster_events(row: Mapping[str, Any], event: str, tz: ZoneInfo) -> list[dict[str, Any]]:
    """Stage 3's events of one cluster (target = its slug): the switch itself and, for a take or hand-back,
    the PVE backup jobs switched off/on and the emergency backup jobs created/removed (their ids only)."""
    key = str(row["key"])
    slug = str(row.get("target") or "")
    details = str(row.get("details") or "")
    when = _date(row["created_at"], tz)

    def one(name: str, change: str) -> dict[str, Any]:
        return {"date": when, "event": name, "target": slug, "change": change, "slugs": [slug] if slug else None}

    if event == "cluster_switch":
        old, _sep, new = details.partition(" -> ")
        return [one(event, f"{(old.split() or [''])[0]} → {(new.split() or [''])[0]}" if new else "")]
    if event == "pve_jobs_on":  # conductor.cluster_hand_back_item: "<job>: enable" | "<job>: dismiss"
        job, _sep, action = details.partition(": ")
        return [one(event, job.strip())] if action.strip() == "enable" and job.strip() else []
    found = _MODE_CHANGE.search(details)
    if found is None:
        return []  # a take refused half-way (undone): nothing changed
    if key == "conductor.cluster_activate" and found.group(2) != "active":
        return []
    out = [one(event, f"{found.group(1)} → {found.group(2)}")]
    for label, name in _CLUSTER_LISTS.get(event, ()):
        ids = _job_ids(details, label)
        if ids:
            out.append(one(name, ", ".join(ids)))
    return out


def _maintenance_event(row: Mapping[str, Any], event: str, tz: ZoneInfo) -> dict[str, Any]:
    """A maintenance window created, changed, deleted or ended early: the cluster and the window in language-
    neutral words ("once · 2026-12-01 22:00 · 120 min", "weekly_1 · 22:00 · 120 min"; a change "old → new"),
    never its reason (free text)."""
    slug = str(row.get("target") or "")
    details = str(row.get("details") or "")
    _action, _sep, rest = details.partition(": ")
    window = rest.split(" — ", 1)[0].strip().replace(" -> ", " → ")
    return {"date": _date(row["created_at"], tz), "event": event, "target": slug, "change": window,
            "slugs": [slug] if slug else None}  # fmt: skip


def _route_target(target: str, names: Mapping[str, str]) -> tuple[str, list[DsKey]]:
    """ "a/s[/ns] -> b/t[/ns]" with display names, and the two datastores; a target of another shape as it is."""
    shown, stores = [], []
    for end in target.split(" -> "):
        host, sep, rest = end.strip().partition("/")
        if not sep:
            return target, []
        shown.append(f"{_pbs_name(names, host)}/{rest}")
        stores.append((host, rest.split("/", 1)[0]))
    return " → ".join(shown), stores


def _route_events(
    row: Mapping[str, Any], event: str, names: Mapping[str, str], slugs_by_store: Mapping[DsKey, list[str]],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:  # fmt: skip
    """Stage 4's events of one route: its switch, and for a takeover / hand-back the PBS sync jobs whose
    schedule Sentinel took away / gave back (ids only) and the emergency sync job created / removed. A takeover
    stopped half-way is no takeover, but the jobs it already took over are listed (they were changed)."""
    details = str(row.get("details") or "")
    shown, stores = _route_target(str(row.get("target") or ""), names)
    slugs = sorted({s for key in stores for s in slugs_by_store.get(key, [])}) or None
    when = _date(row["created_at"], tz)

    def one(name: str, change: str) -> dict[str, Any]:
        return {"date": when, "event": name, "target": shown, "change": change, "slugs": slugs}

    if event == "route_mode":  # "<old> -> <new>", the route's id as its target
        old, _sep, new = details.partition(" -> ")
        return [one(event, f"{(old.split() or [''])[0]} → {(new.split() or [''])[0]}")] if new else []
    found = _MODE_CHANGE.search(details)
    if found is None:
        return []
    out = []
    if event == "route_activate":
        if found.group(2) == "active" and "(stopped" not in details:
            out.append(one(event, f"{found.group(1)} → {found.group(2)}"))
            if "emergency sync job left" not in details:
                out.append(one("emergency_sync_created", ""))
        if ids := _job_ids(details, "disabled"):
            out.append(one("sync_jobs_off", ", ".join(ids)))
        return out
    out.append(one(event, f"{found.group(1)} → {found.group(2)}"))  # route_hand_back
    if ids := _job_ids(details, "restored"):
        out.append(one("sync_jobs_on", ", ".join(ids)))
    if "emergency sync job left" not in details and "emergency sync job kept" not in details:
        out.append(one("emergency_sync_removed", ""))
    return out


def _events(
    row: Mapping[str, Any],
    names: Mapping[str, str],
    slugs_by_store: Mapping[DsKey, list[str]],
    cluster_slugs: Mapping[str, str],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    key = str(row["key"])
    if key in _NOT_EVENTS:
        return []
    event = _EVENT_KEYS.get(key)
    if event in ("cluster_activate", "cluster_hand_back", "cluster_switch", "pve_jobs_on"):
        return _cluster_events(row, event, tz)
    if event in ("route_activate", "route_hand_back", "route_mode"):
        return _route_events(row, event, names, slugs_by_store, tz)
    if event in _MAINTENANCE_EVENTS:
        return [_maintenance_event(row, event, tz)]
    found = _event(row, names, slugs_by_store, cluster_slugs, tz)
    return [found] if found is not None else []


def _event(
    row: Mapping[str, Any],
    names: Mapping[str, str],
    slugs_by_store: Mapping[DsKey, list[str]],
    cluster_slugs: Mapping[str, str],
    tz: ZoneInfo,
) -> dict[str, Any] | None:
    key = str(row["key"])
    target = str(row.get("target") or "")
    details = str(row.get("details") or "")
    event = _EVENT_KEYS.get(key)
    if event is None:
        last = key.rsplit(".", 1)[-1]
        if any(word in last for word in ("activate", "hand_back", "takeover")):
            event = "other_takeover"
        else:
            return None
    change = ""
    if event == "switch":
        old, _sep, new = details.partition(" -> ")
        change = f"{(old.split() or [''])[0]} → {(new.split() or [''])[0]}" if new else ""
    elif event in ("activate", "hand_back"):
        found = _MODE_CHANGE.search(details)
        change = f"{found.group(1)} → {found.group(2)}" if found else ""
    elif event in ("datastore_mode", "cluster_mode"):
        found = _MODE.search(details)
        if found is None:
            return None  # a datastore's or cluster's settings without a change of its switch
        change = found.group(1)
    elif event in ("pve_off", "pve_restore") and any(marker in details for marker in _PVE_NOT_DONE):
        return None  # it did not take effect
    slugs: list[str] | None = None
    shown = target
    if event == "cluster_mode":
        slugs = [target]
    elif event in ("pve_off", "pve_restore"):
        cluster_name = target.split(" · ", 1)[0]
        slug = cluster_slugs.get(cluster_name)
        slugs = [slug] if slug else None
    elif event == "switch":
        shown = target if target == "global" else _pbs_name(names, target)
    elif "/" in target:
        host, store = target.split("/", 1)
        shown = f"{_pbs_name(names, host)}/{store}"
        slugs = list(slugs_by_store.get((host, store), []))
    return {"date": _date(row["created_at"], tz), "event": event, "target": shown, "change": change, "slugs": slugs}


def summarize(
    tasks: Iterable[Mapping[str, Any]],
    decision_days: Iterable[Mapping[str, Any]],
    audit: Iterable[Mapping[str, Any]],
    *,
    names: Mapping[str, str],
    slugs_by_store: Mapping[DsKey, list[str]],
    cluster_slugs: Mapping[str, str],
    tz: str,
) -> dict[str, Any] | None:
    """The report section's data (see the module docstring); None when nothing at all happened."""
    zone = ZoneInfo(tz)
    counts: dict[DsKey, dict[str, dict[str, int]]] = {}

    def cell(key: DsKey, kind: str) -> dict[str, int]:
        return counts.setdefault(key, {}).setdefault(
            kind, {"ok": 0, "failed": 0, "aborted": 0, "unknown": 0, "held": 0}
        )

    for t, result in _counted(tasks):
        cell((t["pbs_host"], t["store"]), t["kind"])[result] += 1
    holds, failures = held_reasons(), failed_reasons()
    for row in decision_days:
        kind = _DECISION_KIND.get(str(row["kind"]))
        if kind is None:
            continue
        key = (row["pbs_host"], row["store"])
        n = int(row["n"])
        if kind == RESTORE_KIND and row["reason"] == RESTORE_START:
            cell(key, kind)["ok"] += n
        elif row["reason"] in holds:
            cell(key, kind)["held"] += n
        elif row["reason"] in failures:
            cell(key, kind)["failed"] += n

    datastores = []
    for key, kinds in counts.items():
        rows = []
        for kind in sorted(kinds, key=_kind_sort):
            c = kinds[kind]
            if not any(c.values()):
                continue
            if kind == RESTORE_KIND:
                rows.append(
                    {"kind": kind, "ok": c["ok"], "failed": c["failed"], "aborted": None, "unknown": None,
                     "held": c["held"], "pct": None}
                )  # fmt: skip
                continue
            done = c["ok"] + c["failed"] + c["aborted"] + c["unknown"]
            rows.append({"kind": kind, **c, "pct": whole_pct(c["ok"], done)})
        if rows:
            datastores.append(
                {
                    "host": key[0],
                    "store": key[1],
                    "label": f"{_pbs_name(names, key[0])} · {key[1]}",
                    "slugs": list(slugs_by_store.get(key, [])),
                    "rows": rows,
                }
            )
    datastores.sort(key=lambda d: (d["label"], d["host"], d["store"]))
    events = [
        e
        for row in sorted(audit, key=lambda r: r["created_at"])
        for e in _events(row, names, slugs_by_store, cluster_slugs, zone)
    ]
    if not datastores and not events:
        return None
    return {"datastores": datastores, "events": events}


def for_cluster(section: Mapping[str, Any] | None, slug: str) -> dict[str, Any] | None:
    """The section narrowed to one cluster: its datastores and the events that concern it (a global or PBS
    switch concerns every cluster); None when nothing is left."""
    if not section:
        return None
    datastores = [d for d in section["datastores"] if slug in (d.get("slugs") or [])]
    events = [e for e in section["events"] if e.get("slugs") is None or slug in e["slugs"]]
    if not datastores and not events:
        return None
    return {"datastores": datastores, "events": events}


# --- I/O ---


def rollup(now: datetime, tz: str = DEFAULT_TIMEZONE) -> None:
    """Rebuild the decisions per day of the last ROLLUP_DAYS local days of `tz` (idempotent). The reports
    count days in the same zone (`section` passes its own)."""
    from app import db_conductor_report

    since_day = now.astimezone(ZoneInfo(tz)).date() - timedelta(days=ROLLUP_DAYS)
    db_conductor_report.rollup_decision_days(since_day, tz)


def _context() -> tuple[dict[str, str], dict[DsKey, list[str]], dict[str, str]]:
    """PBS display names, the clusters whose stored diagram shows a datastore, cluster name -> slug."""
    from app import db
    from app.services import job_view, pbs_topology
    from app.services.conductor import dryrun

    connections = db.list_pbs_connections()
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
    clusters = {c["id"]: c for c in db.list_clusters()}
    slugs_by_store: dict[DsKey, list[str]] = {}
    for cid, topology in sorted(db.list_cluster_topologies().items()):
        cluster = clusters.get(cid)
        if cluster is None:
            continue
        for key in dryrun.topology_stores(topology or {}, hosts):
            slugs_by_store.setdefault(key, []).append(cluster["slug"])
    cluster_slugs = {c["name"]: c["slug"] for c in clusters.values()}
    return pbs_topology.display_names(connections), slugs_by_store, cluster_slugs


def section(start: datetime, end: datetime, *, now: datetime, tz: str) -> dict[str, Any] | None:
    """The conductor's activity in [start, end) for the reports; None when nothing happened or the period
    lies before REPORT_HORIZON_DAYS (own tasks are kept 90 days)."""
    from app import db_conductor_report

    if start < now - timedelta(days=REPORT_HORIZON_DAYS):
        return None
    rollup(now, tz)
    zone = ZoneInfo(tz)
    tasks = db_conductor_report.own_tasks_between(start, end)
    last_day = (end - timedelta(microseconds=1)).astimezone(zone).date()
    days = db_conductor_report.decision_days_between(start.astimezone(zone).date(), last_day)
    audit = db_conductor_report.conductor_audit_between(start, end)
    if not tasks and not days and not audit:
        return None
    names, slugs_by_store, cluster_slugs = _context()
    return summarize(tasks, days, audit, names=names, slugs_by_store=slugs_by_store, cluster_slugs=cluster_slugs, tz=tz)


# --- the weekly report ---

WEEKLY_DAYS = 7


def weekly_lines(section_data: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """(datastore label, "3× Prune · 1× GC · 1 fehlgeschlagen · 2× zurückgehalten") per datastore, in the
    section's order; same counting as the monthly appendix."""
    from app.i18n import ts

    out = []
    for d in (section_data or {}).get("datastores", []):
        parts = []
        failed = aborted = unknown = held = 0
        for row in d["rows"]:
            if row["ok"]:
                key = f"weekly.conductor_kind_{row['kind']}"
                label = ts(key)
                parts.append(ts("weekly.conductor_ran", n=row["ok"], kind=row["kind"] if label == key else label))
            failed += row["failed"] or 0
            aborted += row["aborted"] or 0
            unknown += row["unknown"] or 0
            held += row["held"] or 0
        for n, key in (
            (failed, "weekly.conductor_failed"),
            (aborted, "weekly.conductor_aborted"),
            (unknown, "weekly.conductor_unknown"),
            (held, "weekly.conductor_held"),
        ):
            if n:
                parts.append(ts(key, n=n))
        if parts:
            out.append((d["label"], " · ".join(parts)))
    return out


def weekly_section(now: datetime) -> Any:
    """The weekly report's section "what Sentinel ran itself" over the last WEEKLY_DAYS days (a
    `weekly_report.Section`), or None when nothing happened. Never raises: the weekly mail goes out without
    it when it cannot be read (logged)."""
    import logging

    from app.services import weekly_report

    try:
        data = section(now - timedelta(days=WEEKLY_DAYS), now, now=now, tz=DEFAULT_TIMEZONE)
        lines = weekly_lines(data)
    except Exception:
        logging.getLogger(__name__).exception("Weekly report: the conductor's activity could not be read")
        return None
    if not lines:
        return None
    items = [weekly_report.Item(name=label, detail=detail, tone="info") for label, detail in lines]
    return weekly_report.Section(key="weekly.section_conductor", tone="info", items=items, uncapped=True)
