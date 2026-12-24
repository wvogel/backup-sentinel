"""Running garbage collections and verifications, as the pages show them:
which kinds run on a PBS and on each datastore, how far, and the tooltip.
Built from the cached state only (`pbs_activity.tasks`): no PBS is asked here.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.i18n import t
from app.services import pbs_activity
from app.services.backup_status import format_duration
from app.services.conductor.estimates import LATER_SNAPSHOT_S  # what each further snapshot of a group takes
from app.services.human_format import format_count, format_rate, format_size, format_size_about
from app.web.common import APP_TIMEZONE, templates

# Below this the share done says too little to extrapolate from.
_ETA_MIN_PERCENT = 3.0
_ETA_MIN_SECONDS = 120


def _when(moment: datetime, now: datetime) -> str:
    """Time of day; with the date when it is not today."""
    local, today = moment.astimezone(APP_TIMEZONE), now.astimezone(APP_TIMEZONE).date()
    return local.strftime("%H:%M" if local.date() == today else "%d.%m. %H:%M")


Namer = Callable[[str, str, str], str | None]  # (store, namespace, group) -> the guest's name


def _levels(parts: list[str]) -> str:
    """The namespace of path parts before a group. PBS writes it as `ns/<name>` per level in a worker id (seen
    live: "ns/site/vm/109/6B11AB8F") and plain in its logs: the markers are no part of the name."""
    marked = len(parts) % 2 == 0 and all(parts[i] == "ns" for i in range(0, len(parts), 2))
    return "/".join(parts[1::2] if marked else parts)


def _split(path: str) -> tuple[str, str, list[str]] | None:
    """(namespace, group, rest) of a PBS task's "[namespace/]vm/100[/time]"; None without a group."""
    parts = [p for p in str(path).split("/") if p]
    at = next((i for i, p in enumerate(parts[:-1]) if p in ("vm", "ct", "host")), None)
    if at is None:
        return None
    return _levels(parts[:at]), "/".join(parts[at : at + 2]), parts[at + 2 :]


def _namespace(path: str) -> tuple[str, bool]:
    """(namespace, whether a group is named) of a task's target; a path of namespaces only names no group."""
    found = _split(path)
    if found is not None:
        return found[0], True
    return _levels([p for p in str(path).split("/") if p]), False


def _snapshot(text: str) -> str:
    """A snapshot as PBS names it in a worker id (its time as 8 hex digits) -> the local date and time."""
    try:
        if len(text) != 8:
            raise ValueError
        return datetime.fromtimestamp(int(text, 16), UTC).astimezone(APP_TIMEZONE).strftime("%d.%m. %H:%M")
    except ValueError, OverflowError, OSError:
        return text


def _guest_path(path: str, store: str, name: Namer | None) -> str:
    """ "[ns/x/]vm/100[/time]" of a PBS task as "[x | ]NAME vm/100[ · time]": a group never without its guest's
    name where it is known (by its place on this PBS, never by the bare vmid)."""
    found = _split(path)
    if found is None:
        return path
    ns, group, rest = found
    guest = name(store, ns, group) if name is not None else None
    text = " · ".join([f"{guest} {group}" if guest else group, *(_snapshot(r) for r in rest)])
    return f"{ns} | {text}" if ns else text


TASK_MARK, TASK_SPLIT = "§§ ", " ‖ "


def _what(task: dict[str, Any], name: Namer | None = None) -> str:
    if task["kind"] == "gc":
        return t("activity.gc")
    if task["worker_type"] == "verificationjob":
        return t("activity.verify_job", job=task["target"])
    if not task["target"]:
        return t("activity.verify")
    return t("activity.verify_target", target=_guest_path(task["target"], task["store"], name))


def verify_eta(started: datetime | None, percent: float | None, now: datetime) -> datetime | None:
    """When a verification would end at the pace so far. Rough by nature:
    PBS counts groups, not data, and skips snapshots verified recently."""
    if started is None or percent is None or not _ETA_MIN_PERCENT <= percent < 100:
        return None
    elapsed = (now - started).total_seconds()
    if elapsed < _ETA_MIN_SECONDS:
        return None
    return started + timedelta(seconds=elapsed * 100 / percent)


