"""The dry run as the Run tab shows it: `timeline()`'s data turned into what
the template draws (positions in percent, labels, texts) — no markup here, no
logic in the template.

`build(...)` is pure; `load(cluster, now)` reads what it needs (no call to
PVE or PBS) and calls it. The decisions table and the bars of the chart read
the same row objects: a bar of a virtual task carries `row`, the entry of
`decisions` it comes from.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services import job_view, pbs_topology, topology_store
from app.services.backup_status import format_duration
from app.services.conductor import dryrun, observer

BACK = timedelta(hours=24)
AHEAD = timedelta(hours=12)
TICK_HOURS = 3
LATEST_DECISIONS = 30
KINDS = ("backup", "sync", "verify", "gc", "prune")
# Any other kind of PBS task is drawn as "other". Protect / unprotect (a snapshot's flag, set by
# Sentinel only) appear in the legend only when drawn.
KNOWN = (*KINDS, "restore", "protect", "unprotect")
INSTANT = dryrun.INSTANT  # no duration: drawn as a tick at their moment
MAX_BARS = 150  # per row of a lane; beyond that the ones nearest to "now" stay
MAX_JOBS = 100  # real tasks listed in the text alternative
# What a bar needs of its row: its height, the pitch of stacked bars, the room above and below.
BAR_H = 10
PITCH = 14
PAD = 3
MAX_LEVELS = 6
# A bar of a few minutes stays visible (percent of the window; the stroke of the bar adds to it).
MIN_PCT = 0.3
# Reasons the planner gives; a kind started without one gets this sentence instead.
DEFAULT_REASON = {
    kind: f"conductor.reason_kind.{kind}"
    for kind in ("sync", "verify", "gc", "prune", "backup", "protect", "unprotect")
}
COUNTED = ("backup", "sync", "verify", "gc")  # what "runs" right now (a prune has no duration)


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


def _pct(moment: datetime, since: datetime, until: datetime) -> float:
    return max(0.0, min(100.0, (moment - since) / (until - since) * 100))


def _num(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def _clock(moment: datetime, tz: tzinfo, with_date: bool = False) -> str:
    return moment.astimezone(tz).strftime("%d.%m. %H:%M" if with_date else "%H:%M")


def ticks(since: datetime, until: datetime, tz: tzinfo) -> list[dict[str, Any]]:
    """A tick at every third hour of local time inside the window (linear in
    real time: around a clock change two ticks are 2 or 4 hours apart); the
    one at local midnight carries the date."""
    found: dict[datetime, dict[str, Any]] = {}
    day = since.astimezone(tz).date() - timedelta(days=1)
    for offset in range((until - since).days + 4):
        date = day + timedelta(days=offset)
        for hour in range(0, 24, TICK_HOURS):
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


def dashboard_line(counts: Mapping[str, int]) -> str:
    """The start page's line: the headline of the box, behind a short label."""
    sentence = headline(counts)
    # After the colon a sentence goes on in lower case where the language does so
    # (not for the name Sentinel).
    if t("conductor.rt_dash_lower") == "1" and not sentence.startswith("Sentinel"):
        sentence = sentence[:1].lower() + sentence[1:]
    return f"{t('conductor.rt_dash_prefix')} {sentence}"


def reason_text(kind: str, reason: str) -> str:
    """The sentence for a planner reason; a start without one gets the one of its kind."""
    return t(f"conductor.reason.{reason}") if reason else t(DEFAULT_REASON.get(kind, "conductor.reason_kind.backup"))


class _Names:
    """The words of one box: PBS names, guests, lanes."""

    def __init__(self, names: Mapping[str, str]) -> None:
        self.names = names

    def pbs(self, host: str) -> str:
        return self.names.get(host) or self.names.get(host.lower()) or host

    def store(self, host: str, store: str, ns: str = "") -> list[str]:
        return [self.pbs(host), store + (f"/{ns}" if ns else "")]


def _guest(group: str, guest: str | None) -> str:
    if not group:
        return ""
    return f"{guest} ({group})" if guest else group


def _where(bar: Mapping[str, Any], words: _Names) -> list[str]:
    """Where it runs, as the names of its places in reading order."""
    if bar["kind"] == "backup":
        return [bar["node"]] * bool(bar.get("node")) + ["/".join(words.store(bar["host"], bar["store"], bar["ns"]))]
    if bar["kind"] == "sync" and bar.get("src_host"):
        return [
            "/".join(words.store(bar["src_host"], bar["src_store"])),
            "/".join(words.store(bar["host"], bar["store"], bar["ns"])),
        ]
    return ["/".join(words.store(bar["host"], bar["store"], bar["ns"]))]


def _duration(start: datetime, end: datetime) -> str:
    return format_duration(max(0, int((end - start).total_seconds())))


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
    lines = [f"{what}: {guest}" if guest else what, times]
    if d.get("snapshot_time") is not None and not note:  # protect / unprotect: which snapshot (under the reason)
        note = t("conductor.rt_snapshot", time=_clock(d["snapshot_time"], tz, True))
    if where:
        lines.append(" → ".join(where))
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
        "reason": reason,
        "note": note,
        "aborted": aborted,
        "tip": "\n".join(lines),
        "decided_at": d["decided_at"],
    }


