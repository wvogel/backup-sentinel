"""The dry run as the Run tab shows it: `timeline()`'s data turned into what
the template draws (positions in percent, labels, texts) — no markup here, no
logic in the template.

`build(...)` is pure; `load(cluster, now)` reads what it needs (no call to
PVE or PBS) and calls it. The decisions table and the bars of the chart read
the same row objects: a bar of a virtual task carries `row`, the entry of
`decisions` it comes from.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services import job_view, pbs_activity, pbs_topology, task_log_excerpt, topology_store
from app.services.backup_status import format_duration
from app.services.conductor import (
    backup_exec,
    dryrun,
    executor,
    guest_names,
    maintenance,
    observer,
    proposal_store,
    restore_timeline,
    sync_exec,  # stage 4: offsite
)
from app.services.conductor import settings as chain
from app.services.conductor.planner import PULL_HOLDS
from app.services.human_format import format_bitrate, format_count, format_rate, format_size

BACK = timedelta(hours=24)
WEEK = timedelta(days=7)  # the week view's reach back, loaded on request
AHEAD = timedelta(hours=12)
TICK_HOURS = 3
LATEST_DECISIONS = 30
KINDS = ("backup", "sync", "verify", "gc", "prune")
# Any other kind of PBS task is drawn as "other". Protect / unprotect (a snapshot's flag, set by
# Backup Sentinel only) appear in the legend only when drawn.
KNOWN = (*KINDS, "restore", "protect", "unprotect")
INSTANT = dryrun.INSTANT  # no duration: drawn as a tick at their moment
MAX_BARS = 150  # per row of a lane; beyond that the ones nearest to "now" stay
WIDE = 5  # the week view is five times the usual window: its rows keep five times the bars, its table 3 times the rows
WIDE_ROWS = 3
MAX_JOBS = 1000  # real tasks read for the table: all of the window (the filter covers every row); a bound, not a view
ROWS_PER_PAGE = 20  # lines of the one table on a page (the pager turns them in the browser)
MAX_ROWS = 1000  # lines of the one table (decisions and real tasks): all of the window, paged in the browser
# What a bar needs of its row: its height, the pitch of stacked bars, the room above and below.
BAR_H = 10
PITCH = 14
PAD = 3
MAX_LEVELS = 6
# A short bar stays visible by its stroke; its width is the time it took, down to about half a minute of the
# 36-hour window. (0.3 until v4.20.8: six and a half minutes - backups of a minute each, one after the other,
# overlapped, were stacked and looked as if they had run side by side.) No gap is added between two bars of a
# level for the same reason: what ran one after the other is drawn on one line.
MIN_PCT = 0.02
GAP_PCT = 0.0
# Reasons the planner gives; a kind started without one gets this sentence instead.
DEFAULT_REASON = {
    kind: f"conductor.reason_kind.{kind}"
    for kind in ("sync", "verify", "gc", "prune", "backup", "protect", "unprotect")
}
COUNTED = ("backup", "sync", "verify", "gc")  # what "runs" right now (a prune has no duration)
# The executor's reasons that are no start of their own: the ones whose row says "done" (the others hold the action).
EXECUTED_REASONS = (executor.OUTCOME_UNKNOWN, executor.GLOBAL_STOP)
# ... and the backups' (stage 3): a held start and one PVE refused or did not start are "not started" (seen live,
# v3.43.8: an `own_open` row read "carried out – result not recorded").
HELD_REASONS = (frozenset(executor.REASONS) - set(EXECUTED_REASONS)) | backup_exec.NOT_STARTED_REASONS
BACKUP_KINDS = ("backup", "start_backup", "abort")  # rows whose reasons may be backup_exec's
# The backup reasons whose row names PVE's refusal (from the refused start's own task).
_REFUSAL_REASONS = (backup_exec.PERMISSION_HELD, backup_exec.START_REFUSED)
# --- stage 4: offsite --- the pull executor's reasons hold a start too
HELD_REASONS |= frozenset(sync_exec.REASONS)
# --- end stage 4 ---
# What an active datastore hands to Backup Sentinel (protect / unprotect are Backup Sentinel's only).
DS_DUTIES = ("prune", "gc", "verify", "protect", "unprotect")
STARTS = ("backup", "sync", "verify", "gc")  # held "not started"; the others (prune, protect, abort) "not carried out"
OWN_DAYS = dryrun.OWN_DAYS  # the box is offered while Backup Sentinel has own tasks this recent


@dataclass(frozen=True)
class Info:
    """What the box needs besides the timeline: the switches and what could not be read."""

    cluster_id: int
    cluster_mode: str
    ds_modes: Mapping[tuple[str, str], str] = field(default_factory=dict)
    slow: Collection[tuple[str, str]] = ()
    since: datetime | None = None  # when the dry run started to record
    unreadable: Mapping[Any, str] = field(default_factory=dict)  # observer.unreadable()
    not_ready: Collection[tuple[str, str]] = ()  # observer.verify_not_ready()
    active_since: datetime | None = None  # the earliest switch to active among the shown datastores
    night: Mapping[str, int] | None = None  # an active cluster's night so far (`night_counts`)
    night_span: tuple[datetime, datetime | None] | None = None  # from when until when (`night_span`)
    night_lists: list[dict[str, Any]] = field(default_factory=list)  # its open and failed guests (`night_lists`)
    day: Mapping[str, int] | None = None  # stage 3 (D1): today's hourly runs (`day_counts`)
    # The datastores whose offsite routes into them are all active (Backup Sentinel pulls them): a sync there that is
    # not Backup Sentinel's is the exception and drawn as such.
    sync_active: Collection[tuple[str, str]] = ()
    # Groups not verified again: their last own verify failed and nothing changed since (observer.verify_unchanged()).
    unchanged: Collection[tuple[str, str, str, str]] = ()
    # Groups whose verify waits for a write of them about to come -> "backup" | "pull" (engine.last_verify_waits()).
    waits: Mapping[tuple[str, str, str, str], str] = field(default_factory=dict)
    # Active routes with offsite copies missing and why they are not pulled now (engine.last_pull_holds()).
    pulls: Collection[Mapping[str, Any]] = ()
    # GCs and verifies held for an interrupted pull (engine.last_pull_waits(), `planner.pull_waits`).
    pull_waits: Collection[Mapping[str, Any]] = ()
    # The cluster's maintenance windows around the shown period (`maintenance.Span`, overlapping ones as one):
    # a shaded band across its node lanes, and the text of a backup held by one.
    maintenance: tuple[Any, ...] = ()
    # The cluster's night windows around the shown period ((start, end) in UTC, `night_spans`): a tint behind
    # the lanes its backups run on.
    nights: tuple[tuple[datetime, datetime], ...] = ()
    # Every datastore a route pulls into, whatever the route's switch (no night band there).
    pull_targets: Collection[tuple[str, str]] = ()
    # Per destination datastore the open stretches of each route into it (`pull_windows`): every route by its
    # own windows (the route's, else the app's).
    pull_windows: Mapping[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)


def _pct(moment: datetime, since: datetime, until: datetime) -> float:
    return max(0.0, min(100.0, (moment - since) / (until - since) * 100))


def _num(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def _clock(moment: datetime, tz: tzinfo, with_date: bool = False) -> str:
    return moment.astimezone(tz).strftime("%d.%m. %H:%M" if with_date else "%H:%M")


def _span(start: datetime, end: datetime | None, tz: tzinfo) -> str:
    """The time cell of a table row: from – to (the end with its date only on another day); the start alone while
    it runs or where both fall into the same minute."""
    begin = _clock(start, tz, True)
    if end is None:
        return begin
    other_day = end.astimezone(tz).date() != start.astimezone(tz).date()
    until = _clock(end, tz, other_day)
    return begin if not other_day and until == _clock(start, tz) else f"{begin} – {until}"


def ticks(since: datetime, until: datetime, tz: tzinfo) -> list[dict[str, Any]]:
    """A tick at every third hour of local time inside the window (linear in
    real time: around a clock change two ticks are 2 or 4 hours apart); the
    one at local midnight carries the date. A window of more than two days (the week view) has a tick at
    midnight and noon only."""
    found: dict[datetime, dict[str, Any]] = {}
    day = since.astimezone(tz).date() - timedelta(days=1)
    step = TICK_HOURS if until - since <= timedelta(hours=48) else 12
    for offset in range((until - since).days + 4):
        date = day + timedelta(days=offset)
        for hour in range(0, 24, step):
            at = datetime(date.year, date.month, date.day, hour, tzinfo=tz).astimezone(UTC)
            if since <= at <= until:
                local = at.astimezone(tz)
                found[at] = {
                    "x": _num(_pct(at, since, until)),
                    "label": local.strftime("%H:%M"),
                    "date": local.strftime("%d.%m.") if (local.hour, local.minute) == (0, 0) else "",
                    "midnight": (local.hour, local.minute) == (0, 0),
                }
    return [found[at] for at in sorted(found)]


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" {t('conductor.rt_and')} {items[-1]}"


def running_text(counts: Mapping[str, int]) -> str:
    """ "2 backups and 1 sync" (empty when nothing would run)."""
    parts = [
        t(f"conductor.rt_n_{kind}_{'one' if counts[kind] == 1 else 'other'}", count=counts[kind])
        for kind in COUNTED
        if counts.get(kind)
    ]
    return _join(parts) if parts else ""


def running_counts(decisions: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, int]:
    """How many of the decisions run at `now` (not aborted), per kind that counts."""
    counts = dict.fromkeys(COUNTED, 0)
    for d in decisions:
        if d["kind"] in counts and not d.get("aborted") and d["start"] <= now < (_ends(d) or d["end"]):
            counts[d["kind"]] += 1
    return counts


def _kind(kind: str) -> str:
    return kind if kind in KNOWN else "other"


def headline(counts: Mapping[str, int]) -> str:
    what = running_text(counts)
    return t("conductor.rt_now", what=what) if what else t("conductor.rt_now_none")


def own_headline(counts: Mapping[str, int]) -> str:
    """What Backup Sentinel really runs right now (own open tasks on active datastores)."""
    what = running_text(counts)
    if not what:
        return t("conductor.rt_own_none")
    one = sum(counts.get(kind) or 0 for kind in COUNTED) == 1
    return t("conductor.rt_own_now_one" if one else "conductor.rt_own_now_other", what=what)


def dry_headline(counts: Mapping[str, int]) -> str:
    """The dry run's sentence in a box that also shows real runs: it says "in dry run"."""
    what = running_text(counts)
    return t("conductor.rt_now_dry", what=what) if what else t("conductor.rt_now_dry_none")


def dashboard_line(counts: Mapping[str, int] | None, own: Mapping[str, int] | None = None) -> str:
    """The start page's line: the headline of the box, behind a short label; `counts` None: no dry run
    in the cluster. The real part (`own`: what Backup Sentinel runs on an active datastore) comes first and
    only when something runs."""
    parts = []
    if running_text(own or {}):
        parts.append(own_headline(own or {}))
    if counts is not None:
        sentence = headline(counts)
        # After the colon a sentence goes on in lower case where the language does so
        # (not for the name Backup Sentinel).
        if t("conductor.rt_dash_lower") == "1" and not sentence.startswith("Backup Sentinel"):
            sentence = sentence[:1].lower() + sentence[1:]
        parts.append(f"{t('conductor.rt_dash_prefix')} {sentence}")
    return " ".join(parts)


def reason_text(kind: str, reason: str, active: bool = False) -> str:
    """The sentence for a reason: the one written for the kind (`conductor.reason.<reason>.<kind>`) if there
    is one, else the kind-neutral one. A (virtual) start without a reason gets the sentence of its kind; a
    row of the executor without one has none (empty)."""
    if reason:
        if kind in BACKUP_KINDS:  # stage 3: the reasons of backup_exec (the view's kind of a backup is "backup")
            text = t(f"conductor_backup.reason.{reason}")
            if text != f"conductor_backup.reason.{reason}":
                return text
        if kind:
            key = f"conductor.reason.{reason}.{kind}"
            text = t(key)
            if text != key:
                return text
        return t(f"conductor.reason.{reason}")
    return "" if active else t(DEFAULT_REASON.get(kind, "conductor.reason_kind.backup"))


class _Names:
    """The words of one box: PBS names, guests, lanes."""

    def __init__(self, names: Mapping[str, str]) -> None:
        self.names = names

    def pbs(self, host: str) -> str:
        return self.names.get(host) or self.names.get(host.lower()) or host

    def store(self, host: str, store: str, ns: str = "") -> list[str]:
        return [self.pbs(host), store, *([ns] if ns else [])]


PATH = " | "  # PBS | datastore | namespace: a bar, so it never reads like the slash of vm/100 (operator decision 2026-12-05)
# Reasons that only say "it is due": the norm, so the table's reason column stays empty for them.
PLAIN_REASONS = frozenset({"due_daily", "due_weekly", "due_hourly"})


def _table_reason(code: str, text: str) -> str:
    return "" if not code or code in PLAIN_REASONS else text


def _guest(group: str, guest: str | None) -> str:
    if not group:
        return ""
    return f"{guest} {group}" if guest else group


def _where(bar: Mapping[str, Any], words: _Names) -> list[str]:
    """Where it runs, as the names of its places in reading order."""
    if bar["kind"] == "backup":
        return [bar["node"]] * bool(bar.get("node")) + [PATH.join(words.store(bar["host"], bar["store"], bar["ns"]))]
    if bar["kind"] == "sync" and bar.get("src_host"):
        return [
            PATH.join(words.store(bar["src_host"], bar["src_store"])),
            PATH.join(words.store(bar["host"], bar["store"], bar["ns"])),
        ]
    return [PATH.join(words.store(bar["host"], bar["store"], bar["ns"]))]


def _duration(start: datetime, end: datetime) -> str:
    return format_duration(max(0, int((end - start).total_seconds())))


def tip_rows(times: str, place: str = "") -> list[str]:
    """The first rows under every task's headline, the same for each kind: "Zeit: <when>" and "Ort: <where>"
    (PBS | datastore | namespace; left out where the task has no place). The headline itself names only what
    and whom, and at the right how long it took."""
    rows = [t("conductor.rt_row_time", text=times)]
    if place:
        rows.append(t("conductor.rt_row_place", place=place))
    return rows


def _mean_rate(size: Any, start: datetime, end: datetime) -> float | None:
    """Bytes per second over a task's whole run; None where nothing was moved or it took no time."""
    seconds = (end - start).total_seconds()
    if not size or int(size) <= 0 or seconds < 1:
        return None
    return int(size) / seconds


def backup_live_line(progress: Mapping[str, Any] | None) -> str:
    """A running backup's rates as its vzdump log says them right now: "Durchsatz: ↓ 120 MiB/s · ↑ 80 MiB/s"
    (read from the disk, written to the PBS; one figure where both are the same). "" when the log tells none."""
    from app.services.vzdump_log import parse_size

    read = parse_size((progress or {}).get("read_label"))
    write = parse_size((progress or {}).get("write_label"))
    if read is None or write is None:
        return ""
    if format_rate(read) == format_rate(write):
        rates = t("cluster.running_rw", rate=format_rate(read))
    else:
        rates = f"{t('cluster.running_read', rate=format_rate(read))} · {t('cluster.running_write', rate=format_rate(write))}"
    return t("conductor.rt_rate_now", rates=rates)