def verify_volumes(
    progress: dict[str, Any], now: datetime, started: datetime | None = None, guess_end: datetime | None = None
) -> dict[str, Any] | None:
    """The snapshot a running verify reads, volume by volume (what its log says, `pbs.verify_volumes`, with
    the archive sizes PBS lists for the snapshot): {"volumes": [{"name", "state" ("done"/"running"/"open"),
    "size", "data", "bytes", "percent", "seconds", "rate", "read_rate", "errors", "started"}], "done", "count",
    "bytes_done", "bytes_total" (None while a size is unknown), "percent", "rate" (bytes/s of the archives, the
    last one through), "read_rate" (as read from the datastore), "errors", "eta", "bound"}. None when the log
    names no volume.
    Two figures per volume: "size" is the archive's (the disk as the guest sees it), "data" what the PBS
    really reads of it - measured for a volume that is through, the figure of the group's last verify
    (`progress["data"]`) for one that is not, None where no verify of it is known. "bytes" is what the
    counting goes by: the data, else the size. Where a volume ahead has no data figure the whole is "bound":
    share and end are then the most it can take (seen live: a 15 TiB disk "until 11:47" that held far less).
    The running volume's share is its time times the pace of the last one through: an estimate, never 100.
    While no volume is through the log gives no pace: then the pace is the one the estimate made at the
    start stands for (`started` to `guess_end` for the snapshot's size; "guessed" True), as long as that
    end is still ahead; else nothing is said about the share (percent None), never a false 0 %."""
    logged = list(progress.get("volumes") or [])
    if not logged:
        return None
    sizes = {str(k): int(v) for k, v in (progress.get("sizes") or {}).items() if v}
    through = [v for v in logged if v.get("ended") is not None]
    last = through[-1] if through else None
    rate = float(last["rate"]) if last and last.get("rate") else None
    read_rate = float(last["read_rate"]) if last and last.get("read_rate") else None
    guessed = False
    if rate is None and progress.get("prior_rate"):  # measured on the snapshot this task read before
        rate, read_rate = float(progress["prior_rate"]), float(progress.get("prior_read_rate") or 0) or None
    if rate is None and started is not None and guess_end is not None and guess_end > now and sizes:
        span = (guess_end - started).total_seconds()
        if span > 0 and all(v["name"] in sizes for v in logged):
            rate, guessed = sum(sizes.values()) / span, True
    # What the group's last verify read per volume (its first snapshot, read whole): the data a volume holds.
    # It says nothing about a later snapshot of this task, of which only what is new is read.
    held = {} if progress.get("history") else {str(k): int(v) for k, v in (progress.get("data") or {}).items() if v}

    def ahead(name: str) -> dict[str, Any]:
        """A volume not through: "size" (the archive's), "data" (what it held at the last verify, None: not
        known), "bytes" (what is counted as to be read: the data, else the whole size - then "bound": the
        most it can be, since PBS reads the empty space of a disk as one chunk)."""
        size, data = sizes.get(name), held.get(name)
        if data and size:
            data = min(data, size)
        return {"name": name, "size": size, "data": data, "bytes": data or size, "bound": not data}

    volumes: list[dict[str, Any]] = []
    for v in logged:
        if v.get("ended") is not None:
            size = sizes.get(v["name"])
            volumes.append(
                {**v, "state": "done", "size": size, "data": v.get("bytes"), "bytes": v.get("bytes") or size}
                | {"percent": 100}
            )
            continue
        row = ahead(v["name"])
        size, got = row["bytes"], None
        if size and rate and v.get("started") is not None:
            got = min(int(size * 0.99), int(max(0.0, (now - v["started"]).total_seconds()) * rate))
        volumes.append(
            row
            | {"state": "running", "started": v.get("started"), "got": got}
            | {"percent": int(got * 100 / size) if got is not None and size else None}
        )
    seen = {v["name"] for v in logged}
    for name in sorted(set(sizes) - seen, reverse=True):  # PBS reads them in falling order of their names
        volumes.append(ahead(name) | {"state": "open", "percent": 0})
    known = bool(sizes) and all(v.get("bytes") for v in volumes)
    total = sum(int(v["bytes"]) for v in volumes) if known else None
    done_bytes = sum(int(v.get("bytes") or 0) for v in volumes if v["state"] == "done")
    done_bytes += sum(int(v.get("got") or 0) for v in volumes if v["state"] == "running")
    eta = None
    if total and rate and done_bytes < total:
        eta = now + timedelta(seconds=(total - done_bytes) / rate)
    return {
        "volumes": volumes,
        "done": len(through),
        "count": len(volumes) if sizes else None,
        "bytes_done": done_bytes,
        "bytes_total": total,
        "percent": int(done_bytes * 100 / total) if total and rate else None,
        "guessed": guessed,
        "bound": any(v.get("bound") for v in volumes if v["state"] != "done"),
        "rate": rate,
        "read_rate": read_rate,
        "errors": sum(int(v.get("errors") or 0) for v in through),
        "eta": eta,
    }


def _volume(name: str) -> str:
    """ "drive-scsi0.img.fidx" as "scsi0"; a container's "root.pxar.didx" as "root"."""
    short = name.removesuffix(".fidx").removesuffix(".didx").removesuffix(".img").removesuffix(".pxar")
    return short.removeprefix("drive-") or name


def _took(seconds: float) -> str:
    """How long a volume or a snapshot took, as PBS measured it: seconds below a minute ("42 s", "< 1 s"),
    else as everywhere (`format_duration`, whose shortest is "1 min" - a volume read in a second is not one)."""
    if seconds < 1:
        return "< 1 s"
    return f"{int(seconds)} s" if seconds < 59.5 else format_duration(round(seconds))