def _real_tip(bar: Mapping[str, Any], tz: tzinfo) -> str:
    kind = _kind(bar["kind"])
    what = t(f"conductor.rt_kind_{kind}")
    guest = _guest(bar["group"], bar["guest"])
    lines = [f"{what}: {guest}" if guest else what]
    start, end = bar["start"], bar["end"]
    if end is None:
        lines.append(t("conductor.rt_range_running", start=_clock(start, tz, True)))
    else:
        same_day = end.astimezone(tz).date() == start.astimezone(tz).date()
        if kind in INSTANT and (end - start) < timedelta(minutes=2):
            lines.append(_clock(start, tz, True))
        else:
            lines.append(
                t(
                    "conductor.rt_range",
                    start=_clock(start, tz, True),
                    end=_clock(end, tz, not same_day),
                    duration=_duration(start, end),
                )
            )
    if bar["ok"] is False:
        lines.append(t("conductor.rt_failed"))
    return "\n".join(lines)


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
        ends[level] = max(ends[level], left + float(item["w"]) + 0.15)
        item["y"] = PAD + level * PITCH
    return max(1, len(ends))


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
    return {
        "x": _num(x),
        "w": _num(w),
        "h": BAR_H,
        "cut": _num(min(100.0, x + w)) if aborted else None,
        "cls": " ".join(classes),
        "order": order,
        "tick": kind in INSTANT,
        "kind": kind,
        "virtual": virtual,
    }


def _lane_label(lane: Mapping[str, Any], words: _Names) -> tuple[str, list[str]]:
    if lane["kind"] == "node":
        return lane["label"], [lane["label"]]
    parts = [words.pbs(lane["host"]), lane["store"]]
    return " / ".join(parts), parts


def _ds_lane_ids(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [lane for lane in data["lanes"] if lane["kind"] == "datastore"]


def _notes(data: Mapping[str, Any], info: Info, words: _Names, node_lanes: bool) -> list[dict[str, str]]:
    notes: list[dict[str, str]] = []
    hosts = {lane["host"] for lane in _ds_lane_ids(data)}
    nodes = {lane["label"] for lane in data["lanes"] if lane["kind"] == "node"}
    if info.cluster_mode != "dry_run":
        notes.append({"cls": "info", "text": t("conductor.rt_note_ds_only")})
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
            {"cls": "info", "text": t("conductor.rt_note_not_ready", name=" / ".join([words.pbs(host), store]))}
        )
    return notes


def _real_jobs(
    real: list[Mapping[str, Any]], lane_names: Mapping[str, list[str]], tz: tzinfo
) -> tuple[list[dict[str, Any]], int]:
    """The real tasks as text, newest first, at most MAX_JOBS (and how many more
    there were). A backup seen on its node and on the datastore is listed once."""
    on_datastore: dict[str, list[datetime]] = {}
    for r in real:
        if r["kind"] == "backup" and r["lane"].startswith("ds:"):
            on_datastore.setdefault(r["group"], []).append(r["start"])
    shown = [
        r
        for r in real
        if r["lane"] in lane_names
        and not (
            r["kind"] == "backup"
            and r["lane"].startswith("node:")
            and any(abs((s - r["start"]).total_seconds()) < 600 for s in on_datastore.get(r["group"], ()))
        )
    ]
    shown.sort(key=lambda r: r["start"], reverse=True)
    rows = []
    for r in shown[:MAX_JOBS]:
        kind = _kind(r["kind"])
        result = "running" if r["end"] is None else ("failed" if r["ok"] is False else "ok")
        rows.append(
            {
                "when": _clock(r["start"], tz, True),
                "what": t(f"conductor.rt_kind_{kind}"),
                "guest": r["guest"] or r["group"],
                "group": r["group"] if r["guest"] else "",
                "where": lane_names[r["lane"]],
                "result": t(f"conductor.rt_result_{result}"),
                "failed": result == "failed",
            }
        )
    return rows, max(0, len(shown) - MAX_JOBS)