def _with_live_backups(real: Iterable[Mapping[str, Any]], cluster: Mapping[str, Any]) -> list[Any]:
    """The real bars, a running backup of this cluster with its rates as last read for the cluster page (the
    cache only: nothing is waited for here; a stale one is refreshed in the background as on that page)."""
    real = list(real)
    if not any(b["kind"] == "backup" and b["end"] is None for b in real):
        return real
    try:
        from app.services.proxmox_progress import running_backup_progress_peek

        nodes = [node["name"] for node in db.list_nodes(cluster["id"])]
        progress, _complete = running_backup_progress_peek(dict(cluster), nodes)
    except Exception:
        return real
    out = []
    for bar in real:
        vmid = str(bar.get("group") or "").rpartition("/")[2]
        if bar["kind"] == "backup" and bar["end"] is None and vmid.isdigit() and not bar.get("guest_cluster"):
            if line := backup_live_line((progress or {}).get(int(vmid))):
                bar = {**bar, "live": line}
        out.append(bar)
    return out


def _ends(src: Mapping[str, Any]) -> datetime | None:
    """Where a virtual task stops: an aborted one at its abort."""
    end = src["end"]
    stopped = src.get("aborted_at") if src.get("aborted") else None
    return min(end, stopped) if end is not None and stopped is not None else end


def _decision(d: Mapping[str, Any], tz: tzinfo, words: _Names) -> dict[str, Any]:
    """One row of the decisions table, and the texts of its bars."""
    kind = d["kind"]
    aborted = d["aborted"]
    d = {**d, "end": _ends(d)}
    reason = reason_text(kind, d["reason"])
    what = t(f"conductor.rt_kind_{kind}")
    guest = _guest(d["group"], d["guest"])
    where = _where(d, words)
    end_text = _clock(d["end"], tz, d["end"].astimezone(tz).date() != d["start"].astimezone(tz).date())
    if kind in INSTANT:
        times = _clock(d["start"], tz, True)
    elif aborted:
        times = t("conductor.rt_range_aborted", start=_clock(d["start"], tz, True), end=end_text)
    else:
        times = t(
            "conductor.rt_range_estimated",
            start=_clock(d["start"], tz, True),
            end=end_text,
            duration=_duration(d["start"], d["end"]),
        )
    note = ""
    if aborted:
        stopped = _clock(d["aborted_at"] or d["end"], tz)
        note = (
            t("conductor.rt_aborted_why", time=stopped, reason=reason_text("", d["abort_reason"]))
            if d["abort_reason"]
            else t("conductor.rt_aborted", time=stopped)
        )
    # The headline: what and whom, and at the right how long it is estimated to take; when and where below.
    head = (
        f"{what} · {guest}" if guest else what,
        "",
        "" if kind in INSTANT else "≈ " + _duration(d["start"], d["end"]),
    )
    lines = [" ‖ ".join(head), *tip_rows(times, " → ".join(where))]
    if d.get("snapshot_time") is not None and not note:  # protect / unprotect: which snapshot (under the reason)
        note = t("conductor.rt_snapshot", time=_clock(d["snapshot_time"], tz, True))
    lines.append(t("conductor.rt_tip_virtual", reason=reason))
    if note:
        lines.append(note)
    return {
        "id": d["id"],
        "kind": kind,
        "when": _clock(d["decided_at"], tz, True),
        "what": what,
        "guest": d["guest"] or d["group"],
        "group": d["group"] if d["guest"] else "",
        "where": where,
        "reason": _table_reason(d["reason"], reason),
        "note": note,
        "aborted": aborted,
        "tip": "\n".join(lines),
        "decided_at": d["decided_at"],
        "mode": "virtual",
        "state": t("conductor.rt_state_virtual"),
    }


def _outcome(task: Mapping[str, Any] | None) -> str:
    """running | ok | failed | aborted | unknown of an own task's row (None: no task is recorded)."""
    if task is None:
        return "none"
    if task["end"] is None:
        return "running"
    if task["ok"] is True:
        return "ok"
    if task["ok"] is False:
        return "failed"
    detail = str(task.get("detail") or "")
    # Backup Sentinel's abort ("aborted: <reason>", "aborted on stop"), or PBS's own word for one ("abort requested -
    # aborting task"; seen live v3.43.8: an own verify Backup Sentinel aborted was listed as "outcome unknown").
    return "aborted" if detail.startswith(executor.ABORT_PREFIX) or "abort" in detail.lower() else "unknown"


def lost(task: Mapping[str, Any] | None) -> bool:
    """An own task that was aborted, but not by Backup Sentinel: PBS's own shutdown ("Server shutdown requested -
    aborting task"), or somebody's abort in PBS. Its work is lost and nobody here decided that - it is shown as
    what went wrong (red), not as one of Backup Sentinel's own orderly aborts (pale, with their reason)."""
    if task is None or task.get("end") is None or task.get("ok") is not None:
        return False
    detail = str(task.get("detail") or "")
    return "abort" in detail.lower() and not detail.startswith(executor.ABORT_PREFIX)


def retry_text(hold: tuple | None, tz: tzinfo) -> str:
    """When and why the next verify of a group comes (`planner.verify_holds`), as one line; "" where nothing
    is owed or it runs already."""
    if not hold or hold[0] == "running":
        return ""
    code, moment, before = hold[0], hold[1], hold[2] if len(hold) > 2 else 0
    when = _clock(moment, tz, True) if moment is not None else ""
    if code in ("backoff", "turn", "fit") and not when:
        code = "busy" if code == "fit" else "next"
    return t(f"conductor.rt_retry_{code}", when=when, count=before)


def _verify_key(src: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(src.get("host") or ""),
        str(src.get("store") or ""),
        str(src.get("ns") or ""),
        str(src.get("group") or ""),
    )


def _abort_reason(detail: str) -> str:
    """Why Backup Sentinel aborted an own task, as text ("" when it was not Backup Sentinel or the reason has no text)."""
    if detail.startswith(executor.STOP_DETAIL):
        return t("conductor.reason.global_stop")
    if not detail.startswith(f"{executor.ABORT_PREFIX}: "):
        return ""
    code = detail.removeprefix(f"{executor.ABORT_PREFIX}: ").partition(":")[0].strip()
    text = reason_text("abort", code, active=True) if code else ""
    return "" if text.startswith(("conductor.", "conductor_backup.")) else text


def _outcome_text(outcome: str, detail: str, why: bool = False) -> str:
    """An own task's outcome; `why`: an abort by Backup Sentinel with its reason (the task list and the bar; the
    decisions table has the abort's own row with it)."""
    if outcome == "failed" and detail:
        return t("conductor.rt_exec_failed_detail", detail=detail)
    if why and outcome == "aborted" and (reason := _abort_reason(detail)):
        return t("conductor.rt_exec_aborted_why", reason=reason)
    return t(f"conductor.rt_exec_{outcome}")