def _rate(value: float) -> str:
    return format_rate(int(value))


def verify_volume_lines(
    progress: dict[str, Any],
    now: datetime,
    started: datetime | None = None,
    guess_end: datetime | None = None,
    snapshot_line: bool = False,
    counted: bool = False,
) -> list[str]:
    """The lines of a running verify for a tooltip, from what its log says. One snapshot: the whole first,
    then one line per volume with a meter ("⟦42 run⟧", drawn as a bar by static/js/common.js) under a
    section line ("§ …"). A group with several snapshots: see `_group_lines`. Empty when the log names no
    volume. `snapshot_line`: say the snapshot's date, where the line above these does not name it."""
    view = verify_volumes(progress, now, started, guess_end)
    if view is None:
        return []
    if progress.get("unit") == "snapshots" and int(progress.get("total") or 0) > 1:
        lines = _group_lines(progress, now, started, guess_end, counted)
        if not progress.get("history"):  # the first snapshot is read whole: its volumes say how far it is
            lines += _volume_rows(view, now)
        return lines
    lines = []
    about = any(x["state"] == "running" for x in view["volumes"])  # the running volume's part is estimated
    if snapshot_line and progress.get("snapshot_time"):  # where the line above does not name the snapshot
        at = datetime.fromtimestamp(int(progress["snapshot_time"]), UTC)
        said = at.astimezone(APP_TIMEZONE).strftime("%d.%m.%Y %H:%M")
        lines.append(t("activity.vv_snapshot", when=said))
    label = t("activity.vv_whole")
    if view["bytes_total"] and view["percent"] is None:  # no volume through, no estimate: no share is known
        lines.append(f"{label}: " + t("activity.vv_total_unknown", total=format_size(view["bytes_total"])))
    elif view["bytes_total"] and view["bound"] and not view["guessed"]:  # the rest counted at its full size
        said = t(
            "activity.vv_total_bound",
            done=format_size(view["bytes_done"]),
            total=format_size(view["bytes_total"]),
        )
        lines.append(f"{label}: {said}")
    elif view["bytes_total"]:
        said = t(
            "activity.vv_total_about" if about else "activity.vv_total",
            pct=view["percent"],
            done=(format_size_about if view["guessed"] else format_size)(view["bytes_done"]),
            total=format_size(view["bytes_total"]),
        )
        lines.append(f"{label}: {said}")
    if view["rate"] and view["guessed"]:
        lines.append(t("activity.vv_rate_guess", rate=_rate(view["rate"])))
    elif view["rate"]:
        lines.append(t("activity.vv_rate", rate=_rate(view["rate"]), read=_rate(view["read_rate"] or 0)))
    measured = progress.get("measured") or {}
    if measured.get("read"):  # of the datastore's own disk: every reader on it, measured by the PBS
        lines.append(t("activity.vv_measured_read", rate=_rate(measured["read"])))
    lines.append(t("activity.vv_errors", count=view["errors"]) if view["errors"] else t("activity.vv_no_errors"))
    if view["eta"] is not None:
        key = "activity.vv_eta_guess" if view["guessed"] else _eta_key(view)
        lines.append(t(key, when=_when(view["eta"], now)))
    return lines + _volume_rows(view, now)


def verify_done_lines(result: dict[str, Any] | None, data: dict[str, Any] | None = None) -> list[str]:
    """The lines of an ENDED verify for a tooltip, as far as what was kept says them - the same rows a running
    one shows: the snapshot, the whole (size and data), the pace, the errors, then one row per volume. From
    `result` (`pbs.verify_result` with "sizes"); without it from `data` alone ({archive: bytes}, kept by
    earlier versions: the data per volume, no time or pace). Empty when neither names a volume."""
    result = result or {}
    volumes = [dict(v) for v in result.get("volumes") or []]
    if not volumes and data:
        volumes = [{"name": str(k), "bytes": int(v)} for k, v in sorted(data.items(), reverse=True) if v]
    if not volumes:
        return []
    sizes = {str(k): int(v) for k, v in (result.get("sizes") or {}).items() if v}
    lines = []
    if result.get("snapshot_time"):
        at = datetime.fromtimestamp(int(result["snapshot_time"]), UTC)
        lines.append(t("activity.vv_snapshot", when=at.astimezone(APP_TIMEZONE).strftime("%d.%m.%Y %H:%M")))
    held = sum(int(v.get("bytes") or 0) for v in volumes)
    errors = sum(int(v.get("errors") or 0) for v in volumes)
    whole = sum(sizes.get(v["name"], 0) for v in volumes) if all(v["name"] in sizes for v in volumes) else None
    said = f"{format_size(whole) if whole else '?'} · {format_size(held)}"
    lines.append(f"{t('activity.vv_whole')}: ⟦100 {'bad' if errors else 'ok'}⟧ {said}")
    seconds = sum(float(v.get("seconds") or 0) for v in volumes)
    if seconds > 0:
        read = sum(int(v.get("read_bytes") or 0) for v in volumes)
        lines.append(t("activity.vv_rate", rate=_rate(held / seconds), read=_rate(read / seconds)))
    if "errors" in volumes[0]:
        lines.append(t("activity.vv_errors", count=errors) if errors else t("activity.vv_no_errors"))
    more = result.get("more") or {}
    if count := int(more.get("count") or 0):
        key = "activity.vv_done_more_one" if count == 1 else "activity.vv_done_more"
        lines.append(t(key, count=count, size=format_size(int(more.get("read_bytes") or 0))))
    lines.append(t("activity.vv_count", done=len(volumes), total=len(volumes)))
    lines.append(t("activity.vv_cols"))
    for v in volumes:
        size = format_size(sizes[v["name"]]) if v["name"] in sizes else "?"
        tail = f"{size} · {format_size(int(v['bytes']))}"
        if v.get("seconds") is not None:
            tail += f" · {_took(float(v['seconds']))} · {_rate(v.get('rate') or 0)}"
        if v.get("errors"):
            tail += " · " + t("activity.vv_errors_short", count=v["errors"])
        lines.append(f"{_volume(v['name'])}: ⟦100 {'bad' if v.get('errors') else 'ok'}⟧ {tail}")
    return lines