def build(
    data: Mapping[str, Any],
    info: Info,
    names: Mapping[str, str],
    tz: tzinfo | None = None,
) -> dict[str, Any] | None:
    """The box of the Run tab from `dryrun.timeline()`'s data; None when
    neither the cluster nor one of its datastores is in dry run."""
    tz = tz or ZoneInfo(DEFAULT_TIMEZONE)
    words = _Names(names)
    ds_lanes = _ds_lane_ids(data)
    if info.cluster_mode != "dry_run" and not any(
        info.ds_modes.get((lane["host"], lane["store"])) == "dry_run" for lane in ds_lanes
    ):
        return None
    now, since, until = data["now"], data["since"], data["until"]
    node_lanes = info.cluster_mode == "dry_run"

    decisions = {d["id"]: _decision(d, tz, words) for d in data["decisions"]}
    counts = running_counts(data["decisions"], now)

    lanes = []
    lane_names: dict[str, list[str]] = {}
    used_kinds: set[str] = set()
    order = 0
    for lane in data["lanes"]:
        if lane["kind"] == "node" and not node_lanes:
            continue
        rows = []
        label, parts = _lane_label(lane, words)
        lane_names[lane["id"]] = parts
        for virtual, source in ((False, data["real"]), (True, data["virtual"])):
            bars = []
            for src in source:
                if src["lane"] != lane["id"]:
                    continue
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
                    bar.update(row=None, tip=_real_tip(src, tz))
                used_kinds.add(bar["kind"])
                bars.append(bar)
            more = max(0, len(bars) - MAX_BARS)
            if more:  # keep the bars nearest to now
                centre = float(_num(_pct(now, since, until)))
                bars = sorted(bars, key=lambda b: abs(float(b["x"]) + float(b["w"]) / 2 - centre))[:MAX_BARS]
                bars.sort(key=lambda b: b["order"])
            levels = _place(bars)
            caption = t("conductor.rt_row_virtual" if virtual else "conductor.rt_row_real")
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
        lanes.append(
            {
                "id": lane["id"],
                "kind": lane["kind"],
                "label": label,
                "parts": parts,
                "slow": lane["kind"] == "datastore" and key in set(info.slow),
                "ds_off": lane["kind"] == "datastore" and info.ds_modes.get(key, "off") != "dry_run",
                "rows": rows,
            }
        )

    notes = _notes(data, info, words, node_lanes)
    if not decisions:
        notes.insert(0, {"cls": "info", "text": t("conductor.rt_empty_new")})
    table = sorted(decisions.values(), key=lambda r: (r["decided_at"], r["id"]), reverse=True)[:LATEST_DECISIONS]
    legend_kinds = [k for k in (*KNOWN, "other") if k in KINDS or k in used_kinds]
    jobs, jobs_more = _real_jobs(data["real"], lane_names, tz)
    return {
        "headline": headline(counts),
        "since": t("conductor.rt_since", time=_clock(info.since, tz, True)) if info.since else "",
        "counts": counts,
        "notes": notes,
        "ticks": ticks(since, until, tz),
        "now": {"x": _num(_pct(now, since, until)), "label": t("conductor.rt_now_label")},
        "lanes": lanes,
        "legend": [{"kind": k, "label": t(f"conductor.rt_kind_{k}")} for k in legend_kinds],
        "decisions": table,
        "has_bars": bool(used_kinds),
        "jobs": jobs,
        "jobs_more": t("conductor.rt_jobs_more", count=jobs_more) if jobs_more else "",
        "jobs_title": t("conductor.rt_jobs_title"),
        "span": t(
            "conductor.rt_span", back=int(BACK.total_seconds() // 3600), ahead=int(AHEAD.total_seconds() // 3600)
        ),
    }


def dry_run_on(cluster_id: int, topology: Mapping[str, Any], connections: list[Mapping[str, Any]]) -> bool:
    """Whether the cluster or one of the datastores of its diagram is in dry run
    (two small queries; the cluster page asks this before it offers the box)."""
    if db.get_conductor_cluster(cluster_id)["mode"] == "dry_run":
        return True
    stores = set(dryrun.topology_stores(topology, {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}))
    return any(d["mode"] == "dry_run" and (d["pbs_host"], d["store"]) in stores for d in db.list_conductor_datastores())


def load(cluster: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """The box for one cluster (None when no dry run is on): the timeline of
    the last 24 and the next 12 hours plus the switches. Reads the database
    and what the last observations found unreadable — no call to PVE or PBS."""
    now = now or datetime.now(UTC)
    cid = cluster["id"]
    settings = db.get_conductor_cluster(cid)
    datastores = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    connections = db.list_pbs_connections()
    topology = topology_store.load(cid)
    data = dryrun.timeline(cid, now - BACK, now + AHEAD, now, connections, topology)
    keys = {(lane["host"], lane["store"]) for lane in data["lanes"] if lane["kind"] == "datastore"}
    shown = {k: d for k, d in datastores.items() if k in keys}
    if settings["mode"] != "dry_run" and not any(d["mode"] == "dry_run" for d in shown.values()):
        return None
    since_marks = [d["dry_run_since"] for d in shown.values() if d["mode"] == "dry_run" and d.get("dry_run_since")]
    if settings["mode"] == "dry_run" and settings.get("dry_run_since"):
        since_marks.append(settings["dry_run_since"])
    # Switches set before the stamp existed: the first decision on record.
    first = min((d["decided_at"] for d in data["decisions"]), default=None)
    info = Info(
        cluster_id=cid,
        cluster_mode=settings["mode"],
        ds_modes={k: d["mode"] for k, d in shown.items()},
        slow={k for k, d in shown.items() if d["slow"]},
        since=min(since_marks) if since_marks else first,
        unreadable=observer.unreadable(),
        not_ready=observer.verify_not_ready(),
    )
    return build(data, info, pbs_topology.display_names(connections))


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
