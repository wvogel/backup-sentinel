"""The maintenance light of a PBS: how costly a restart of it would be right now.

Pure (no I/O, no clock): it reads the last tick's `State` and real plan, so a
web request never asks a server.

- green: nothing running and nothing due within the next hour;
- yellow: only what is cheap to interrupt runs (a verify group, a prune, a
  backup — redone cheaply thanks to the surviving bitmap), or something is due
  within the hour (it would start there);
- red: a sync (also when another PBS pulls FROM this one; the delta is
  reloaded), a GC (abort loses everything) or a restore runs.

"Due" covers what the real plan would start now (its actions on this PBS's
datastores, or pulling from them) and a GC of a datastore under conduction
whose interval ends within the hour, and (stage 5) a queued restore test reading from a datastore in dry run
or active that the planner lets start now ("due_restore"; one that waits is listed as "wait_restore" and
changes no colour). It cannot cover what only the PBS's own
schedules or PVE's jobs will start later: those are not in the state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.services.conductor.model import Action, DsKey, GroupKey, RestoreVerdict, State, Task

HORIZON = timedelta(hours=1)
# kind of a running task -> (colour, i18n key of what an interruption costs)
_RUNNING = {
    "sync": ("red", "sync"),
    "gc": ("red", "gc"),
    "restore": ("red", "restore"),
    "verify": ("yellow", "verify"),
    "prune": ("yellow", "prune"),
    "backup": ("yellow", "backup"),
}
_DUE = {"start_backup", "start_sync", "start_verify", "start_gc", "prune"}
_ORDER = {"red": 0, "yellow": 1, "green": 2}


@dataclass(frozen=True, slots=True)
class LightLine:
    kind: str  # a task kind (running) or "due_<kind>"
    what: str  # "store" / "store | ns | vm/100" / "store ← host | store"
    since: datetime | None  # when it started (running) or is due (due)
    cost_key: str  # what an interruption costs (i18n suffix)
    key: GroupKey | None = None  # the group `what` ends with (the page puts the guest's name before it)


@dataclass(frozen=True, slots=True)
class Light:
    color: str  # green | yellow | red
    lines: tuple[LightLine, ...]
    free_from: datetime | None  # best effort, only when every running task has an estimate


PATH = " | "  # datastore | namespace | group; the page puts the PBS in front (timeline_view.PATH)


def _ns(ns: str) -> str:
    """A namespace as its name: a task's worker id spells it "ns/a/ns/b"."""
    parts = (ns or "").split("/")
    if len(parts) % 2 == 0 and all(p == "ns" for p in parts[::2]):
        return "/".join(parts[1::2])
    return ns or ""


def _where(ds: DsKey, ns: str = "", group: str = "") -> str:
    return PATH.join(p for p in (ds[1], _ns(ns), group) if p)


def _running_line(task: Task, host: str) -> tuple[str, LightLine] | None:
    """(colour, line) of a running task on this PBS, or None for a kind that does not count."""
    color_cost = _RUNNING.get(task.kind)
    if color_cost is None:
        return None
    color, cost = color_cost
    if task.kind == "sync" and task.ds[0] != host:  # another PBS pulls from this one
        src = task.src[1] if task.src else "?"
        return "red", LightLine("sync", f"{src} → {task.ds[0]}{PATH}{task.ds[1]}", task.started, "pulled")
    what = _where(task.ds, task.ns, task.group)
    if task.kind == "sync" and task.src is not None:
        what = f"{task.ds[1]} ← {task.src[0]}{PATH}{task.src[1]}"
    # the namespace as its name: that is how the guests' names are looked up
    key = (*task.ds, _ns(task.ns or ""), task.group) if task.group and what.endswith(task.group) else None
    return color, LightLine(task.kind, what, task.started, cost, key)


def _due_lines(state: State, plan: list[Action], host: str, now: datetime) -> list[LightLine]:
    lines: list[LightLine] = []
    for a in plan:
        if a.kind not in _DUE:
            continue
        if (a.ds is not None and a.ds[0] == host) or (a.src is not None and a.src[0] == host):
            ds = a.ds if a.ds is not None else a.src
            key = (*ds, a.ns or "", a.group) if a.group else None
            lines.append(LightLine("due_" + a.kind.removeprefix("start_"), _where(ds, a.ns, a.group), now, "due", key))
    planned_gc = {a.ds for a in plan if a.kind == "start_gc"}
    for d in state.datastores:
        if d.key[0] != host or d.mode == "off" or d.last_gc_end is None or d.key in planned_gc:
            continue
        due = d.last_gc_end + timedelta(days=d.gc_interval_days)
        if now <= due <= now + HORIZON:
            lines.append(LightLine("due_gc", d.key[1], due, "due"))
    return lines


def _free_from(
    tasks: list[Task], gc_est_s: Mapping[DsKey, int] | None, verify_est_s: Mapping[GroupKey, int] | None
) -> datetime | None:
    """When the running tasks are probably done: only when each has an estimate (a GC's or a verify group's last run)."""
    ends: list[datetime] = []
    for t in tasks:
        if t.kind == "gc":
            est = (gc_est_s or {}).get(t.ds)
        elif t.kind == "verify":
            est = (verify_est_s or {}).get((*t.ds, t.ns, t.group))
        else:
            est = None
        if est is None:
            return None
        ends.append(t.started + timedelta(seconds=est))
    return max(ends) if ends else None


def pbs_light(
    state: State,
    plan: list[Action],
    host: str,
    now: datetime,
    *,
    gc_est_s: Mapping[DsKey, int] | None = None,
    verify_est_s: Mapping[GroupKey, int] | None = None,
    restore: Sequence[RestoreVerdict] = (),
) -> Light:
    """The light of the PBS `host` (canonical lower-case host) on the last tick's state and real plan."""
    mine = [t for t in state.tasks if t.ds[0] == host or (t.kind == "sync" and t.src is not None and t.src[0] == host)]
    lines: list[LightLine] = []
    colors: list[str] = []
    for task in mine:
        found = _running_line(task, host)
        if found is not None:
            colors.append(found[0])
            lines.append(found[1])
    due = _due_lines(state, plan, host, now)
    # --- restore tests (stage 5) ---
    waits: list[LightLine] = []
    for v in restore:
        if v.group[0] != host or v.mode not in ("dry_run", "active"):
            continue
        where = _where((v.group[0], v.group[1]), v.group[2], v.group[3])
        if v.start:
            due.append(LightLine("due_restore", where, now, "due", v.group))
        else:
            waits.append(LightLine("wait_restore", where, now, v.reason, v.group))
    # --- end restore tests ---
    if due and not colors:
        colors.append("yellow")
    color = min(colors, key=_ORDER.__getitem__) if colors else "green"
    order = {"sync": 0, "gc": 1, "restore": 2, "verify": 3, "prune": 4, "backup": 5}
    lines.sort(key=lambda ln: (order.get(ln.kind, 9), ln.since or now))
    running_tasks = [t for t in mine if t.kind in _RUNNING]
    return Light(color, tuple(lines + due + waits), _free_from(running_tasks, gc_est_s, verify_est_s))