def _eta_key(view: dict[str, Any] | None) -> str:
    """The end's wording: "at the latest" where a volume ahead is counted at its full size."""
    return "activity.vv_eta_bound" if view and view["bound"] and not view["guessed"] else "activity.vv_eta"


def _volume_rows(view: dict[str, Any], now: datetime) -> list[str]:
    """The section of a snapshot's volumes: its head and one row each; nothing for a single volume."""
    lines: list[str] = []
    count = view["count"]
    if count == 1:  # one volume is the whole: its row would repeat the line above
        return lines
    lines.append(
        t("activity.vv_count", done=view["done"], total=count)
        if count
        else t("activity.vv_count_open", done=view["done"])
    )
    lines.append(t("activity.vv_cols"))  # two figures per row: the disk's size, and the data read of it
    for v in view["volumes"]:
        size = format_size(int(v["size"])) if v.get("size") else "?"
        # a figure of the last verify is "about": the volume may have grown since
        held = ("" if v["state"] == "done" else "≈ ") + format_size(int(v["data"])) if v.get("data") else "?"
        head = f"{size} · {held}"  # size and data first, in every row: one column each
        if v["state"] == "done":
            took = _took(float(v.get("seconds") or 0))
            tail = f"{head} · {took} · {_rate(v['rate'])}"
            if v.get("errors"):
                tail += " · " + t("activity.vv_errors_short", count=v["errors"])
            lines.append(f"{_volume(v['name'])}: ⟦100 {'bad' if v.get('errors') else 'ok'}⟧ {tail}")
        elif v["state"] == "running":
            since = t("activity.vv_since", when=_when(v["started"], now)) if v.get("started") else ""
            pct = v["percent"]
            paced = bool(view["rate"] and v.get("bytes") and v.get("got") is not None and not view["guessed"])
            if paced and v["bound"]:
                # No figure of its data: what was read so far is known, how much is left is not. The share
                # of its size would be a share of mostly empty space; the end by its size is the latest one.
                end = now + timedelta(seconds=(int(v["bytes"]) - int(v["got"])) / view["rate"])
                tail = t("activity.vv_got", size=format_size(int(v["got"])))
                tail += " · " + t("activity.vv_until_latest", when=_when(end, now))
                lines.append(f"{_volume(v['name'])}: ⟦? run⟧ {head} · {tail}")
                continue
            said = f" · ≈ {pct} %" if pct is not None else ""
            meter = f"⟦{pct} run⟧" if pct is not None else "⟦? run⟧"
            tail = f" · {since}" if since else ""
            if paced:
                end = now + timedelta(seconds=(int(v["bytes"]) - int(v["got"])) / view["rate"])
                tail = " · " + t("activity.vv_until", when=_when(end, now))  # its end says more than its start
            lines.append(f"{_volume(v['name'])}: {meter} {head}{said}{tail}")
        else:
            tail = t("activity.vv_open")
            if view["rate"] and v.get("bytes") and not view["guessed"]:
                # counted at its full size: the most it takes
                tail += (" · ≤ " if v["bound"] else " · ≈ ") + format_duration(int(int(v["bytes"]) / view["rate"]))
            lines.append(f"{_volume(v['name'])}: ⟦0⟧ {head} · {tail}")
    return lines


_GROUP_ROWS = 5


def _counted(key: str, count: int) -> str:
    """The text `key` for `count` things, its "_one" form for a single one."""
    return t(f"{key}_one" if count == 1 else key, count=count)


_stored: dict[str, int] = {}  # UPID -> the snapshots an own verify checks; it never changes once stored