def gc_freed(src: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What an ended own GC freed, as PBS counted it: {"short": for the table ("12,5 GiB · 3,1 GiB nach 24 h"; the
    pending part only when something is pending), "lines": for a hover}. None when it was not read."""
    removed = (src or {}).get("gc_removed")
    if removed is None:
        return None
    pending = int((src or {}).get("gc_pending") or 0)
    lines = [t("conductor.rt_gc_freed", size=format_size(removed))]
    if pending > 0:
        lines.append(t("conductor.rt_gc_pending", size=format_size(pending)))
        short = t("conductor.rt_gc_short_pending", removed=format_size(removed), pending=format_size(pending))
    else:
        short = format_size(removed)
    return {"short": short, "lines": lines}


def pull_copied(src: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What an ended own pull fetched over the line, as its log counts it volume by volume: {"short", "lines"}
    like `gc_freed`. 0 B: PBS found nothing new to pull. None when the log was not read."""
    size = (src or {}).get("pull_bytes")
    if size is None:
        return None
    return {"short": format_size(int(size)), "lines": [t("conductor.rt_pull_copied", size=format_size(int(size)))]}


def task_yield(kind: str, src: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What an ended task brought, for the table's brackets and the bar's hover: a GC's freed space, a pull's
    copied size."""
    return gc_freed(src) if kind == "gc" else pull_copied(src) if kind == "sync" else None


def log_block(task_id: int | None, excerpt: str | None) -> dict[str, Any] | None:
    """The stored log excerpt of an own task for the table: its lines (a left-out stretch as one translated marker
    line, `skip`) and the first line that says why (`reason`, "" when none does). None without an excerpt. The
    texts are the log's own (untrusted): the template escapes them."""
    if not excerpt or task_id is None:
        return None
    lines = []
    for line in str(excerpt).splitlines():
        count = task_log_excerpt.skipped(line)
        if count is None:
            lines.append({"text": line, "skip": False})
        else:
            lines.append({"text": t("conductor.rt_log_skipped", count=count), "skip": True})
    return {"task": int(task_id), "lines": lines, "reason": task_log_excerpt.first_reason(excerpt)}


def _pve_refusal(detail: str) -> str:
    """PVE's refusal of a backup start as backup_exec stored it in the own task ("not_started: refused by PVE,
    HTTP 400: ..."), without the prefixes; "" when the task holds none."""
    text = str(detail or "")
    prefix = f"{backup_exec.NOT_STARTED}: refused by PVE, "
    return text.removeprefix(prefix).strip() if text.startswith(prefix) else ""


def maintenance_text(span: Any, now: datetime, tz: tzinfo) -> str:
    """ "Wartung bis {until}: {reason}" while it holds; "Wartung {from}–{until}: {reason}" once it is over."""
    if span.start <= now < span.end:
        return t("conductor_backup.maint_until", until=_clock(span.end, tz, span.end.astimezone(tz).date()
                                                               != now.astimezone(tz).date()), reason=span.reason)  # fmt: skip
    same_day = span.start.astimezone(tz).date() == span.end.astimezone(tz).date()
    return t("conductor_backup.maint_was", start=_clock(span.start, tz, True), end=_clock(span.end, tz, not same_day),
             reason=span.reason)  # fmt: skip


def _maintenance_at(spans: Iterable[Any], moment: datetime) -> Any | None:
    """The span that held at `moment` (a held decision's time), else None."""
    return next((s for s in spans if s.start <= moment < s.end), None)


def _active_decision(
    d: Mapping[str, Any], tz: tzinfo, words: _Names, spans: Iterable[Any] = (), now: datetime | None = None
) -> dict[str, Any]:
    """One row of the executor's (mode 'active'): what it did and how it ended, or why it did not start."""
    kind = d["kind"]
    reason = d["reason"]
    held = reason in HELD_REASONS
    task = d.get("task")
    what = t(f"conductor.rt_kind_{kind}")
    guest = _guest(d["group"], d["guest"])
    where = _where(d, words) if kind != "abort" else [PATH.join(words.store(d["host"], d["store"], d["ns"]))]
    reason_line = reason_text(kind, reason, active=True)
    if reason == backup_exec.CLUSTER_MAINTENANCE and (span := _maintenance_at(spans, d["decided_at"])) is not None:
        reason_line = maintenance_text(span, now or d["decided_at"], tz)
    outcome = "held" if held else _outcome(task)
    detail = (task or {}).get("detail") or ""
    log = None if held or kind == "abort" else log_block((task or {}).get("id"), (task or {}).get("excerpt"))
    if held and kind == "backup" and reason in _REFUSAL_REASONS and (refusal := _pve_refusal(detail)):
        reason_line = t(f"conductor_backup.reason.{reason}_detail", detail=refusal)
    if held:
        state = t("conductor.rt_state_held" if kind in STARTS else "conductor.rt_state_held_other")
    elif kind == "abort":
        state = t("conductor.rt_state_abort_sent")
    elif outcome == "none":
        state = t("conductor.rt_state_done_plain")  # the row has no task (recording failed, or older than the window)
    elif outcome == "failed":
        # the line of the task's log that says why, else PBS's (or PVE's) summary
        state = _outcome_text(outcome, (log or {}).get("reason") or detail)
    else:
        state = t("conductor.rt_state_done", result=_outcome_text(outcome, detail))
    took = ""
    if task is not None and not held and kind not in INSTANT:
        end = task["end"]
        if end is None:
            times = t("conductor.rt_range_running", start=_clock(d["start"], tz, True))
        else:
            other_day = end.astimezone(tz).date() != d["start"].astimezone(tz).date()
            times = f"{_clock(d['start'], tz, True)} – {_clock(end, tz, other_day)}"
            took = _duration(d["start"], end)
    else:
        times = _clock(d["decided_at"], tz, True)
    lines = [" ‖ ".join((f"{what} · {guest}" if guest else what, "", took)), *tip_rows(times, " → ".join(where))]
    freed = task_yield(kind, task) if not held and (kind == "gc" or (task or {}).get("end") is not None) else None
    if freed:
        lines += freed["lines"]
    lines.append(f"{state}: {reason_line}" if held and reason_line else state)
    note = ""
    if d.get("snapshot_time") is not None:
        note = t("conductor.rt_snapshot", time=_clock(d["snapshot_time"], tz, True))
    return {
        "id": d["id"],
        "kind": kind,
        "when": _span(d["start"], task["end"], tz)
        if task is not None and not held and kind not in INSTANT
        else _clock(d["decided_at"], tz, True),
        "what": what,
        "guest": d["guest"] or d["group"],
        "group": d["group"] if d["guest"] else "",
        "where": where,
        "reason": _table_reason(reason, reason_line),
        "note": note,
        "aborted": False,
        "tip": "\n".join(lines),
        "decided_at": d["decided_at"],
        "mode": "active",
        "state": state,
        "outcome": outcome,
        "host": d["host"],
        "store": d["store"],
        "log": log,
        "freed": freed,
        "task_id": (task or {}).get("id"),
        "detail": str(detail),
        "lost": lost(task),
        "key4": _verify_key(d),
        "start": d["start"],
    }


def _real_tip(
    bar: Mapping[str, Any],
    tz: tzinfo,
    foreign: bool = False,
    own_note: bool = False,
    place: str = "",
    now: datetime | None = None,
) -> str:
    """A real bar's text. Backup Sentinel is the norm: `foreign` (not Backup Sentinel's, where Backup Sentinel conducts the kind)
    opens it with "Not started by Backup Sentinel"; `own_note` (Backup Sentinel's own on a lane where it does not conduct
    the kind, e.g. after a switch back) says "Started by Backup Sentinel". `place`: where it ran with its namespace
    (`_real_place`), under the times as in a planned bar's text."""
    kind = _kind(bar["kind"])
    what = t(f"conductor.rt_kind_{kind}")
    guest = _guest(bar["group"], bar["guest"])
    if guest and bar.get("guest_cluster"):  # another cluster's guest on a shared datastore: say whose
        guest = f"{guest} · {bar['guest_cluster']}"
    start, end = bar["start"], bar["end"]
    # The headline (static/js/common.js): what and whom, and at the right how long it took. When, where and
    # what it moved stand below as rows (`tip_rows`), the same for every kind.
    figures = []
    timed = (
        end is not None
        and not bar.get("end_unknown")
        and not (kind in INSTANT and (end - start) < timedelta(minutes=2))
    )
    if timed:
        figures.append(_duration(start, end))
    if end is None:
        times = t("conductor.rt_range_running", start=_clock(start, tz, True))
    elif bar.get("end_unknown"):  # over, its duration not read yet (the log of the whole PVE task)
        times = t("conductor.rt_range_over", start=_clock(start, tz, True))
    elif kind in INSTANT and (end - start) < timedelta(minutes=2):
        times = _clock(start, tz, True)
    else:
        same_day = end.astimezone(tz).date() == start.astimezone(tz).date()
        times = f"{_clock(start, tz, True)} – {_clock(end, tz, not same_day)}"
    lines = [" ‖ ".join((f"{what} · {guest}" if guest else what, "", " · ".join(figures))), *tip_rows(times, place)]
    if kind == "backup" and bar.get("node"):  # a datastore's lane has a line per node: say which
        lines.append(t("conductor.rt_node", node=bar["node"]))
    if kind == "backup" and end is not None and bar.get("written") is not None:  # as its vzdump log counted it
        wrote = format_size(int(bar["written"]))
        if rate := _mean_rate(bar["written"], start, end):  # over the whole run, reading included
            wrote += f" · {t('conductor.rt_mean', rate=format_rate(rate))}"
        lines.append(t("conductor.rt_row_written", size=wrote))
    if end is None:
        if bar.get("live"):
            lines.append(bar["live"])
        lines += bar.get("live_lines") or []
        guess = bar.get("expected_end")  # an estimate, drawn dotted after the bar
        late = guess is not None and now is not None and guess <= now
        basis = bar.get("guess_basis") if kind == "sync" else None
        if basis:  # a pull: its rows carry the end and what it is counted from
            lines += pull_basis_lines(basis, _clock(guess, tz, True) if guess is not None else "", late)
        elif guess is None or bar.get("live_lines"):
            pass  # nothing told, or the volumes' lines carry their own end
        elif bar.get("by_log"):  # the pace of the task's own log, not earlier runs
            lines.append(t("activity.eta", when=_clock(guess, tz, True)))
        else:
            lines.append(t("conductor.rt_guess_late" if late else "conductor.rt_guess", end=_clock(guess, tz, True)))  # fmt: skip
        if kind == "sync":  # the volumes last, as a section of rows
            state = pbs_activity.pull(bar["upid"]) if bar.get("upid") else None
            lines += pull_live_lines(state, tz, now, basis)
    if foreign:
        lines.append(t("conductor.rt_foreign_tip"))
    if end is not None and (freed := task_yield(kind, bar)):
        rate = _mean_rate(bar.get("pull_bytes"), start, end) if kind == "sync" else None
        if rate and rate * 8 >= 1_000_000:  # what it fetched over the line, over the whole run (from 1 Mb/s)
            lines.append(f"{freed['lines'][0]} · {t('conductor.rt_mean', rate=format_bitrate(rate))}")
            lines += freed["lines"][1:]
        else:
            lines += freed["lines"]
    if kind == "verify" and end is not None and (bar.get("verify_result") or bar.get("verify_data")):
        from app.web.activity import verify_done_lines  # what it read, as its tooltip said while it ran

        lines += verify_done_lines(bar.get("verify_result"), bar.get("verify_data"))
    if bar.get("ours"):
        if own_note:
            lines.append(t("conductor.rt_own_tip"))
        outcome = _outcome(bar)
        detail = str(bar.get("detail") or "")
        if outcome in ("failed", "aborted", "unknown"):
            lines.append(_outcome_text(outcome, detail, why=True))
            if detail and outcome != "failed" and not (outcome == "aborted" and _abort_reason(detail)):
                lines.append(detail)  # the raw text only where there is no sentence for it
    elif bar["ok"] is False:
        lines.append(t("conductor.rt_failed"))
    return "\n".join(lines)


def gc_live_line(progress: Mapping[str, Any]) -> str:
    """A running garbage collection's phase and share, as PBS logs them: "Phase 1 (…) · 43 % · 479 of 1,112
    index files", while sweeping the share alone. "" before PBS has logged anything."""
    phase, percent = progress.get("phase"), progress.get("percent")
    parts = [t(f"activity.gc_phase_{phase}")] if phase in (1, 2, 3) else []
    if percent is not None and "total" in progress:
        parts.append(
            t(
                "activity.gc_marked",
                pct=int(percent),
                done=format_count(progress["done"]),
                total=format_count(progress["total"]),
            )
        )
    elif percent is not None:
        parts.append(t("activity.gc_processed", pct=int(percent)))
    return " · ".join(parts)


# A finished archive smaller than this says nothing of the pull (the config, a TPM state, an EFI disk).
_PULL_SMALL = 1024**2


def _disk(archive: str) -> str:
    """ "drive-scsi0.img.fidx" as "scsi0"; any other archive under its own name without the index suffix."""
    name = archive.removesuffix(".fidx").removesuffix(".didx").removesuffix(".blob")
    return name.removeprefix("drive-").removesuffix(".img") if name.startswith("drive-") else name


HEALTH_LIST_MAX = 8  # groups named in the verify chip's text; the rest as a count


def _health_chips(
    health: Mapping[str, Any] | None, data: Mapping[str, Any], key: Any, mode: str, tz: tzinfo, now: datetime
) -> list[dict[str, str]]:
    """The chips behind a datastore's name (`ds_health`): its verify coverage in whole percent (plain; yellow
    with a late group, red with a failed one) and, only when overdue, its garbage collection. Each explains
    itself in its text: which groups are open and since when, when the last GC ended."""
    if not health:
        return []
    chips = []
    named = data.get("guest_name")
    if (cover := health.get("verify")) is not None:
        # the headline in parts: what, and at the right how many of the groups are current
        lines = [
            f"{t('conductor.rt_kind_verify')} ‖  ‖ {t('conductor.rt_verify_cover_fig', ok=cover['ok'], all=cover['all'])}"
        ]
        for row in cover["open"][:HEALTH_LIST_MAX]:
            name = named((key[0], key[1], row["ns"]), row["group"]) if named else None
            lines.append(
                t(
                    f"conductor.rt_verify_{row['status']}",
                    guest=_guest(row["group"], name),
                    since=_clock(row["since"], tz, True),
                )
            )
        if (more := len(cover["open"]) - HEALTH_LIST_MAX) > 0:
            lines.append(t("conductor.rt_verify_more", count=more))
        chips.append(
            {
                "text": t("conductor.rt_verify_cover", pct=cover["pct"]),
                "cls": {"critical": "is-critical", "warn": ""}.get(cover["level"], "is-muted"),
                "tip": "\n".join(lines),
            }
        )
    if (gc := health.get("gc")) is not None:
        days = max(0, (now - gc["last"]).days)
        lines = [
            f"{t('conductor.rt_kind_gc')} ‖  ‖ ",
            t("conductor.rt_gc_overdue_tip", last=_clock(gc["last"], tz, True), days=days, every=gc["interval_days"]),
        ]
        if gc["retry"] is not None:
            lines.append(t("conductor.rt_gc_retry", when=_clock(gc["retry"], tz, True)))
        lines.append(t("conductor.rt_gc_planned" if mode == "active" else "conductor.rt_gc_not_ours"))
        chips.append(
            {
                "text": t("conductor.rt_gc_overdue"),
                "cls": "is-critical" if gc["level"] == "critical" else "",
                "tip": "\n".join(lines),
            }
        )
    return chips


def pull_basis_lines(basis: Mapping[str, Any], end: str = "", late: bool = False) -> list[str]:
    """A running pull as rows "name: value", like a running verify: how long it has run, when it would be done
    (`end`, with what that is counted from; `late`: the estimate is already over), the whole it is counted as,
    and what is left by time and by the volumes still open. An end that moves between two looks shows here
    which figure moved."""

    def dur(seconds: float) -> str:
        return format_duration(max(0, int(seconds)))

    source = basis.get("source")
    if source == "size":
        factor = basis.get("factor")
        how = t(
            "conductor.rt_basis_size",
            size=format_size(basis["size"]),
            rate=format_bitrate(basis["bps"] / 8),
            factor=f"{factor:.2f}" if factor is not None else "1",
        )
    else:
        how = t("conductor.rt_basis_stored" if source == "stored" else "conductor.rt_basis_last")
    ran = t("conductor.rt_basis_ran", elapsed=dur(basis["elapsed"]))
    if basis.get("before"):
        ran += t("conductor.rt_basis_before", before=dur(basis["before"]))
    lines = [ran]
    if end:
        lines.append(t("activity.eta_guess_late", when=end) if late else t("conductor.rt_basis_end", end=end))
    lines.append(t("conductor.rt_basis_total", total=dur(basis["seconds"]), how=how))
    if "left_disks" in basis:
        # the volume being pulled took longer than counted: the volumes' figure is their upper bound
        key = "conductor.rt_basis_left_bound" if basis.get("overrun") else "conductor.rt_basis_left_both"
        lines.append(t(key, by_time=dur(basis["left_time"]), by_disks=dur(basis["left_disks"])))
    else:
        lines.append(t("conductor.rt_basis_left_time", by_time=dur(basis["left_time"])))
    if basis.get("beside"):
        lines.append(t("conductor.rt_basis_shared", n=basis["beside"], more=dur(basis["shared"])))
    if basis.get("left", 0) > 0 and basis.get("fits") is False:
        lines.append(t("conductor.rt_basis_no_room"))
    return lines


def pull_live_lines(
    state: Mapping[str, Any] | None,
    tz: tzinfo,
    now: datetime | None = None,
    basis: Mapping[str, Any] | None = None,
) -> list[str]:
    """A running pull's volumes as a section of rows: its head says how many are still open, their size and
    whether the pace is measured (`basis`, the estimate's figures); below it each volume that is through
    with its size and rate, then the one being pulled and since when (PBS logs nothing while it pulls one)."""
    rows = []
    for done in (state or {}).get("done") or ():
        if done["bytes"] >= _PULL_SMALL:
            rows.append(
                t(
                    "activity.pull_done",
                    disk=_disk(done["archive"]),
                    size=format_size(done["bytes"]),
                    rate=format_bitrate(done["rate"]),
                )
            )
    if (state or {}).get("archive") and not str(state["archive"]).endswith(".blob"):
        since = state.get("since")
        # the time alone only where it is today's
        dated = since is not None and (now is None or since.astimezone(tz).date() != now.astimezone(tz).date())
        rows.append(
            t("activity.pull_archive", disk=_disk(state["archive"]), when=_clock(since, tz, dated))
            if since is not None
            else t("activity.pull_archive_plain", disk=_disk(state["archive"]))
        )
    note = ""
    if basis and "left_disks" in basis:
        parts = [
            t("conductor.rt_basis_open", open=basis["disks_open"], all=basis["disks"]),
            format_size(basis["bytes_open"]),
        ]
        if basis.get("disks_there"):
            parts.append(t("conductor.rt_basis_there", there=basis["disks_there"]))
        parts.append(t("conductor.rt_basis_measured" if basis.get("measured") else "conductor.rt_basis_guessed"))
        note = " · " + " · ".join(parts)
    if not rows and not note:
        return []
    return [f"§ {t('conductor.rt_basis_volumes')}{note}", *rows]


def _with_live_gc(real: Iterable[Mapping[str, Any]], lane_by_id: Mapping[str, Mapping[str, Any]]) -> list[Any]:
    """The real bars, a running garbage collection or verify with what its log says right now (the last look of
    an open page, `pbs_activity`): a GC's phase and share as `live`, and for both the end by the log's pace in
    place of any estimate made earlier - what is measured now always wins. Nothing is asked of a PBS here."""
    out, ids = [], None
    for bar in real:
        lane = lane_by_id.get(bar["lane"])
        if bar["kind"] in ("gc", "verify") and bar["end"] is None and lane is not None and lane["kind"] == "datastore":
            try:
                if ids is None:  # one PBS is registered once per cluster: every registration is asked
                    ids = {}
                    for pbs_id, host in proposal_store.pbs_hosts().items():
                        ids.setdefault(host, []).append(pbs_id)
                tasks = pbs_activity.running_on(ids.get(lane["host"], []), lane["store"], bar["kind"])
            except Exception:
                tasks = []
            if bar["kind"] == "gc" and tasks:
                task = tasks[0]
                bar = {**bar, "live": gc_live_line(task.get("progress") or {})}
                if (eta := pbs_activity.gc_eta(task)) is not None:
                    bar |= {"expected_end": eta, "by_log": True}
            elif bar["kind"] == "verify":
                if lines := _verify_live_lines(bar, tasks):
                    bar = {**bar, "live_lines": lines}
                if (eta := _verify_log_eta(bar, tasks)) is not None:
                    bar = {**bar, "expected_end": eta, "by_log": True}
        out.append(bar)
    return out


def _verify_log_eta(bar: Mapping[str, Any], tasks: list[dict[str, Any]]) -> datetime | None:
    """A running verify's end by the share its log reports (PBS logs one only for a verify of several groups
    or snapshots): the task of this bar by its UPID, else by its group in the task's target."""
    from app.web.activity import group_eta, settle_group, verify_eta, verify_volumes

    task = _verify_task(bar, tasks)
    if task is None:
        return None
    progress, now = task.get("progress") or {}, datetime.now(UTC)
    settle_group(task, bar.get("host"))
    if progress.get("checked"):  # a group: by the snapshots it really checks, not by all PBS counts
        return group_eta(progress, now)
    if (eta := verify_eta(task.get("started"), progress.get("percent"), now)) is not None:
        return eta
    view = verify_volumes(progress, now)  # one snapshot: by the pace of the volumes already through
    return view["eta"] if view and not view["guessed"] else None


def _verify_task(bar: Mapping[str, Any], tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The running task of this bar: by its UPID, else by its group in the task's target."""
    for task in tasks:
        mine = bar.get("upid") and task.get("upid") == bar["upid"]
        if not mine and bar.get("group"):
            mine = f"/{bar['group']}" in f"/{task.get('target') or ''}"
        if mine:
            return task
    return None


def _verify_live_lines(bar: Mapping[str, Any], tasks: list[dict[str, Any]]) -> list[str]:
    """What a running verify's log says about its volumes right now (`activity.verify_volume_lines`)."""
    from app.web.activity import settle_group, verify_volume_lines

    task = _verify_task(bar, tasks)
    if task is None:
        return []
    settle_group(task, bar.get("host"))
    # The estimate made at the start stands in for a pace while no volume is through.
    return verify_volume_lines(
        task.get("progress") or {}, datetime.now(UTC), bar.get("start"), bar.get("expected_end"), snapshot_line=True
    )


def _real_place(bar: Mapping[str, Any], words: _Names) -> str:
    """A real task's datastore (with its namespace, if any), as a planned bar names it; "" where the task
    names none (a backup on its node's lane)."""
    if not bar.get("host") or not bar.get("store"):
        return ""
    return PATH.join(words.store(bar["host"], bar["store"], bar.get("ns") or ""))


def _place(items: list[dict[str, Any]]) -> int:
    """Stack bars that overlap in time on levels (a level is one line of
    bars); returns the number of levels used."""
    ends: list[float] = []
    for item in sorted(items, key=lambda i: (float(i["x"]), i["order"])):
        left = float(item["x"])
        level = next((n for n, end in enumerate(ends) if end <= left), None)
        if level is None:
            level = min(len(ends), MAX_LEVELS - 1)
            if level == len(ends):
                ends.append(0.0)
        ends[level] = max(ends[level], left + float(item["w"]) + GAP_PCT + float(item.get("pad", 0)))
        item["y"] = PAD + level * PITCH
    return max(1, len(ends))


def _place_by_node(items: list[dict[str, Any]]) -> int:
    """A datastore's lane: the backups of each PVE node on lines of their own, node after node by name, under
    everything else (which is stacked as `_place` does). Three nodes backing up at once are three lines, not
    bars pushed into each other wherever there was room. A backup whose node is not known stays with the rest."""
    by_node: dict[str, list[dict[str, Any]]] = {}
    rest = []
    for item in items:
        if item["kind"] == "backup" and item.get("node"):
            by_node.setdefault(item["node"], []).append(item)
        else:
            rest.append(item)
    if not by_node:
        return _place(items)
    levels = _place(rest) if rest else 0
    for node in sorted(by_node):
        group = by_node[node]
        used = _place(group)
        for item in group:
            item["y"] += levels * PITCH
        levels += used
    return levels


def _bar(
    src: Mapping[str, Any], virtual: bool, since: datetime, until: datetime, now: datetime, order: int
) -> dict[str, Any] | None:
    start = src["start"]
    end = _ends(src) if src["end"] is not None else now
    if end < since or start > until:
        return None
    kind = _kind(src["kind"])
    x = _pct(start, since, until)
    w = 0.0 if kind in INSTANT else max(MIN_PCT, _pct(end, since, until) - x)
    x = min(x, 100 - w)
    aborted = bool(src.get("aborted"))
    classes = ["rt-bar", f"is-{kind}", "is-virtual" if virtual else "is-real"]
    if kind in INSTANT:
        classes.append("is-tick")
    if aborted:
        classes.append("is-aborted")
    if not virtual and src.get("ok") is False:
        classes.append("is-failed")
    if not virtual and src["end"] is None:
        classes.append("is-running")
    own = not virtual and bool(src.get("ours"))
    outcome = _outcome(src) if own else ""
    cut = _num(min(100.0, x + w)) if aborted else None
    if own:
        classes.append("is-own")
        if lost(src):  # aborted, and not by Backup Sentinel: something went wrong
            classes.append("is-failed")
        elif outcome in ("aborted", "unknown"):
            classes.append("is-muted")
        if outcome == "aborted":
            cut = _num(min(100.0, x + w))
    # Backup Sentinel is the norm: its own bars carry no mark; a count marks an aggregate (whoever started it).
    count = int(src.get("agg") or 1)
    mark = f"×{count}" if count > 1 else ""
    # A task still running with an estimate of its end: the rest of it, dotted, from now to there (a guess).
    guess_w = 0.0
    guess = src.get("expected_end") if not virtual and src["end"] is None else None
    guess_parts: list[dict[str, Any]] = []
    if guess is not None and guess > now and kind not in INSTANT:
        guess_w = max(0.0, min(100.0, _pct(guess, since, until)) - (x + w))
        spans = src.get("open_spans")
        if guess_w and spans:
            # A pull stops at the end of its route's window and goes on in the next one: its rest is drawn in
            # the open stretches only, never across the closed hours between them.
            for a, b in spans:
                lo, hi = max(a, now), min(b, guess)
                if hi <= lo:
                    continue
                px = max(x + w, _pct(lo, since, until))
                pw = min(100.0, _pct(hi, since, until)) - px
                if pw > 0:
                    guess_parts.append({"x": _num(px), "w": _num(pw)})
        elif guess_w:
            guess_parts.append({"x": _num(x + w), "w": _num(guess_w)})
        if not guess_parts:
            guess_w = 0.0
    return {
        "guess_x": _num(x + w) if guess_w else None,
        "guess_w": _num(guess_w) if guess_w else None,
        "guess_parts": guess_parts,
        "x": _num(x),
        "w": _num(w),
        "h": BAR_H,
        "cut": cut,
        "cls": " ".join(classes),
        "own": own,
        "count": count,
        "mark": mark,
        "mark_x": _num(x + w) if x + w <= 94 else _num(x),
        "mark_end": x + w > 94,
        "pad": (1.6 if mark else 0) + guess_w,
        "order": order,
        "tick": kind in INSTANT,
        "kind": kind,
        "virtual": virtual,
        "node": str(src.get("node") or ""),
    }


def _lane_label(lane: Mapping[str, Any], words: _Names) -> tuple[str, list[str]]:
    if lane["kind"] == "node":
        return lane["label"], [lane["label"]]
    parts = [words.pbs(lane["host"]), lane["store"]]
    return PATH.join(parts), parts


def _ds_lane_ids(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [lane for lane in data["lanes"] if lane["kind"] == "datastore"]


def _guest_namer(data: Mapping[str, Any]) -> Any:
    """(host, store, ns, group) -> "NAME vm/102": a group never stands alone where its guest is known. The name
    comes from the place (`dryrun.timeline`'s "guest_name": whose namespace it is), else from a bar of the group
    in that very namespace. Never from another namespace or by the bare vmid: two clusters on one datastore have
    their own vm/113 each (seen live), so a group without that evidence stays bare."""
    lane_of = {lane["id"]: (lane["host"], lane["store"]) for lane in _ds_lane_ids(data)}
    seen: dict[tuple[str, str, str, str], str] = {}
    for item in (*data.get("real", ()), *data.get("virtual", ())):
        if item.get("guest") and item.get("group") and item.get("ns") is not None and item.get("lane") in lane_of:
            seen.setdefault((*lane_of[item["lane"]], item["ns"], item["group"]), item["guest"])
    lookup = data.get("guest_name")

    def named(host: str, store: str, ns: str, group: str) -> str:
        found = (lookup((host, store, ns), group) if lookup else None) or seen.get((host, store, ns, group))
        return f"{found} {group}" if found else group

    return named


def _notes(
    data: Mapping[str, Any], info: Info, words: _Names, node_lanes: bool, dry_ds: bool = True, active_ds: bool = False
) -> list[dict[str, str]]:
    notes: list[dict[str, str]] = []
    named = _guest_namer(data)
    hosts = {lane["host"] for lane in _ds_lane_ids(data)}
    nodes = {lane["label"] for lane in data["lanes"] if lane["kind"] == "node"}
    # Backup Sentinel conducting is the norm: a note names only what it does NOT conduct.
    if info.cluster_mode == "active":  # its backups are conducted (seen live: the note said "off")
        if dry_ds:
            notes.append({"cls": "info", "text": t("conductor.rt_note_ds_dry")})
    elif info.cluster_mode != "dry_run":
        if dry_ds:
            notes.append({"cls": "info", "text": t("conductor.rt_note_ds_only")})
        elif active_ds:
            notes.append({"cls": "info", "text": t("conductor.rt_note_ds_active")})
    for key, why in sorted(info.unreadable.items(), key=lambda kv: repr(kv[0])):
        if key[0] == "pbs" and key[1] in hosts:
            reason = "rights" if "Sys.Audit" in why else ("unregistered" if "no registration" in why else "unreachable")
            notes.append(
                {
                    "cls": "warn",
                    "text": t(
                        "conductor.rt_note_pbs_down", name=words.pbs(key[1]), why=t(f"conductor.rt_why_{reason}")
                    ),
                }
            )
        elif key[0] == "pve" and key[1] == info.cluster_id and node_lanes:
            notes.append({"cls": "warn", "text": t("conductor.rt_note_cluster_down")})
        elif key[0] == "node" and key[1] == info.cluster_id and key[2] in nodes and node_lanes:
            notes.append({"cls": "warn", "text": t("conductor.rt_note_node_down", name=key[2])})
    shown = {(lane["host"], lane["store"]) for lane in _ds_lane_ids(data)}
    for host, store in sorted(set(info.not_ready) & shown):
        notes.append(
            {"cls": "info", "text": t("conductor.rt_note_not_ready", name=PATH.join([words.pbs(host), store]))}
        )
    for host, store, ns, group in sorted(k for k in info.unchanged if (k[0], k[1]) in shown):
        notes.append(
            {
                "cls": "warn",
                "text": t(
                    "conductor.rt_note_verify_unchanged",
                    group=named(host, store, ns, group),
                    name=PATH.join(words.store(host, store, ns)),
                ),
            }
        )
    # One line per reason with the count: the groups stand in its tooltip.
    waiting: dict[str, dict[str, list[str]]] = {}
    for (host, store, ns, group), why in sorted(kv for kv in info.waits.items() if (kv[0][0], kv[0][1]) in shown):
        waiting.setdefault(why, {}).setdefault(PATH.join(words.store(host, store, ns)), []).append(
            named(host, store, ns, group)
        )
    for why in sorted(waiting):
        n = sum(len(groups) for groups in waiting[why].values())
        notes.append(
            {
                "cls": "info",
                "text": t(f"conductor.rt_note_verify_waits_{why}_{'one' if n == 1 else 'other'}", n=n),
                "tip": "\n".join(f"{name}: {', '.join(groups)}" for name, groups in waiting[why].items()),
            }
        )
    # This cluster's pulls first; another cluster's into a datastore both use (their source is not in this
    # diagram) after them, and marked: the offsite datastore carries them, they are not this cluster's data.
    for route in sorted(info.pulls, key=lambda r: r["src"][:2] not in shown):
        if route["src"][:2] not in shown and route["dst"][:2] not in shown:
            continue
        counts = route["counts"]
        # Short: "21 pulls pbs | a → pbs | b | ns: wait" (both ends whole, with their PBS); the reasons in words in
        # the hover. Reasons with the same short word count together.
        short: dict[str, int] = {}
        for why in PULL_HOLDS:
            if counts.get(why):
                many = why == "running" and counts[why] != 1  # "1 läuft", "2 laufen"
                word = t(f"conductor.rt_pull_short_{why}{'_other' if many else ''}")
                short[word] = short.get(word, 0) + counts[why]
        total = sum(counts.values())
        said = next(iter(short)) if len(short) == 1 else ", ".join(f"{n} {word}" for word, n in short.items())
        name = f"{PATH.join(words.store(*route['src']))} → {PATH.join(words.store(*route['dst']))}"
        notes.append(
            {
                "cls": "info",
                "elsewhere": route["src"][:2] not in shown,
                "text": t(
                    f"conductor.rt_note_pulls_{'one' if total == 1 else 'other'}", n=total, route=name, parts=said
                ),
                "tip": "\n".join(
                    t(
                        f"conductor.rt_pull_{why}{'_other' if why == 'running' and counts[why] != 1 else ''}",
                        n=counts[why],
                    )
                    for why in PULL_HOLDS
                    if counts.get(why)
                ),
            }
        )
    # --- interrupted pulls: a GC / verify held for one (planner.pull_waits) ---
    for hold in info.pull_waits:
        if tuple(hold["ds"]) not in shown:
            continue
        host, store, ns, group = hold["group"]
        when = _clock(hold["until"], ZoneInfo(DEFAULT_TIMEZONE), True)
        name = PATH.join(words.store(host, store, ns))
        text = t(f"conductor.reason.{hold['reason']}", group=named(host, store, ns, group), name=name, date=when)
        notes.append({"cls": "info", "text": text})
    # --- end interrupted pulls ---
    return notes


def _rank(item_cls: str, tick: bool) -> int:
    """What a cap keeps first: failed, running, aborted or of unknown outcome, other bars, ticks."""
    if "is-failed" in item_cls:
        return 0
    if "is-running" in item_cls:
        return 1
    if "is-muted" in item_cls or "is-aborted" in item_cls:
        return 2
    return 4 if tick else 3


def _fold_text(kind: str, count: int) -> str:
    return t(f"conductor.rt_fold_{kind}", count=count)


def _hour(moment: datetime, tz: tzinfo) -> datetime:
    return moment.astimezone(tz).replace(minute=0, second=0, microsecond=0)


def _aggregate_ticks(source: list[Mapping[str, Any]], tz: tzinfo) -> list[Mapping[str, Any]]:
    """Ticks of one kind and one origin (Backup Sentinel's or not) that ran fine within one local hour become ONE
    tick with a count. A failed, aborted or unknown one stays single (it must be seen)."""
    groups: dict[tuple, list[Mapping[str, Any]]] = {}
    rest: list[Mapping[str, Any]] = []
    for src in source:
        if src["kind"] in INSTANT and src.get("end") is not None and src.get("ok") is True:
            groups.setdefault((src["kind"], bool(src.get("ours")), _hour(src["start"], tz)), []).append(src)
        else:
            rest.append(src)
    for items in groups.values():
        if len(items) == 1:
            rest.extend(items)
            continue
        items.sort(key=lambda r: r["start"])
        first = items[0]
        rest.append(
            {
                **first,
                "group": "",
                "guest": None,
                "agg": len(items),
                "agg_end": items[-1]["start"],
                "agg_names": [_guest(r["group"], r["guest"]) or r["group"] for r in items],
            }
        )
    rest.sort(key=lambda r: r["start"])
    return rest


def _agg_tip(bar: Mapping[str, Any], tz: tzinfo, foreign: bool = False, own_note: bool = False) -> str:
    kind = _kind(bar["kind"])
    lines = [t("conductor.rt_foreign_tip")] if foreign else []
    lines.append(f"{_fold_text(kind, bar['agg'])} {_clock(bar['start'], tz)}–{_clock(bar['agg_end'], tz)}")
    if bar.get("ours") and own_note:
        lines.append(t("conductor.rt_own_tip"))
    names = [n for n in bar["agg_names"] if n]
    if names:
        lines.append(", ".join(names[:10]) + (" …" if len(names) > 10 else ""))
    return "\n".join(lines)


def _with_ns(parts: list[str], r: Mapping[str, Any]) -> list[str]:
    """A datastore lane's name with the task's namespace (as `_Names.store`), a node lane's as it is."""
    if not r.get("ns") or not r["lane"].startswith("ds:"):
        return parts
    return [*parts, r["ns"]]


def _real_jobs(
    real: list[Mapping[str, Any]],
    lane_names: Mapping[str, list[str]],
    tz: tzinfo,
    foreign: Callable[[Mapping[str, Any]], bool] = lambda _r: False,
    cap: int = MAX_JOBS,
) -> tuple[list[dict[str, Any]], int]:
    """The real tasks as text, newest first, at most `cap` (MAX_JOBS; and how many more
    there were). A backup seen on its node and on the datastore is listed once.
    `foreign` tells a task that is not Backup Sentinel's where Backup Sentinel conducts its kind (marked "foreign")."""
    on_datastore: dict[str, list[datetime]] = {}
    for r in real:
        if r["kind"] == "backup" and r["lane"].startswith("ds:"):
            on_datastore.setdefault(r["group"], []).append(r["start"])
    shown = [
        r
        for r in real
        if r["lane"] in lane_names
        and not r.get("anothers")  # another cluster's namespace on a shared datastore: not this cluster's row
        and not (
            r["kind"] == "backup"
            and r["lane"].startswith("node:")
            and any(abs((s - r["start"]).total_seconds()) < 600 for s in on_datastore.get(r["group"], ()))
        )
    ]

    def rank(r: Mapping[str, Any]) -> int:  # what the cap keeps first (see _rank): newest first inside a class
        if r["end"] is None:
            return 1
        if r["ok"] is False:
            return 0
        if r["ok"] is None and r.get("ours"):
            return 2
        return 4 if r["kind"] in INSTANT else 3

    kept = sorted(shown, key=lambda r: (rank(r), -r["start"].timestamp()))[:cap]
    kept.sort(key=lambda r: r["start"], reverse=True)
    rows = []
    for r in kept:
        kind = _kind(r["kind"])
        result = "running" if r["end"] is None else ("failed" if r["ok"] is False else "ok")
        if r.get("ours") and result == "ok" and r["ok"] is None:
            result = _outcome(r)  # aborted (by Backup Sentinel: with its reason) or unknown
        log = log_block(r.get("task_id"), r.get("excerpt")) if r.get("ours") and result != "running" else None
        why = (log or {}).get("reason") or ""
        rows.append(
            {
                "ours": bool(r.get("ours")),
                "foreign": foreign(r),
                "log": log,
                "when": _span(r["start"], None if r["kind"] in INSTANT else r["end"], tz),
                "kind": kind,
                "outcome": result,
                "what": t(f"conductor.rt_kind_{kind}"),
                "guest": r["guest"] or r["group"],
                "group": r["group"] if r["guest"] else "",
                "where": _with_ns(lane_names[r["lane"]], r),
                "result": t("conductor.rt_result_failed_why", reason=why)
                if result == "failed" and why
                else t(f"conductor.rt_result_{result}")
                if result in ("ok", "failed", "running")
                else _outcome_text(result, str(r.get("detail") or ""), why=True),
                "failed": result == "failed",
                "freed": task_yield(kind, r) if result == "ok" or (kind == "sync" and r.get("end")) else None,
                "at": r["start"],
                "task_id": r.get("task_id"),
                "detail": str(r.get("detail") or ""),
            }
        )
    return rows, max(0, len(shown) - cap)


def _own_counts(
    real: Iterable[Mapping[str, Any]],
    lanes: Collection[str],
    cluster_id: int | None = None,
    shown: Collection[str] | None = None,
) -> dict[str, int]:
    """Backup Sentinel's own open tasks on the given lanes, per kind that counts - and the cluster's own backups on any
    lane (an active cluster backing up to a datastore in dry run: they are real all the same). A pull counts
    only when its source is a datastore of this diagram too (`shown`: every lane): another cluster's pull into a
    shared offsite datastore is not this cluster's."""
    counts = dict.fromkeys(COUNTED, 0)
    for r in real:
        if not r.get("ours") or r["end"] is not None or r["kind"] not in counts:
            continue
        if r["kind"] == "backup" and r.get("cluster_id") is not None:
            mine = r["cluster_id"] == cluster_id
        else:
            mine = r["lane"] in lanes and not r.get("anothers")  # another cluster's namespace: its verify
            if mine and r["kind"] == "sync" and r.get("src_host") and shown is not None:
                mine = f"ds:{r['src_host']}/{r['src_store']}" in shown
        if mine:
            counts[r["kind"]] += 1
    return counts


def _table(rows: list[dict[str, Any]], tz: tzinfo) -> tuple[list[dict[str, Any]], int]:
    """The decision list: successful instantaneous rows of the executor (prune, protect, unprotect) fold into
    one line per hour, datastore and kind ("23 prunes carried out", the rows inside); at most
    LATEST_DECISIONS lines, newest first - except that held, failed, aborted and unknown rows are never cut (the
    ordinary lines give way to them). Returns the lines and how many were cut."""
    lines = list(rows)  # every row on its own: no folding (operator decision 2026-12-04)

    def important(r: Mapping[str, Any]) -> bool:  # held, failed, aborted, unknown: never cut
        return r["mode"] == "active" and r["outcome"] in ("held", "failed", "aborted", "unknown")

    # Every held, failed, aborted and unknown row stays; only the ordinary and folded lines are capped, filling
    # up to LATEST_DECISIONS lines in all (none when the important ones fill it already).
    newest = lambda r: (-r["decided_at"].timestamp(), -r["id"])  # noqa: E731
    first = sorted((r for r in lines if important(r)), key=newest)
    rest = sorted((r for r in lines if not important(r)), key=newest)
    kept = first + rest[: max(0, LATEST_DECISIONS - len(first))]
    kept.sort(key=lambda r: (r["decided_at"], r["id"]), reverse=True)
    return kept, len(lines) - len(kept)


LOUD = ("held", "failed", "aborted", "unknown")  # a row that needs a look: never cut, its log offered


def _abort_tip(detail: str) -> str:
    """The hover of an aborted row: Backup Sentinel's abort with its reason, else just the word (not Backup Sentinel's)."""
    reason = _abort_reason(detail)
    return (
        "\n".join([t("conductor.rt_state_abort_sent"), reason.rstrip(".")])
        if reason
        else t("conductor.rt_exec_aborted")
    )


def _row_filter(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """What the table can be narrowed to, from its own rows: each kind of action once (with its label, in the
    order of their first row) and every place a row names, sorted (both ends of a sync are places)."""
    kinds: dict[str, str] = {}
    places: set[str] = set()
    for row in rows:
        kinds.setdefault(row["kind"], row["what"])
        places.update(p for p in row["where"] if p)
    return {
        "kinds": [{"kind": kind, "label": label} for kind, label in kinds.items()],
        "places": sorted(places, key=str.casefold),
    }


def _rows(
    decisions: Iterable[Mapping[str, Any]], jobs: Iterable[Mapping[str, Any]], cut: int = 0, cap: int = MAX_ROWS
) -> tuple[list[dict[str, Any]], int]:
    """The one table of the box (operator decision 2026-12-04): what Backup Sentinel decided (would start, did, held
    back) and the real tasks no decision stands for, newest first, at most `cap` (MAX_ROWS; rows that need a look are
    never cut). An abort has no row of its own: the aborted task says it in its hover. A row's status is a symbol
    (`key`); `text` beside it only where it adds something (why not started, why failed), `tip` in its hover."""
    decisions = [d for d in decisions if d["kind"] != "abort"]
    decided = {d["task_id"] for d in decisions if d.get("task_id")}
    out: list[dict[str, Any]] = []
    for d in decisions:
        outcome = d.get("outcome") or ""
        extra = [x for x in (d.get("reason"), d.get("note")) if x]
        text, tip = "", ""
        if d["mode"] == "virtual":
            key, tip = "virtual", "\n".join([d["state"], *extra])
        elif outcome == "held":
            key, text = "held", d.get("reason") or d["state"]
            tip = "\n".join(dict.fromkeys([d["state"], text]))  # the whole sentence where the cell cuts it
        elif outcome == "ok":
            key, tip = "ok", "\n".join(extra)
        elif outcome == "running":
            key, tip = "running", "\n".join([d["state"], *extra])
        elif outcome == "aborted" and d.get("lost"):  # not Backup Sentinel's abort: what went wrong, in red
            key = "failed"
            text = tip = t("conductor.rt_exec_aborted_why", reason=d.get("detail") or "")
        elif outcome == "aborted":
            key, tip = "aborted", _abort_tip(d.get("detail") or "")
        elif outcome == "failed":
            key, text, tip = "failed", d["state"], d["state"]
        else:
            key, text, tip = "unknown", d["state"], "\n".join(extra)
        if retry := d.get("retry"):  # the group's latest verify did not end well: when the next try comes
            text = f"{text} · {retry}" if text else retry
            tip = f"{tip}\n{retry}" if tip else retry
        if tip:  # the headline in parts: what and whom, and where (the symbol's cell names neither)
            whom = _guest(d["group"], d["guest"]) if d.get("group") else ""
            head = (f"{d['what']} · {whom}" if whom else d["what"], "", "")
            place = " → ".join(d["where"] or ())
            tip = "\n".join([" ‖ ".join(head), *([t("conductor.rt_row_place", place=place)] if place else []), tip])
        out.append(
            {
                "uid": f"d{d['id']}", "id": d["id"], "mode": d["mode"], "at": d["decided_at"], "when": d["when"],
                "kind": d["kind"], "what": d["what"], "guest": d["guest"], "group": d["group"],
                "where": d["where"], "foreign": False, "key": key, "text": text, "tip": tip,
                "label": d["state"], "log": d.get("log") if key in LOUD else None, "freed": d.get("freed"),
            }
        )  # fmt: skip
    for n, j in enumerate(jobs):
        if j.get("task_id") and j["task_id"] in decided:
            continue
        key = j["outcome"] if j["outcome"] in ("ok", "running", "failed", "aborted") else "unknown"
        text = j["result"] if key in ("failed", "unknown") else ""
        tip = _abort_tip(j["detail"]) if key == "aborted" else (j["result"] if key != "ok" else "")
        if key == "aborted" and lost({"end": j["at"], "ok": None, "detail": j["detail"]}):
            key = "failed"  # as a decision's row: not Backup Sentinel's abort
            text = tip = t("conductor.rt_exec_aborted_why", reason=j["detail"])
        out.append(
            {
                "uid": f"j{n}", "id": "", "mode": "real", "at": j["at"], "when": j["when"],
                "kind": j["kind"], "what": j["what"], "guest": j["guest"], "group": j["group"],
                "where": [PATH.join(j["where"])], "foreign": j["foreign"], "key": key, "text": text, "tip": tip,
                "label": j["result"], "log": j["log"] if key in LOUD else None, "freed": j.get("freed"),
            }
        )  # fmt: skip
    newest = lambda r: (-r["at"].timestamp(), r["uid"])  # noqa: E731
    first = sorted((r for r in out if r["key"] in LOUD or r["key"] == "running"), key=newest)
    rest = sorted((r for r in out if not (r["key"] in LOUD or r["key"] == "running")), key=newest)
    kept = sorted(first + rest[: max(0, cap - len(first))], key=newest)
    return kept, cut + len(out) - len(kept)


NIGHT_KEYS = ("due", "done", "running", "open", "failed")


def night_states(due: Collection[int], rows: Iterable[Mapping[str, Any]]) -> dict[int, tuple[str, list]]:
    """vmid -> (state, its own backups since the night began, oldest first) of an active cluster's night: `due` the
    guests it backs up tonight, `rows` Backup Sentinel's own backups of the cluster since the night began. A guest is done
    (an own backup ended OK), running (one open), failed (its last one failed as an attempt, none OK) or open (none
    of these yet). A guest Backup Sentinel backed up although not counted as due (a weekly one carried over) counts as
    due."""
    by_guest: dict[int, list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: (r["started_at"], r["id"])):
        by_guest.setdefault(int(row["vmid"]), []).append(row)
    states: dict[int, tuple[str, list]] = {}
    for vmid in set(due) | set(by_guest):
        mine = by_guest.get(vmid, [])
        attempts = _attempts(mine)
        if any(r["ok"] is True for r in mine):
            state = "done"
        elif any(r["ended_at"] is None for r in mine):
            state = "running"
        elif attempts and attempts[-1]["ok"] is False:
            state = "failed"
        else:
            state = "open"
        states[vmid] = (state, mine)
    return states


def _attempts(mine: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    ended = [r for r in mine if r["ended_at"] is not None and r["ok"] is not None]
    return [r for r in ended if r["ok"] or observer.failed_attempt(r)]


def night_counts(due: Collection[int], rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """How many guests of the night are in each state (`night_states`), and how many are due."""
    counts = dict.fromkeys(NIGHT_KEYS, 0)
    for state, _mine in night_states(due, rows).values():
        counts["due"] += 1
        counts[state] += 1
    return counts


def night_text(
    counts: Mapping[str, int], span: tuple[datetime, datetime | None] | None = None, tz: tzinfo | None = None
) -> str:
    """The night in one line: when (`night_span`: from its start until the last backup ended, "since" while
    guests run or are open), how many of the due guests are backed up, and only the states that have a guest."""
    when = t("conductor.rt_night_when")
    if span and tz is not None:
        start, end = span
        if end is None:
            when = t("conductor.rt_night_when_since", start=_clock(start, tz, True))
        else:
            other_day = end.astimezone(tz).date() != start.astimezone(tz).date()
            when = t("conductor.rt_night_when_span", start=_clock(start, tz, True), end=_clock(end, tz, other_day))
    parts = [t("conductor.rt_night", when=when, done=counts.get("done", 0), due=counts.get("due", 0))]
    for key in ("running", "open", "failed"):
        if n := counts.get(key, 0):
            parts.append(t(f"conductor.rt_night_n_{key}{'_one' if key == 'running' and n == 1 else ''}", n=n))
    return ", ".join(parts) + "."


def night_span(
    start: datetime, night_end: datetime | None, counts: Mapping[str, int], rows: Iterable[Mapping[str, Any]],
    now: datetime,
) -> tuple[datetime, datetime | None]:  # fmt: skip
    """From when until when the night's backups ran: its start, and the end of the last own backup once no
    guest runs or is open; with guests still to come the night's end once it has passed, else no end yet."""
    ended = [r["ended_at"] for r in rows if r["ended_at"] is not None]
    if not counts.get("running") and not counts.get("open") and ended:
        return start, max(ended)
    return start, night_end if night_end is not None and now >= night_end else None


def _sentence(text: str) -> str:
    return str(text or "").strip().rstrip(".")


def _open_reason(
    vmid: int,
    vm: Mapping[str, Any],
    plan: Any,
    mine: list[Mapping[str, Any]],
    decision: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> str:
    """Why a due guest is still open tonight, from the database only: the executor's last hold of it (when it is
    newer than its last own backup), else how its last own backup ended without being an attempt, else its node
    (offline, maintenance), the switches, the night window, and otherwise: not reached yet (weekly ones say so).
    A maintenance window of the cluster that holds now comes first; one that overlapped the night is named
    instead of "the night window is over" (a planned pause: listed with its reason, never an alarm)."""
    now = ctx["now"]
    spans = ctx.get("maintenance", ())
    holding = _maintenance_at(spans, now)
    if holding is not None:  # a planned pause of the cluster holds now: that is why (not an alarm)
        return maintenance_text(holding, now, ctx["tz"])
    last = mine[-1] if mine else None
    last_at = (last["ended_at"] or last["started_at"]) if last else None
    if (
        decision is not None
        and decision["reason"] in HELD_REASONS
        and (last_at is None or decision["decided_at"] >= last_at)
    ):
        return _sentence(reason_text("backup", decision["reason"], active=True))
    if last is not None:
        detail = str(last["detail"] or "")
        if detail.startswith(backup_exec.LOCK_DETAIL):
            return _sentence(reason_text("backup", backup_exec.NODE_BUSY, active=True))
        if detail.startswith(backup_exec.NOT_STARTED):
            rest = detail.removeprefix(backup_exec.NOT_STARTED).lstrip(": ")
            return (
                t("conductor.rt_open_not_started", detail=rest)
                if rest
                else _sentence(reason_text("backup", backup_exec.NOT_STARTED_REASON, active=True))
            )
        return t("conductor.rt_open_no_result", detail=detail) if detail else t("conductor.rt_open_no_result_plain")
    node = str(vm.get("node_name") or "")
    status = ctx["nodes"].get(node)
    if status is not None and status != "online":
        return t("conductor.rt_open_node_offline", node=node)
    pause, stopped = ctx["cluster_switch"]
    node_until = ctx["node_switches"].get((ctx["cluster_id"], node))
    if (
        ctx["global_held"]
        or stopped
        or (pause is not None and pause > now)
        or (node_until is not None and node_until > now)
    ):
        return _sentence(reason_text("backup", backup_exec.HELD_BY_SWITCH, active=True))
    night_end = ctx["night_end"]
    if night_end is not None and now >= night_end:
        tonight = maintenance.during(spans, ctx["day_start"], night_end)
        if tonight:  # the night's maintenance kept it from running (a planned pause, not an alarm)
            return maintenance_text(tonight[-1], now, ctx["tz"])
        return t("conductor.rt_open_night_over")
    return t("conductor.rt_open_weekly" if plan.cadence == "weekly" else "conductor.rt_open_waiting")


def _failed_reason(mine: list[Mapping[str, Any]]) -> str:
    attempts = [r for r in _attempts(mine) if r["ok"] is False]
    detail = str(attempts[-1]["detail"] or "") if attempts else ""
    detail = detail.removeprefix("manual: ")
    return detail or t("conductor.rt_result_failed")


def load_night_detail(cluster_id: int, settings: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    """An active cluster's night from the database (no call to PVE or PBS): `counts` (`night_counts` of its due
    guests - daily ones; weekly ones on the night the backup week begins - and its own backups since the night
    began), `open` and `failed` (every such guest by name with its reason, oldest vmid first, no cap), `day_start` and
    `day` (`day_counts`: today's hourly runs). None for another mode."""
    if settings.get("mode") != "active":
        return None
    from app.services.conductor import app_defaults, page
    from app.services.conductor import settings as chain

    app = app_defaults.load()
    effective = {
        **settings,
        **{
            f: chain.resolve_cluster_value(f, settings, app).value
            for f in ("start_time", "night_end", "weekly_day", "hourly_start", "hourly_end")
        },
    }
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    cluster = observer._cluster_settings({"id": cluster_id}, effective, tz, now)
    vm_rows = db.list_cluster_guests(cluster_id)
    plans, _targets = page.load_plans(cluster_id, vm_rows, effective)
    weekly_night = cluster.week_start == cluster.day_start
    gone = {vm["vmid"] for vm in vm_rows if vm.get("gone")}
    due = [
        vm["vmid"]
        for vm in vm_rows
        if (plan := plans.get(vm["vmid"])) is not None
        and vm["vmid"] not in gone  # no longer in PVE: never due (v3.43.11)
        and plan.backup
        and plan.storage
        and not plan.problem
        and (plan.cadence == "daily" or (plan.cadence == "hourly" and plan.hourly_nightly) or weekly_night)
    ]
    # stage 3 (D1): the NIGHT only - an own backup started after the night window ended is an hourly guest's
    # daytime run (`load_day`), and an hourly guest without its nightly backup has no night at all
    day_only = {vmid for vmid, p in plans.items() if p.cadence == "hourly" and not p.hourly_nightly}
    midnight = datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tzinfo=tz).astimezone(UTC)
    own_rows = db.list_own_backups(min(cluster.day_start, midnight), cluster_id)  # (today's window: `day_counts`)
    rows = [
        r
        for r in own_rows
        if (r["started_at"] >= cluster.day_start or r["ended_at"] is None)
        and int(r["vmid"]) not in gone
        and int(r["vmid"]) not in day_only
        and (cluster.night_end is None or r["started_at"] < cluster.night_end)
    ]
    states = night_states(due, rows)
    # L8: an OK backup of a due guest since the night began counts as backed up, whoever ran it (an emergency job,
    # a PVE job, a manual run) - from the database (`backup_events`)
    others = db.ok_backup_vmids(cluster_id, cluster.day_start, cluster.night_end)
    for vmid in due:
        if vmid in others and states.get(vmid, ("open",))[0] in ("open", "failed"):
            states[vmid] = ("done", states.get(vmid, ("", []))[1])
    attention = attention_guests(cluster_id, now)  # L1: a marked guest is in the failed list (PVE refused it: too)
    for vmid in due:
        if vmid in attention and states.get(vmid, ("open",))[0] == "open":
            states[vmid] = ("failed", states.get(vmid, ("", []))[1])
    counts = dict.fromkeys(NIGHT_KEYS, 0)
    for state, _mine in states.values():
        counts["due"] += 1
        counts[state] += 1
    by_vmid = {vm["vmid"]: vm for vm in vm_rows}
    open_list: list[dict[str, Any]] = []
    failed_list: list[dict[str, Any]] = []
    if counts["open"] or counts["failed"]:
        decisions: dict[int, Mapping[str, Any]] = {}
        for d in db.list_backup_decisions(cluster_id, cluster.day_start):  # oldest first: the last one stays
            _kind, _, ident = str(d["grp"]).partition("/")
            if ident.isdigit():
                decisions[int(ident)] = d
        pause, stopped, _maintenance = observer._switches(now)
        cluster_switches, node_switches = observer.cluster_switches(now)
        ctx = {
            "now": now,
            "tz": tz,
            "day_start": cluster.day_start,
            "maintenance": observer.maintenance_spans(now, cluster_id).get(cluster_id, ()),
            "cluster_id": cluster_id,
            "nodes": {n["name"]: n["status"] for n in db.list_nodes(cluster_id)},
            "global_held": stopped or (pause is not None and pause > now),
            "cluster_switch": cluster_switches.get(cluster_id, (None, False)),
            "node_switches": node_switches,
            "night_end": cluster.night_end,
        }
        for vmid in sorted(states):
            state, mine = states[vmid]
            if state not in ("open", "failed"):
                continue
            vm = by_vmid.get(vmid, {})
            entry = {"vmid": vmid, "name": str(vm.get("name") or vmid)}
            if state == "failed":
                reason = attention[vmid] if vmid in attention and not _attempts(mine) else _failed_reason(mine)
                if vmid in attention and _attempts(mine):
                    reason = f"{reason} – {t('conductor_backup.attention')}"
                failed_list.append({**entry, "reason": reason, "attention": vmid in attention})
            else:
                plan = plans.get(vmid)
                reason = (
                    _open_reason(vmid, vm, plan, mine, decisions.get(vmid), ctx)
                    if plan is not None
                    else t("conductor.rt_open_waiting")
                )
                open_list.append({**entry, "reason": reason})
    return {
        "counts": counts,
        "open": open_list,
        "failed": failed_list,
        "day_start": cluster.day_start,
        "span": night_span(cluster.day_start, cluster.night_end, counts, rows, now),
        "day": day_counts(vm_rows, plans, effective, own_rows, tz, now),
    }


def day_counts(
    vm_rows: Iterable[Mapping[str, Any]],
    plans: Mapping[int, Any],
    settings: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    tz: ZoneInfo,
    now: datetime,
) -> dict[str, int] | None:
    """Today's hourly runs (D1) from the database: `due` the slots of today's window up to now over the hourly
    guests (backed up, still in PVE), `done` those an own backup ended OK in (from the slot to the next one),
    `failed` the others in which an own attempt failed. None without an hourly guest or before the window."""
    from app.services.conductor import cadence

    start = settings.get("hourly_start") or "07:00"
    end = settings.get("hourly_end") or "19:00"
    start, end = (v.strftime("%H:%M") if hasattr(v, "strftime") else str(v)[:5] for v in (start, end))
    day = now.astimezone(tz).date()
    by_guest: dict[int, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_guest.setdefault(int(r["vmid"]), []).append(r)
    counts = {"due": 0, "done": 0, "failed": 0}
    hourly = False
    for vm in vm_rows:
        plan = plans.get(vm["vmid"])
        if plan is None or plan.cadence != "hourly" or not plan.backup or vm.get("gone") or plan.problem:
            continue
        hourly = True
        slots = [x for x in cadence.slots(day, tz, plan.hourly_every or 1, start, end) if x <= now]
        mine = by_guest.get(vm["vmid"], [])
        for k, slot in enumerate(slots):
            following = slots[k + 1] if k + 1 < len(slots) else None
            inside = [r for r in mine if r["started_at"] >= slot and (following is None or r["started_at"] < following)]
            counts["due"] += 1
            if any(r["ok"] is True and r["ended_at"] is not None for r in inside):
                counts["done"] += 1
            elif any(r in _attempts(inside) and r["ok"] is False for r in inside):
                counts["failed"] += 1
    return counts if hourly and counts["due"] else None


def day_text(counts: Mapping[str, int] | None) -> str:
    return t("conductor_backup.rt_day", **counts) if counts else ""


def load_night(cluster_id: int, settings: Mapping[str, Any], now: datetime) -> dict[str, int] | None:
    """`night_counts` of an active cluster from the database (see `load_night_detail`). None for another mode."""
    detail = load_night_detail(cluster_id, settings, now)
    return detail["counts"] if detail is not None else None


def night_lists(detail: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The lines under the night summary: the open and the failed guests by name with their reason. Guests that
    share a reason stand together and the reason follows once (`groups`, in the order of each reason's first
    guest): a maintenance window holds every guest of the cluster for the same reason."""
    if not detail:
        return []
    out = []
    for key in ("open", "failed"):
        groups: dict[str, list[Any]] = {}
        for g in detail[key]:
            groups.setdefault(g["reason"], []).append(g)
        if groups:
            out.append(
                {
                    "label": t(f"conductor.rt_night_{key}"),
                    "guests": detail[key],
                    "groups": [{"reason": reason, "guests": guests} for reason, guests in groups.items()],
                }
            )
    return out


def _backup_place(place: str) -> tuple[str, str, str, str]:
    """(shown, PBS server, store, namespace) of a backup location ("pbs:<server>/<store>[/<ns>]"); a PVE storage
    has no server."""
    if place.startswith("pbs:"):
        server, _, rest = place[4:].partition("/")
        store, _, ns = rest.partition("/")
        return PATH.join(p for p in (server, store, ns) if p), server, store, ns
    return place.removeprefix("pve:") or "–", "", "", ""


def load_gone(vm_rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The cluster's guests no longer in PVE (`db_clusters.gone_sql`) with what is left of them, from the
    database: vmid, name, the last backup's time and per place the snapshots there and, where the PBS's
    snapshot index files were counted (`pbs_space`), how much the group takes. Backup Sentinel never deletes them."""
    from app.services import human_format, pbs_space

    gone = sorted((vm for vm in vm_rows if vm.get("gone")), key=lambda vm: vm["vmid"])
    if not gone:
        return []
    places: dict[int, list[Mapping[str, Any]]] = {}
    for row in db.remaining_backups([vm["id"] for vm in gone]):
        places.setdefault(row["vm_id"], []).append(row)
    conns = {str(c["name"] or "").strip().lower(): c["id"] for c in db.list_pbs_connections()}
    usage: dict[tuple[int, str], dict[tuple[str, str, str], int | None]] = {}

    def size_of(server: str, store: str, ns: str, backup_type: str, vmid: int) -> int | None:
        pbs_id = conns.get(server.lower())
        if pbs_id is None or not store:
            return None
        if (pbs_id, store) not in usage:
            try:
                groups = pbs_space.usage(pbs_id, store)["groups"]
            except Exception:  # the space is extra: the list stands without it
                groups = []
            usage[(pbs_id, store)] = {(g["ns"], g["backup_type"], str(g["backup_id"])): g["bytes"] for g in groups}
        return usage[(pbs_id, store)].get((ns, backup_type, str(vmid)))

    tz = ZoneInfo(DEFAULT_TIMEZONE)
    out = []
    for vm in gone:
        rows = places.get(vm["id"], [])
        backup_type = "ct" if vm.get("guest_type") == "lxc" else "vm"
        where = []
        for row in rows:
            shown, server, store, ns = _backup_place(str(row["place"] or ""))
            size = size_of(server, store, ns, backup_type, vm["vmid"]) if server else None
            one = "_one" if row["snapshots"] == 1 else ""  # "1 Snapshot" / "N Snapshots"
            text = t(f"conductor.rt_gone_place{one}", place=shown, count=row["snapshots"])
            if size:
                text = t(f"conductor.rt_gone_place_size{one}", place=shown, count=row["snapshots"],
                         size=human_format.format_size_coarse(size))  # fmt: skip
            where.append(text)
        latest = max((r["latest"] for r in rows), default=None)
        out.append(
            {
                "vmid": vm["vmid"],
                "name": str(vm.get("name") or vm["vmid"]),
                "last": latest.astimezone(tz).strftime("%d.%m.%Y") if latest else "–",
                "where": where,
                "since": vm["missing_since"].astimezone(tz).strftime("%d.%m.%Y") if vm.get("missing_since") else "",
            }
        )
    return out


def build(
    data: Mapping[str, Any],
    info: Info,
    names: Mapping[str, str],
    tz: tzinfo | None = None,
) -> dict[str, Any] | None:
    """The box of the Run tab from `dryrun.timeline()`'s data; None when
    neither the cluster nor one of its datastores is in dry run or active, and
    Backup Sentinel has no tasks of its own on them (`data["own_recent"]`)."""
    tz = tz or ZoneInfo(DEFAULT_TIMEZONE)
    words = _Names(names)
    ds_lanes = _ds_lane_ids(data)

    def mode_of(lane: Mapping[str, Any]) -> str:
        return info.ds_modes.get((lane["host"], lane["store"]), "off")

    active_lanes = {lane["id"] for lane in ds_lanes if mode_of(lane) == "active"}
    dry_lanes = {lane["id"] for lane in ds_lanes if mode_of(lane) == "dry_run"}
    dry_on = info.cluster_mode == "dry_run" or bool(dry_lanes)
    if not dry_on and not active_lanes and not data.get("own_recent"):
        return None
    now, since, until = data["now"], data["since"], data["until"]
    node_lanes = info.cluster_mode == "dry_run"
    wide = until - since > BACK + AHEAD  # the week view
    max_bars = MAX_BARS * (WIDE if wide else 1)
    night_bands = window_bands(info.nights, since, until, tz, "night", t("conductor.rt_band_night"))
    used_bands: set[str] = set()

    decisions = {d["id"]: _decision(d, tz, words) for d in data["decisions"]}
    active_rows = {
        d["id"]: _active_decision(d, tz, words, info.maintenance, now) for d in data.get("active_decisions", ())
    }
    # A verify that did not end well says when and why the next try comes - only the group's latest one (an
    # older bar's group has been tried again since), and only while a snapshot of the group is still open.
    holds = _verify_holds()
    newest: dict[tuple[str, str, str, str], datetime] = {}
    for src in data["real"]:
        if _kind(src["kind"]) == "verify" and src.get("group"):
            key4 = _verify_key(src)
            newest[key4] = max(newest.get(key4, src["start"]), src["start"])

    def retry_of(src: Mapping[str, Any], key4: tuple[str, str, str, str], start: datetime) -> str:
        unwell = src.get("end") is not None and src.get("ok") is not True
        if not unwell or start < newest.get(key4, start):
            return ""
        return retry_text(holds.get(key4), tz)

    for d in data.get("active_decisions", ()):
        task = d.get("task")
        if d["kind"] == "verify" and task is not None and (row := active_rows.get(d["id"])) is not None:
            row["retry"] = retry_of(task, row["key4"], d["start"])
    # A datastore that is active plans nothing in dry run: what it recorded before the switch is not "now".
    virtual_now = [
        d
        for d in data["decisions"]
        if not (
            d["kind"] not in ("backup", "sync") and (f"ds:{d['host']}/{d['store']}" in active_lanes)  # its own duties
        )
    ]
    counts = running_counts(virtual_now, now)
    own_counts = _own_counts(data["real"], active_lanes, info.cluster_id, {lane["id"] for lane in data["lanes"]})

    lane_by_id = {lane["id"]: lane for lane in data["lanes"]}
    sync_active = set(info.sync_active)

    def conducted(src: Mapping[str, Any]) -> bool:
        """Whether Backup Sentinel conducts this kind of task on the bar's lane: an active datastore's prune, GC and
        verify; an active cluster's backups (of its own guests: `cluster_guest`, or an own backup); a sync into a
        datastore whose routes are all active. Node lanes are shown in a cluster dry run only: never."""
        lane = lane_by_id.get(src["lane"])
        if lane is None or lane["kind"] != "datastore":
            return False
        if src["kind"] in DS_DUTIES:
            return mode_of(lane) == "active"
        if src["kind"] == "backup":
            return info.cluster_mode == "active" and bool(src.get("ours") or src.get("cluster_guest"))
        if src["kind"] == "sync":
            return (lane["host"], lane["store"]) in sync_active
        return False

    def foreign(src: Mapping[str, Any]) -> bool:
        """A real task that is not Backup Sentinel's where Backup Sentinel conducts its kind: the exception."""
        return not src.get("ours") and conducted(src)

    # The chip "Dry-Run" marks the exception: only in a box that also shows what Backup Sentinel conducts.
    chip_dry = bool(active_lanes) or info.cluster_mode == "active"

    data = {**data, "real": _with_live_gc(data["real"], lane_by_id)}
    lanes = []
    lane_names: dict[str, list[str]] = {}
    used_kinds: set[str] = set()
    used_muted = used_foreign = used_plain = used_agg = used_guess = used_running = used_elsewhere = False
    order = 0
    for lane in data["lanes"]:
        if lane["kind"] == "node" and not node_lanes:
            continue
        rows = []
        label, parts = _lane_label(lane, words)
        lane_names[lane["id"]] = parts
        lane_active = lane["id"] in active_lanes
        for virtual, source in ((False, data["real"]), (True, data["virtual"])):
            if virtual and lane_active:
                continue  # an active datastore draws what Backup Sentinel did, never what it would do
            bars = []
            lane_source = [src for src in source if src["lane"] == lane["id"]]
            if not virtual:
                lane_source = _aggregate_ticks(lane_source, tz)
            for src in lane_source:
                order += 1
                bar = _bar(src, virtual, since, until, now, order)
                if bar is None:
                    continue
                if virtual:
                    row = decisions.get(src["id"])
                    if row is None:
                        continue
                    bar.update(row=row, tip=row["tip"])
                else:
                    other = foreign(src)
                    note = bool(src.get("ours")) and not conducted(src)
                    if other:
                        bar["cls"] += " is-foreign"
                    # another cluster's task on a datastore both use: its outline only (operator decision
                    # 2026-12-05). Its guest belongs to another cluster, or it pulls from a datastore that is
                    # not in this diagram.
                    if src.get("guest_cluster") or (
                        src["kind"] == "sync"
                        and src.get("src_host")
                        and f"ds:{src['src_host']}/{src['src_store']}" not in lane_by_id
                    ):
                        bar["cls"] += " is-elsewhere"
                        used_elsewhere = True
                    used_running = used_running or "is-running" in bar["cls"]
                    bar.update(
                        row=None,
                        foreign=other,
                        tip=_agg_tip(src, tz, other, note)
                        if src.get("agg")
                        else _real_tip(src, tz, other, note, _real_place(src, words), now),
                    )
                    if src.get("ours") and _kind(src["kind"]) == "verify" and not src.get("agg"):
                        if retry := retry_of(src, _verify_key(src), src["start"]):
                            bar["tip"] += "\n" + retry
                    used_guess = used_guess or bool(bar["guess_w"])
                    used_foreign = used_foreign or other
                    used_plain = used_plain or not (other or bar["own"])
                used_kinds.add(bar["kind"])
                used_muted = used_muted or "is-muted" in bar["cls"]
                if bar["count"] > 1:
                    used_agg = True
                bars.append(bar)
            more = max(0, len(bars) - max_bars)
            if more:  # keep the bars nearest to now
                centre = float(_num(_pct(now, since, until)))
                bars = sorted(
                    bars,
                    key=lambda b: (_rank(b["cls"], b["tick"]), abs(float(b["x"]) + float(b["w"]) / 2 - centre)),
                )[:max_bars]
                bars.sort(key=lambda b: b["order"])
            levels = _place_by_node(bars) if lane["kind"] == "datastore" else _place(bars)
            caption = t("conductor.rt_row_virtual" if virtual else "conductor.rt_row_real")
            if wide and not virtual:
                caption = t("conductor.rt_row_real_week")  # "today" does not fit seven days
            if lane_active and not virtual:
                caption = t("conductor.rt_row_active")
            rows.append(
                {
                    "virtual": virtual,
                    "caption": caption,
                    "label": f"{label}: {caption}",
                    "bars": bars,
                    "more": t("conductor.rt_more", count=more) if more else "",
                    "height": PAD * 2 + (levels - 1) * PITCH + BAR_H,
                }
            )
        key = (lane.get("host"), lane.get("store"))
        mode = info.ds_modes.get(key, "off") if lane["kind"] == "datastore" else ""
        # Behind the bars: where a route pulls into the datastore its pull windows (each route's own, one above
        # the other when they differ), on every other lane the cluster's night.
        pulled = info.pull_windows.get(key) if lane["kind"] == "datastore" else None
        if pulled:
            lane_bands = []
            for i, entry in enumerate(pulled):
                sources = [  # one route a line: the place it pulls from, as everywhere "PBS | datastore | namespace"
                    " | ".join(x for x in (names.get(h, h), store, ns) if x) for h, store, ns in entry["routes"]
                ]
                for band in window_bands(
                    entry["spans"], since, until, tz, "pull", t("conductor.rt_band_pull"), sources
                ):
                    lane_bands.append(band | {"y": _num(100 * i / len(pulled)), "h": _num(100 / len(pulled))})
        elif lane["kind"] == "datastore" and key in info.pull_targets:
            lane_bands = []  # pulled into by a route that is off: no window of Backup Sentinel's, and no night
        else:
            lane_bands = [band | {"y": "0", "h": "100"} for band in night_bands]
        # The cluster's maintenance holds its backups: its band lies on every lane that shows the night (a
        # datastore a route pulls into shows pull windows instead, and those go on during a maintenance).
        held_lane = not (lane["kind"] == "datastore" and key in info.pull_targets)
        used_bands.update(band["cls"] for band in lane_bands)
        lanes.append(
            {
                "id": lane["id"],
                "bands": lane_bands,
                "maint": held_lane,
                "kind": lane["kind"],
                "label": label,
                "parts": parts,
                "slow": lane["kind"] == "datastore" and key in set(info.slow),
                "mode": mode,
                "ds_off": lane["kind"] == "datastore" and mode not in ("dry_run", "active"),
                "ds_dry": chip_dry and mode == "dry_run",
                "health": _health_chips((data.get("ds_health") or {}).get(key), data, key, mode, tz, now)
                if lane["kind"] == "datastore"
                else [],
                "rows": rows,
            }
        )

    # --- restore tests (stage 5): their own lane after the datastores; the gate's rows join the table ---
    restore = data.get("restore") or {}
    restore_lane = _restore_lane(restore, since, until, now)
    if restore_lane is not None:
        lanes.append(restore_lane)
        used_kinds.add("restore")
    restore_rows = list(restore.get("rows") or ())
    # --- end restore tests ---
    bands = maintenance_bands(info.maintenance, since, until, tz)
    notes = _notes(data, info, words, node_lanes, bool(dry_lanes), bool(active_lanes))
    if not decisions and not active_rows and (dry_on or active_lanes):
        notes.insert(0, {"cls": "info", "text": t("conductor.rt_empty_new")})
    every = [*decisions.values(), *active_rows.values(), *restore_rows]
    table, table_more = _table(every, tz)
    legend_kinds = [k for k in (*KNOWN, "other") if k in KINDS or k in used_kinds]
    cap = MAX_ROWS * (WIDE_ROWS if wide else 1)
    jobs, jobs_more = _real_jobs(data["real"], lane_names, tz, foreign, cap)
    rows, rows_more = _rows(every, jobs, jobs_more, cap)

    # Headline: what Backup Sentinel really runs (active datastores), and what it would run (dry run).
    parts_text: list[dict[str, str]] = []
    if active_lanes or running_text(own_counts):
        parts_text.append({"text": own_headline(own_counts), "since": ""})
    dry_since = t("conductor.rt_since", time=_clock(info.since, tz, True)) if info.since else ""
    if dry_on:
        parts_text.append({"text": dry_headline(counts) if active_lanes else headline(counts), "since": dry_since})
    switched_back = not dry_on and not active_lanes
    if switched_back:  # nothing is on any more; what Backup Sentinel did meanwhile is still shown
        parts_text.append({"text": t("conductor.rt_switched_back", days=OWN_DAYS), "since": ""})
    used_own = any(r.get("ours") and r["lane"] in lane_names for r in data["real"])
    show_active = bool(active_lanes) or bool(active_rows) or used_own or bool(data.get("own_recent"))
    # "filled: scheduled jobs" only where the old world still runs: a lane Backup Sentinel does not conduct (node lanes
    # of a cluster dry run, datastores in dry run or off), or a filled bar that is neither Backup Sentinel's nor foreign.
    plain_lanes = any(
        lane["kind"] == "node" or (lane["kind"] == "datastore" and lane["mode"] != "active") for lane in lanes
    )
    return {
        "title": t("conductor.rt_title_run" if show_active else "conductor.rt_title"),
        "intro": t("conductor.rt_intro" if dry_on else "conductor.rt_intro_real"),
        "headline": " ".join(p["text"] for p in parts_text),
        "headline_parts": parts_text,
        "since": dry_since if dry_on else "",
        "counts": counts,
        "own_counts": own_counts,
        "notes": notes,
        "ticks": ticks(since, until, tz),
        "now": {"x": _num(_pct(now, since, until)), "label": t("conductor.rt_now_label")},
        "lanes": lanes,
        "legend": [{"kind": k, "label": t(f"conductor.rt_kind_{k}")} for k in legend_kinds],
        "legend_virtual": dry_on,
        "legend_real": plain_lanes or used_plain,
        "legend_foreign": used_foreign,
        "legend_muted": used_muted,
        "legend_running": used_running,
        "legend_elsewhere": used_elsewhere,
        "legend_agg": used_agg,
        "legend_guess": used_guess,
        # the cluster's maintenance windows: a band in the axis and behind the bars of the lanes that show the
        # night (legend only when drawn)
        "maint_bands": bands,
        "legend_maint": bool(bands),
        "legend_night": "night" in used_bands,
        "legend_pull": "pull" in used_bands,
        "hours": int((until - since).total_seconds() // 3600),
        "week": wide,
        "show_state": show_active,
        "decisions": table,
        "decisions_more": t("conductor.rt_more_not_shown", count=table_more) if table_more else "",
        "night": night_text(info.night, info.night_span, tz)
        if info.night is not None and info.cluster_mode == "active"
        else "",
        "night_lists": info.night_lists if info.night is not None and info.cluster_mode == "active" else [],
        "day": day_text(info.day) if info.cluster_mode == "active" else "",  # stage 3 (D1)
        "has_bars": bool(used_kinds),
        "jobs": jobs,
        "jobs_more": t("conductor.rt_more_not_shown", count=jobs_more) if jobs_more else "",
        "rows": rows,
        "row_filter": _row_filter(rows),
        "rows_per_page": ROWS_PER_PAGE,
        "rows_more": t("conductor.rt_more_not_shown", count=rows_more) if rows_more else "",
        "span": t(
            "conductor.rt_span_week",
            days=int((now - since) / timedelta(days=1)),
            ahead=int((until - now).total_seconds() // 3600),
        )
        if wide
        else t(
            "conductor.rt_span",
            back=int((now - since).total_seconds() // 3600),
            ahead=int((until - now).total_seconds() // 3600),
        ),
    }


def night_spans(
    start_time: Any, night_end: Any, since: datetime, until: datetime, tz: ZoneInfo
) -> tuple[tuple[datetime, datetime], ...]:
    """The cluster's night windows that touch the period: from each local day's `start_time` to the first
    `night_end` after it. () when the cluster has no night end (its backups may run all day)."""
    if start_time is None or night_end is None:
        return ()
    as_time = lambda v: v if hasattr(v, "hour") else observer._hhmm(v)  # noqa: E731
    begin, end = as_time(start_time), as_time(night_end)
    out = []
    day = since.astimezone(tz).date() - timedelta(days=1)
    while True:
        start = datetime.combine(day, begin, tzinfo=tz).astimezone(UTC)
        if start >= until:
            break
        stop = observer.night_end_after(start, tz, end)
        if stop > since:
            out.append((start, stop))
        day += timedelta(days=1)
    return tuple(out)


def pull_windows(
    routes: Iterable[Mapping[str, Any]],
    since: datetime,
    until: datetime,
    tz: ZoneInfo,
    app: Mapping[str, Any] | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Per destination datastore: {"routes" ((source host, source store, destination namespace) each), "spans"}
    for every route into it that is not off, each by the windows that hold for it (its own, else the app's).
    Routes with the same open stretches share one entry. A stretch that reaches past the period keeps its real
    start and end (the band is cut when drawn, its text says the whole window)."""
    if app is None:
        from app.services.conductor import app_defaults  # reads the database: only where the box is loaded

        app = app_defaults.load()
    reach = timedelta(days=8)  # a window is at most a week long: one that is open at `since` began after this
    days = int((until - since + 2 * reach) / timedelta(days=1)) + 1
    found: dict[tuple[str, str], dict[tuple, list[tuple[str, str, str]]]] = {}
    for r in routes:
        if (r.get("mode") or "off") == "off":
            continue
        windows = chain.resolve_route_value("windows", r, app).value
        spans = tuple(
            (a, b) for a, b in chain.open_spans(windows, since - reach, tz, days=days) if a < until and b > since
        )
        found.setdefault((r["dst_host"], r["dst_store"]), {}).setdefault(spans, []).append(
            (r["src_host"], r["src_store"], r.get("dst_ns") or "")
        )
    return {
        key: [{"routes": sources, "spans": spans} for spans, sources in by_spans.items()]
        for key, by_spans in found.items()
    }


def window_bands(
    spans: Iterable[tuple[datetime, datetime]], since: datetime, until: datetime, tz: tzinfo, cls: str, label: str,
    lines: Iterable[str] = (),
) -> list[dict[str, Any]]:  # fmt: skip
    """Open stretches as bands behind a lane's bars (x and width in percent, like the bars): the cluster's
    nights (`cls` "night") or a route's pull windows ("pull"). The tooltip: `label` as its headline (`title`),
    below it "<from> – <until>" and `lines`, one each (a pull window's routes)."""
    lines = list(lines)
    out = []
    for begin, end in spans:
        start, stop = max(begin, since), min(end, until)
        if stop <= start:
            continue
        x = _pct(start, since, until)
        same_day = begin.astimezone(tz).date() == end.astimezone(tz).date()
        tip = "\n".join([f"{_clock(begin, tz, True)} – {_clock(end, tz, not same_day)}", *lines])
        out.append({"x": _num(x), "w": _num(_pct(stop, since, until) - x), "cls": cls, "title": label, "tip": tip})
    return out


def maintenance_bands(spans: Iterable[Any], since: datetime, until: datetime, tz: tzinfo) -> list[dict[str, Any]]:
    """The cluster's maintenance windows in the shown period as bands (x and width in percent, like the bars, so
    the zoom keeps them in place), with the tooltip "Wartung: {reason} · {from}–{until}"."""
    out = []
    for span in spans:
        start, end = max(span.start, since), min(span.end, until)
        if end <= start:
            continue
        x = _pct(start, since, until)
        same_day = span.start.astimezone(tz).date() == span.end.astimezone(tz).date()
        tip = t("conductor_backup.maint_band", reason=span.reason, start=_clock(span.start, tz, True),
                end=_clock(span.end, tz, not same_day))  # fmt: skip
        out.append({"x": _num(x), "w": _num(_pct(end, since, until) - x), "tip": tip})
    return out


# --- restore tests (stage 5) ---


def _restore_lane(restore: Mapping[str, Any], since: datetime, until: datetime, now: datetime) -> dict[str, Any] | None:
    """The "Restore-Tests" lane (restore_timeline.shape's bar sources): the tests that ran; None when it has
    no bar in the window. A test held back is not drawn: dozens of them wait for one datastore at a time,
    which says nothing here and hides what runs. The restore page names each one's reason; the table below
    the diagram lists no waiting test either."""
    rows = []
    any_bar = False
    order = 0
    for virtual, key, caption in ((False, "ran", "row_ran"),):
        bars = []
        for src in restore.get(key) or ():
            order += 1
            bar = _bar(src, virtual, since, until, now, order)
            if bar is None:
                continue
            if src.get("tick"):  # a "may start" decision: an instant
                bar.update(w="0", tick=True, cls=bar["cls"] + " is-tick")
            bar.update(row=None, tip=src.get("tip", ""))
            bars.append(bar)
        any_bar = any_bar or bool(bars)
        levels = _place(bars)
        text = t(f"conductor.restore_gate.{caption}")
        rows.append(
            {
                "virtual": virtual,
                "caption": text,
                "label": f"{t('conductor.restore_gate.lane')}: {text}",
                "bars": bars,
                "more": "",
                "height": PAD * 2 + (levels - 1) * PITCH + BAR_H,
            }
        )
    if not any_bar:
        return None
    label = t("conductor.restore_gate.lane")
    return {
        "id": "restore",
        "kind": "restore",
        "label": label,
        "parts": [label],
        "slow": False,
        "mode": "",
        "ds_off": False,
        "ds_dry": False,
        "rows": rows,
    }


# --- end restore tests ---


def _own_stores(topology: Mapping[str, Any], connections: list[Mapping[str, Any]]) -> set[tuple[str, str]]:
    return set(dryrun.topology_stores(topology, {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}))


def dry_run_on(cluster_id: int, topology: Mapping[str, Any], connections: list[Mapping[str, Any]]) -> bool:
    """Whether the Run tab offers the box: the cluster or one of the datastores of its diagram is in dry
    run or active, or Backup Sentinel started a task there in the last OWN_DAYS days (a few small queries; the
    cluster page asks this before it offers the box)."""
    if db.get_conductor_cluster(cluster_id)["mode"] == "dry_run":
        return True
    stores = _own_stores(topology, connections)
    if any(
        d["mode"] in ("dry_run", "active") and (d["pbs_host"], d["store"]) in stores
        for d in db.list_conductor_datastores()
    ):
        return True
    return db.own_tasks_exist(stores, datetime.now(UTC) - timedelta(days=OWN_DAYS))


def load(cluster: Mapping[str, Any], now: datetime | None = None, back: timedelta = BACK) -> dict[str, Any] | None:
    """The box for one cluster (None when nothing of the conductor is on there): the timeline of
    the last 24 (`back`; the week view: WEEK) and the next 12 hours plus the switches. Reads the database
    and what the last observations found unreadable — no call to PVE or PBS."""
    now = now or datetime.now(UTC)
    since, until = now - back, now + AHEAD
    cid = cluster["id"]
    settings = db.get_conductor_cluster(cid)
    datastores = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    connections = db.list_pbs_connections()
    topology = topology_store.load(cid)
    data = dryrun.timeline(cid, since, until, now, connections, topology)
    keys = {(lane["host"], lane["store"]) for lane in data["lanes"] if lane["kind"] == "datastore"}
    shown = {k: d for k, d in datastores.items() if k in keys}
    if (
        settings["mode"] != "dry_run"
        and not any(d["mode"] in ("dry_run", "active") for d in shown.values())
        and not data["own_recent"]
    ):
        return None
    since_marks = [d["dry_run_since"] for d in shown.values() if d["mode"] == "dry_run" and d.get("dry_run_since")]
    if settings["mode"] == "dry_run" and settings.get("dry_run_since"):
        since_marks.append(settings["dry_run_since"])
    # Switches set before the stamp existed: the first decision on record.
    first = min((d["decided_at"] for d in data["decisions"]), default=None)
    active_marks = [d["active_since"] for d in shown.values() if d["mode"] == "active" and d.get("active_since")]
    night = _night_or_none(cid, settings, now)
    route_modes: dict[tuple[str, str], list[str]] = {}
    routes = db.list_conductor_routes()
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    for route in routes:
        route_modes.setdefault((route["dst_host"], route["dst_store"]), []).append(route.get("mode") or "off")
    info = Info(
        cluster_id=cid,
        cluster_mode=settings["mode"],
        ds_modes={k: d["mode"] for k, d in shown.items()},
        slow={k for k, d in shown.items() if d["slow"]},
        since=min(since_marks) if since_marks else first,
        unreadable=observer.unreadable(),
        not_ready=observer.verify_not_ready(),
        active_since=min(active_marks) if active_marks else None,
        night=night["counts"] if night else None,
        night_span=night.get("span") if night else None,
        night_lists=night_lists(night),
        day=night.get("day") if night else None,
        sync_active={k for k, modes in route_modes.items() if all(m == "active" for m in modes)},
        unchanged=observer.verify_unchanged(),
        waits=_verify_waits(),
        pulls=_pull_holds(),
        pull_waits=_pull_waits(),
        maintenance=_maintenance_or_none(cid, now),
        nights=_nights_or_none(settings, since, until, tz),
        pull_windows=_pull_windows_or_none(routes, since, until, tz),
        pull_targets={(r["dst_host"], r["dst_store"]) for r in routes},
    )
    display = pbs_topology.display_names(connections)
    data["restore"] = restore_timeline.load(cid, since, until, now, display)  # stage 5
    data["real"] = _with_live_backups(data["real"], cluster)
    return build(data, info, display)


def _nights_or_none(
    settings: Mapping[str, Any], since: datetime, until: datetime, tz: ZoneInfo
) -> tuple[tuple[datetime, datetime], ...]:
    """The night windows of a cluster that is in dry run or active, by the times that hold for it (its own, else
    the app's). A background only: never takes the box down."""
    if settings.get("mode") not in ("dry_run", "active"):
        return ()
    try:
        from app.services.conductor import app_defaults

        app = app_defaults.load()
        start = chain.resolve_cluster_value("start_time", settings, app).value
        end = chain.resolve_cluster_value("night_end", settings, app).value
        return night_spans(start, end, since, until, tz)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("The night windows of the timeline could not be read")
        return ()


def _pull_windows_or_none(
    routes: Iterable[Mapping[str, Any]], since: datetime, until: datetime, tz: ZoneInfo
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    try:
        return pull_windows(routes, since, until, tz)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("The pull windows of the timeline could not be read")
        return {}


def _pull_holds() -> list[dict[str, Any]]:
    from app.services.conductor import engine  # as `_verify_waits`

    return engine.last_pull_holds()


def _pull_waits() -> list[dict[str, Any]]:
    from app.services.conductor import engine  # as `_verify_waits`

    return engine.last_pull_waits()


def _verify_waits() -> dict[tuple[str, str, str, str], str]:
    from app.services.conductor import engine  # engine imports the dry run, which this module imports

    return engine.last_verify_waits()


def _verify_holds() -> dict[tuple[str, str, str, str], tuple]:
    from app.services.conductor import engine  # as `_verify_waits`

    try:
        return engine.last_verify_holds()
    except Exception:
        return {}


def _maintenance_or_none(cluster_id: int, now: datetime) -> tuple[Any, ...]:
    try:
        return observer.maintenance_spans(now, cluster_id).get(cluster_id, ())
    except Exception:  # the band never takes the box down
        import logging

        logging.getLogger(__name__).exception("The maintenance windows of cluster %s could not be read", cluster_id)
        return ()


def _night_or_none(cluster_id: int, settings: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
    try:
        return load_night_detail(cluster_id, settings, now)
    except Exception:  # the summary never takes the box down
        import logging

        logging.getLogger(__name__).exception("The night summary of cluster %s could not be read", cluster_id)
        return None


ATTENTION_DAYS = 14  # how far back a double failure keeps the mark (until acknowledged)


def attention_guests(cluster_id: int, now: datetime) -> dict[int, str]:
    """L1: vmid -> why the guest needs attention ("braucht Aufmerksamkeit"), from the database and the executor's
    memory, until an admin acknowledges it (`vm_policies.c_attention_ack_at`): two own backups that failed as an
    attempt in one backup night (within ATTENTION_DAYS) after the acknowledgement, or PVE refused its start
    tonight (`backup_exec.refused_guests`) and nobody acknowledged it since the night began."""
    from app.services.conductor import app_defaults
    from app.services.conductor import settings as chain

    settings = db.get_conductor_cluster(cluster_id)
    if settings.get("mode") != "active":
        return {}
    app = app_defaults.load()
    start = observer._hhmm(chain.resolve_cluster_value("start_time", settings, app).value)
    end = observer._hhmm(chain.resolve_cluster_value("night_end", settings, app).value)
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    acks = db.attention_acks(cluster_id)
    nights: dict[tuple[int, datetime], int] = {}
    for row in _attempts(db.list_own_backups(now - timedelta(days=ATTENTION_DAYS), cluster_id)):
        vmid = int(row["vmid"])
        if row["ok"] is not False or (acks.get(vmid) and row["started_at"] <= acks[vmid]):
            continue
        begun = observer.day_start(row["started_at"], tz, start)
        if row["started_at"] >= observer.night_end_after(begun, tz, end):  # a daytime (hourly) run: not the night's
            continue
        nights[(vmid, begun)] = nights.get((vmid, begun), 0) + 1
    out: dict[int, str] = {}
    for (vmid, begun), count in sorted(nights.items()):
        if count >= 2:
            out[vmid] = t("conductor_backup.attention_failed_twice", day=begun.astimezone(tz).strftime("%d.%m.%Y"))
    tonight = observer.day_start(now, tz, start)
    for vmid, why in backup_exec.refused_guests(cluster_id, now).items():
        if not (acks.get(vmid) and acks[vmid] >= tonight):
            out.setdefault(vmid, t("conductor_backup.attention_refused", reason=why))
    return out


def gone_box(cluster_id: int) -> list[dict[str, Any]]:
    """The Run tab's box of the guests no longer in PVE (`load_gone`; not planned in a dry run either); empty
    when it cannot be read."""
    try:
        return load_gone(db.list_cluster_guests(cluster_id))
    except Exception:  # the list never takes the box down
        import logging

        logging.getLogger(__name__).exception("The gone guests of cluster %s could not be read", cluster_id)
        return []


class OwnRunning:
    """Backup Sentinel's open own tasks with what places them in a cluster's diagram, read once for one page: the
    start page asks for the counts and for the pulls (before: the same three tables twice). The PBS
    connections and the diagrams are read only when asked - without an open task nobody asks."""

    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = list(db.open_own_tasks())
        self._hosts: dict[int, str] | None = None
        self._topologies: dict[int, Any] | None = None

    @property
    def hosts(self) -> dict[int, str]:
        if self._hosts is None:
            self._hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
        return self._hosts

    @property
    def topologies(self) -> dict[int, Any]:
        if self._topologies is None:
            self._topologies = dict(db.list_cluster_topologies())
        return self._topologies


def own_counts_by_cluster(now: datetime, running: OwnRunning | None = None) -> dict[int, dict[str, int]]:
    """cluster id → what Backup Sentinel really runs right now: its own backups of the cluster, and its own tasks on the
    active datastores of the cluster's diagram - a pull only when its source is in the diagram too (only
    clusters where something runs). `running`: the open own tasks already read for this page."""
    running = running or OwnRunning()
    open_tasks = [t_ for t_ in running.tasks if t_["kind"] in COUNTED]
    if not open_tasks:
        return {}
    modes = {(d["pbs_host"], d["store"]): d["mode"] for d in db.list_conductor_datastores()}
    hosts = running.hosts
    result: dict[int, dict[str, int]] = {}
    topologies = running.topologies
    backing_up = {t_["cluster_id"] for t_ in open_tasks if t_["kind"] == "backup" and t_.get("cluster_id") is not None}
    places: dict[int, set] = {}  # read only when a group's task asks: most ticks have none

    def anothers(task: Mapping[str, Any], cid: int) -> bool:
        """A task on a group in a namespace only another cluster writes or copies into (a shared datastore)."""
        if not task.get("grp") or task["kind"] == "gc":
            return False
        if not places:
            routes = db.list_conductor_routes()
            places.update({c["id"]: observer._cluster_places(c["id"], hosts, routes) for c in db.list_clusters()})
        place = (task["pbs_host"], task["store"], task.get("ns") or "")
        if place in places.get(cid, ()):
            return False
        return any(place in found for other, found in places.items() if other != cid)

    for cid in sorted(set(topologies) | backing_up):
        shown = set(dryrun.topology_stores(topologies.get(cid) or {}, hosts))
        stores = {k for k in shown if modes.get(k) == "active"}
        counts = dict.fromkeys(COUNTED, 0)
        for task in open_tasks:
            if task["kind"] == "backup" and task.get("cluster_id") is not None:
                # an own backup is the cluster's, whatever the mode of its target (seen live: an active cluster
                # backing up to a datastore in dry run showed only the dry run's part)
                counts["backup"] += task["cluster_id"] == cid
            elif (task["pbs_host"], task["store"]) in stores and not anothers(task, cid):
                # a pull from a datastore outside this diagram is another cluster's (a shared offsite datastore)
                foreign = task["kind"] == "sync" and task.get("src_host")
                counts[task["kind"]] += not foreign or (task["src_host"], task["src_store"]) in shown
        if any(counts.values()):
            result[cid] = counts
    return result


def own_pulls_by_cluster(running: OwnRunning | None = None) -> dict[int, list[str]]:
    """cluster id → Backup Sentinel's pulls that run right now, one line each ("NAME vm/100: source → offsite | ns"):
    the start page's replication badge counts pulls, not routes. A pull is the cluster's when its offsite and
    its source datastore are both in the cluster's diagram (as `own_counts_by_cluster` counts it)."""
    running = running or OwnRunning()
    pulls = [t_ for t_ in running.tasks if t_["kind"] == "sync" and t_.get("src_host")]
    if not pulls:
        return {}
    hosts = running.hosts
    label = guest_names.labeller()
    result: dict[int, list[str]] = {}
    for cid, topology in sorted(running.topologies.items()):
        shown = set(dryrun.topology_stores(topology or {}, hosts))
        for task in pulls:
            if (task["pbs_host"], task["store"]) in shown and (task["src_host"], task["src_store"]) in shown:
                ns, group = task.get("ns") or "", task.get("grp") or ""
                what = label((task["pbs_host"], task["store"], ns, group)) if group else ""
                where = f"{task['src_store']} → {PATH.join(p_ for p_ in (task['store'], ns) if p_)}"
                result.setdefault(cid, []).append(f"{what}: {where}" if what else where)
    return result


def lines_by_cluster(now: datetime, running: OwnRunning | None = None) -> dict[int, str]:
    """The start page's line per cluster: the dry run's part and/or what Backup Sentinel really runs."""
    dry = counts_by_cluster(now)
    own = own_counts_by_cluster(now, running)
    return {cid: dashboard_line(dry.get(cid), own.get(cid)) for cid in sorted(set(dry) | set(own))}


def counts_by_cluster(now: datetime) -> dict[int, dict[str, int]]:
    """cluster id → what would run right now, for every cluster in dry run
    (the cluster's own switch or one of the datastores of its diagram): a
    constant number of queries however many clusters there are. Counted like
    the box: the cluster's own decisions plus the datastore duties of its diagram."""
    settings = {s["cluster_id"]: s["mode"] for s in db.list_conductor_clusters()}
    modes = {(d["pbs_host"], d["store"]): d["mode"] for d in db.list_conductor_datastores()}
    topologies = db.list_cluster_topologies()
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}
    running = db.list_running_decisions(now)
    result: dict[int, dict[str, int]] = {}
    for cid in sorted(set(settings) | set(topologies)):
        stores = set(dryrun.topology_stores(topologies.get(cid) or {}, hosts))
        if settings.get(cid) != "dry_run" and not any(modes.get(k) == "dry_run" for k in stores):
            continue
        counts = dict.fromkeys(COUNTED, 0)
        for row in running:
            mine = row["cluster_id"] == cid or (row["cluster_id"] is None and (row["pbs_host"], row["store"]) in stores)
            if mine and dryrun.TASK_KIND.get(row["kind"]) in counts:  # an instant one never runs
                counts[dryrun.TASK_KIND[row["kind"]]] += 1
        result[cid] = counts
    return result