def _stored_snapshots(upid: Any) -> int | None:
    """What was counted when the task was started (`conductor_tasks.est_snapshots`), read once per task."""
    if not upid:
        return None
    upid = str(upid)
    if upid not in _stored:
        from app import db

        count = db.own_task_snapshots(upid)
        if not count:
            return None
        if len(_stored) > 500:
            _stored.clear()
        _stored[upid] = count
    return _stored[upid]


def settle_group(task: dict[str, Any], host: str | None, state: Any = None) -> None:
    """Note in a running group verify's progress what it REALLY checks (`progress["checked"]`: {"done",
    "total", "skipped"}). PBS counts every snapshot of the group, takes the newest first and skips the ones
    verified recently in no time at the very end (seen 2026-12-21: 5 of 31 read in 15 min, 26 skipped in one
    second) - so its own share stays near zero and then jumps. What is still ahead is known before: the
    group's finished snapshots older than the one being read that are not verified on this datastore, or whose
    verification is older than the datastore's recheck days. Nothing is noted where that cannot be told."""
    progress = task.get("progress") or {}
    try:
        split = _split(task.get("target") or "")
        if task.get("kind") != "verify" or split is None:
            return
        # A group's task is a group from its first second: PBS logs no share until the first snapshot - read
        # whole, hours for a large guest - is through, and until then the card must not look like one snapshot.
        if not split[2] and progress.get("percent") is None and int(progress.get("group_total") or 0) > 1:
            progress |= {"unit": "snapshots", "done": 0, "total": int(progress["group_total"]), "percent": 0.0}
        if progress.get("unit") != "snapshots":
            return
        if stored := _stored_snapshots(task.get("upid")):  # counted once, when Backup Sentinel started the task
            # The ones through: the log's, while it is read from its first line; in a long log PBS's own
            # counter, which is the same until the skipped ones are passed over at the end.
            through = len(progress.get("history") or [])
            done = through if progress.get("group_total") else max(through, int(progress.get("done") or 0))
            place = (host or "", str(task["store"]))
            if took := _later_seconds(progress):
                from statistics import median

                _later_seen[place] = median(took)
            progress["checked"] = {
                "done": min(done, stored),
                "total": stored,
                "skipped": max(0, int(progress.get("total") or 0) - stored),
                "each": _later_seen.get(place),
            }
            return
        if not progress.get("snapshot_time") or host is None:  # not ours, or started before that was stored
            return
        if state is None:
            from app.services.conductor import engine

            state = engine.last_state()
        if state is None:
            return
        ns, group, _rest = split
        snaps = state.snaps.get((host, task["store"], ns, group))
        if not snaps:
            return
        at = datetime.fromtimestamp(int(progress["snapshot_time"]), UTC)
        recheck = next((d.verify_recheck_days for d in state.datastores if d.key == (host, task["store"])), None)
        began = task.get("started") or datetime.now(UTC)

        def open_(snap: Any) -> bool:
            if snap.ended is None or snap.time >= at:
                return False
            if snap.verified is None:
                return True
            return recheck is not None and (began - snap.verified) // timedelta(days=1) > recheck

        done = len(progress.get("history") or [])
        total = done + 1 + sum(1 for snap in snaps if open_(snap))
        place = (host, str(task["store"]))
        if took := _later_seconds(progress):  # what a later snapshot costs here: remembered for the next task
            from statistics import median

            _later_seen[place] = median(took)
        progress["checked"] = {
            "done": done,
            "total": total,
            "skipped": max(0, int(progress.get("total") or 0) - total),
            "each": _later_seen.get(place),
        }
    except Exception:  # the display never fails for a count
        return


_later_seen: dict[tuple[str, str], float] = {}


def _later_seconds(progress: dict[str, Any]) -> list[float]:
    """What the snapshots after the first took in this task (the first is read whole and says nothing here)."""
    return [float(h["seconds"]) for h in (progress.get("history") or [])[1:] if h.get("seconds")]


def group_eta(
    progress: dict[str, Any], now: datetime, started: datetime | None = None, guess_end: datetime | None = None
) -> datetime | None:
    """When a group's verify ends: the first snapshot by its volumes, each later one - the one being read and
    the ones really still ahead - at what the later ones of this task took (their median), else at what the
    datastore's last tasks showed, else LATER_SNAPSHOT_S. None while the first is read and its end not known."""
    from statistics import median

    checked = progress["checked"]
    ahead = max(0, checked["total"] - checked["done"] - 1)
    took = _later_seconds(progress)
    each = median(took) if took else float(checked.get("each") or LATER_SNAPSHOT_S)
    if not progress.get("history"):  # the first one: read whole
        view = verify_volumes(progress, now, started, guess_end)
        if view is None or view.get("eta") is None:
            return None
        if view["guessed"]:  # no volume through yet: the estimate made at the start, the later ones in it
            return guess_end
        return view["eta"] + timedelta(seconds=ahead * each)
    began = next((v.get("started") for v in progress.get("volumes") or [] if v.get("started")), None)
    spent = max(0.0, (now - began).total_seconds()) if began else 0.0
    return now + timedelta(seconds=max(0.0, each - spent) + ahead * each)


def _group_lines(
    progress: dict[str, Any],
    now: datetime,
    started: datetime | None,
    guess_end: datetime | None = None,
    counted: bool = False,
) -> list[str]:
    """A verify of a group with several snapshots (`counted`: the line above already says "3 of 4"). The whole is what the task really checks (`settle_group`:
    PBS skips the snapshots verified recently, and counts them all the same), else the group's snapshots as
    PBS counts them. PBS reads a chunk once per task: only the first snapshot is read in full, every later one
    costs what is new in it - so a snapshot's size says nothing about how long it takes, and no share of it is
    guessed. The rows, in the order PBS takes them: the last ones through with what was really read, the
    snapshot being read, and how many are still ahead."""
    checked = progress.get("checked")
    done, total = int(progress.get("done") or 0), int(progress["total"])
    history = list(progress.get("history") or [])
    if checked:
        done, total = int(checked["done"]), int(checked["total"])
    if counted:  # the counter stands in the task's head
        lines = [t("activity.vv_total_pct", pct=done * 100 // total)]
    else:
        lines = [t("activity.vv_total_snapshots", pct=done * 100 // total, done=done, total=total)]
    if checked and checked["skipped"]:
        lines.append(_counted("activity.vv_skipped", checked["skipped"]))
    if history and history[-1]["seconds"] > 0:
        lines.append(t("activity.vv_rate_read", rate=_rate(history[-1]["read_bytes"] / history[-1]["seconds"])))
    errors = sum(int(h["errors"]) for h in history)
    lines.append(t("activity.vv_errors", count=errors) if errors else t("activity.vv_no_errors"))
    end = group_eta(progress, now, started, guess_end) if checked else verify_eta(started, progress.get("percent"), now)
    if end is not None:
        # the first snapshot is read whole: its end goes by its volumes, and is the latest one where a volume
        # ahead is counted at its full size
        first = verify_volumes(progress, now, started, guess_end) if checked and not history else None
        lines.append(t(_eta_key(first), when=_when(end, now)))
    lines.append(t("activity.vv_snapshots"))

    def day(epoch: int) -> tuple[str, str]:
        local = datetime.fromtimestamp(int(epoch), UTC).astimezone(APP_TIMEZONE)
        return local.strftime("%d.%m."), local.strftime("%H:%M")

    shown = history[-_GROUP_ROWS:]
    if done > len(shown):  # the ones before: through, without a row each
        lines.append(_counted("activity.vv_before", done - len(shown)))
    for h in shown:
        date, clock = day(h["snapshot_time"])
        tail = t("activity.vv_read", size=format_size(h["read_bytes"]), took=_took(float(h["seconds"])))
        if h["errors"]:
            tail += " · " + t("activity.vv_errors_short", count=h["errors"])
        lines.append(f"{date}: ⟦100 {'bad' if h['errors'] else 'ok'}⟧ {clock} · {tail}")
    if progress.get("snapshot_time"):
        date, clock = day(progress["snapshot_time"])
        began = next((v.get("started") for v in progress.get("volumes") or [] if v.get("started")), None)
        since = " · " + t("activity.vv_since", when=_when(began, now)) if began else ""
        lines.append(f"{date}: ⟦? run⟧ {clock} · {t('activity.vv_reading')}{since}")
    if total > done + 1:
        lines.append(_counted("activity.vv_ahead", total - done - 1))
    return lines


def _percent(progress: dict[str, Any]) -> int | None:
    """Whole and cut off, not rounded: 100 only when it is done."""
    return int(progress["percent"]) if progress.get("percent") is not None else None


def _host_of(pbs_id: int | None) -> str | None:
    """The PBS's host as the conductor's state names it; None where that is not known."""
    try:
        from app.services.conductor import proposal_store

        return proposal_store.pbs_hosts().get(pbs_id)
    except Exception:
        return None


Guess = Callable[[dict[str, Any]], datetime | None]  # a running task -> when it is guessed to end


def _guesser(pbs_id: int) -> Guess:
    """When a running verify of a group (or of one snapshot) is guessed to end, by size: what it reads times the
    datastore's pace (`estimates`), from the last tick's state. None where that is not known."""
    found: dict[str, Any] = {}

    def guess(task: dict[str, Any]) -> datetime | None:
        try:
            from app.services.conductor import engine, estimates, proposal_store

            split = _split(task.get("target") or "")
            if task["kind"] != "verify" or split is None or not task.get("started"):
                return None
            if not found:
                found["state"] = engine.last_state()  # stays while a tick observes
                found["host"] = proposal_store.pbs_hosts().get(pbs_id)
            state, host = found["state"], found["host"]
            if state is None or host is None:
                return None
            ns, group, rest = split
            key = (host, task["store"], ns, group)
            if rest and len(rest[0]) == 8:  # one snapshot, its time as PBS writes it in a worker id
                at = datetime.fromtimestamp(int(rest[0], 16), UTC)
                size = estimates.snapshot_bytes(state.snaps.get(key, ()), at)
            else:
                size = state.verify_est_bytes.get(key)
            rate = estimates.verify_rate(state.verify_rate, (host, task["store"]))
            seconds = estimates.verify_seconds(size, rate)
            return task["started"] + timedelta(seconds=seconds) if seconds else None
        except Exception:  # a guess never takes the tooltip down
            return None

    return guess


def task_lines(
    task: dict[str, Any], now: datetime, with_store: bool, name: Namer | None = None, guess: Guess | None = None
) -> list[str]:
    """A running task's tooltip lines: what it is and since when, then what is known of its progress."""
    return [_task_head(task, now, with_store, name), *_task_body(task, now, name, guess)]


def _task_head(task: dict[str, Any], now: datetime, with_store: bool, name: Namer | None = None) -> str:
    # "§§ what ‖ since when": the headline of the task's block in the tooltip (static/js/common.js) - the
    # lines under it are this task's details, so it must not read as one more thin line among them.
    head = TASK_MARK + _what(task, name) + (f" · {task['store']}" if with_store else "")
    # at the right: how far by PBS's own count ("3 of 4 snapshots"), then since when
    note = [_count(task)] if _count(task) else []
    if started := task.get("started"):
        duration = format_duration(max(0, int((now - started).total_seconds())))
        note.append(t("activity.since", when=_when(started, now), duration=duration))
    return head + (TASK_SPLIT + " · ".join(note) if note else "")


def _count(task: dict[str, Any]) -> str:
    """A verify's counter as PBS counts it: the snapshots it really checks (`settle_group`), else the groups
    or snapshots of its log. Empty where the log names no whole."""
    progress = task.get("progress") or {}
    if task["kind"] != "verify":
        return ""
    if checked := progress.get("checked"):
        return t("activity.count_snapshots", done=int(checked["done"]), total=int(checked["total"]))
    if not progress.get("total"):
        return ""
    key = "activity.count_snapshots" if progress.get("unit") == "snapshots" else "activity.count_groups"
    return t(key, done=progress.get("done") or 0, total=progress["total"])


def _task_body(task: dict[str, Any], now: datetime, name: Namer | None = None, guess: Guess | None = None) -> list[str]:
    """The lines under a task's head; the same whether the head names the datastore or not."""
    progress, started = task.get("progress") or {}, task.get("started")
    details = []
    percent = _percent(progress)
    if task["kind"] == "verify":
        if percent is not None:
            details.append(t("activity.verify_groups", pct=percent))
        if progress.get("group"):
            details.append(t("activity.current", group=_guest_path(progress["group"], task["store"], name)))
        guess_end = guess(task) if guess is not None else None
        volumes = verify_volume_lines(progress, now, started, guess_end, counted=True)
        eta = verify_eta(started, progress.get("percent"), now)
        if volumes:
            return volumes
        if eta:
            details.append(t("activity.vv_eta", when=_when(eta, now)))
        elif (end := guess_end) is not None:  # no pace in the log yet: by size
            details.append(
                t("activity.eta_guess_late" if end <= now else "activity.vv_eta_guess", when=_when(end, now))
            )
    else:
        if progress.get("phase") in (1, 2, 3):
            details.append(t(f"activity.gc_step_{progress['phase']}"))
        if percent is not None and "total" in progress:
            marked = {"done": format_count(progress["done"]), "total": format_count(progress["total"])}
            details.append(t("activity.gc_state_marked", pct=percent, **marked))
        elif percent is not None:
            details.append(t("activity.gc_state", pct=percent))
        eta = pbs_activity.gc_eta(task)
        if eta:
            details.append(t("activity.vv_eta", when=_when(eta, now)))
    if task.get("last_seconds"):
        details.append(t("activity.last_duration", duration=format_duration(task["last_seconds"])))
    return details  # pairs "Key: value": the tooltip sets keys and values in two columns


def _namer(pbs_id: int) -> Namer:
    """The guest of a group on this PBS, from the last tick (read only when a line names a group)."""
    found: dict[str, Any] = {}

    def name(store: str, ns: str, group: str) -> str | None:
        try:
            if not found:
                from app.services.conductor import guest_names, proposal_store

                found["host"] = proposal_store.pbs_hosts().get(pbs_id)
                found["name"] = guest_names.by_place()
            return found["name"]((found["host"], store, ns, group)) if found["host"] else None
        except Exception:
            return None

    return name


def cluster_places(cluster_id: int, state: Any = None, others: bool = False) -> set[tuple[str, str, str]] | None:
    """(pbs_host, store, namespace) of every place the cluster's guests back up to or are copied to, from the
    last tick; None when that is not known (then nothing is left out). `others`: the places of every OTHER
    cluster instead."""
    if state is None:
        from app.services.conductor import engine

        state = engine.last_state()  # stays while a tick observes: nothing foreign slips in meanwhile
    if state is None:
        return None
    places = set()
    for g in (*getattr(state, "guests", ()), *getattr(state, "copies", ())):
        if (g.cluster_id == cluster_id) != others:
            places |= {(k[0], k[1], k[2] or "") for k in (g.target, g.offsite) if k is not None}
    return places


def concerns(
    task: dict[str, Any],
    host: str | None,
    places: set[tuple[str, str, str]] | None,
    others: set[tuple[str, str, str]] | None = None,
) -> bool:
    """Whether a running task concerns a cluster with these places: a GC always (it works on the whole
    datastore), a verify when it reads a namespace the cluster uses - of a group: exactly that namespace; of a
    namespace or the whole datastore: that namespace or one below it. Unknown places: nothing is left out. No
    place on this datastore (it is in the diagram for another reason): only a group's verify in a namespace
    ANOTHER cluster uses (`others`) is left out - it is shown at that cluster."""
    if task["kind"] != "verify" or places is None or host is None or task.get("worker_type") == "verificationjob":
        return True
    mine = {ns for h, store, ns in places if (h, store) == (host, task["store"])}
    ns, grouped = _namespace(task.get("target") or "")
    if not mine:
        return not (grouped and others and (host, task["store"], ns) in others)
    if grouped:
        return ns in mine
    return any(ns == "" or own == ns or own.startswith(ns + "/") for own in mine)


def _volume_share(task: dict[str, Any], now: datetime, guess: Guess) -> int | None:
    """The ring's share for a verify of one snapshot: that of its volumes, where the log names them and a
    volume through has measured the pace. An estimate does not fill the ring."""
    progress = task.get("progress") or {}
    if not progress.get("volumes"):
        return None
    try:
        volumes = verify_volumes(progress, now, task.get("started"), guess(task))
    except Exception:  # the display never fails for a share
        return None
    return volumes["percent"] if volumes and not volumes["guessed"] else None


def _group_share(task: dict[str, Any], checked: dict[str, Any], now: datetime, guess: Guess) -> int | None:
    """The ring's share of a group's verify: the snapshots through of the ones it really checks, and of the
    first one - read whole, the long part - its measured share of volumes. None while nothing is measured:
    the ring then shows a task running without a share, never an empty one (a 0 % ring is no ring)."""
    done, total = int(checked["done"]), int(checked["total"])
    part = 0
    if not done:
        part = _volume_share(task, now, guess) or 0
    percent = (done * 100 + part) // total
    return percent or None


def view(pbs_id: int | None, now: datetime | None = None, cluster_id: int | None = None) -> dict[str, Any] | None:
    """{"kinds": ["gc", "verify"], "tooltip", "stores": {store: {"kinds":
    {"verify": 42, "gc": None}, "tooltip"}}} for a PBS with something running,
    else None. A kind's value is its percentage (None: not known yet); of
    several tasks of one kind on a datastore, the first that has one. With `cluster_id`: only what concerns
    that cluster (`concerns`) - a datastore several clusters share shows each its own verifies."""
    tasks = pbs_activity.tasks(pbs_id) if pbs_id is not None else []
    if tasks and cluster_id is not None:
        try:
            from app.services.conductor import proposal_store

            host, places = proposal_store.pbs_hosts().get(pbs_id), cluster_places(cluster_id)
            others = cluster_places(cluster_id, others=True)
            tasks = [task for task in tasks if concerns(task, host, places, others)]
        except Exception:  # the display never fails for the filter: show all
            pass
    if not tasks:
        return None
    now = now or datetime.now(UTC)
    stores: dict[str, dict[str, Any]] = {}
    lines: list[str] = []
    name, guess = _namer(pbs_id), _guesser(pbs_id)
    host = _host_of(pbs_id)
    for task in tasks:
        settle_group(task, host)
        body = _task_body(task, now, name, guess)  # once: the PBS and its datastore show the same lines
        lines += [_task_head(task, now, True, name), *body]
        store = stores.setdefault(task["store"], {"kinds": {}, "lines": []})
        store["lines"] += [_task_head(task, now, False, name), *body]
        percent = _percent(task.get("progress") or {})
        if checked := (task.get("progress") or {}).get("checked"):  # the ring: of what is really checked
            percent = _group_share(task, checked, now, guess)
        if percent is None and task["kind"] == "verify":
            percent = _volume_share(task, now, guess)
        if store["kinds"].get(task["kind"]) is None:
            store["kinds"][task["kind"]] = percent
    return {
        "kinds": sorted({task["kind"] for task in tasks}),
        "tooltip": "\n".join(lines),
        "stores": {
            name: {"kinds": store["kinds"], "tooltip": "\n".join(store["lines"])} for name, store in stores.items()
        },
    }


templates.env.globals["pbs_activity"] = view
