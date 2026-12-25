"""Restore tests in the Run tab (stage 5): the "Restore-Tests" lane and the gate's rows of the decisions table.

`shape(...)` is pure (rows and runs as read, texts via i18n); `load(...)` reads one cluster's gate rows
(`restore_gate.record`) and restore runs. No call to PVE, PBS or the restore host; no write.

- "planned": one bar per wait — from a gate row saying "wait" to the run's next gate row, its start, its
  end (dequeued) or now; a row saying "may start" is an instant tick.
- "ran": one bar per restore run of the cluster's guests in the window (running ones until now, with the
  end they are expected to reach).
- "rows": the gate's rows in the shape `timeline_view._table` takes, without the scheduled tests that wait
  (dozens at a time for one datastore; what waits its turn is listed for no other task either).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from app import db_conductor_restore
from app.config import DEFAULT_TIMEZONE
from app.i18n import t
from app.services.backup_status import format_duration
from app.services.conductor import planner

KIND = "restore_test"
KIND_MANUAL = "restore_test_manual"
UPID_PREFIX = "restore-run:"
STARTS = (planner.RESTORE_START, planner.RESTORE_NOT_CONDUCTED)
LOOKBACK = timedelta(hours=24)  # a wait row is renewed after this long: older rows cannot reach the window
_OK = {"passed": True, "limited": True, "failed": False, "error": False}


def _clock(moment: datetime, tz: tzinfo, with_date: bool = False) -> str:
    return moment.astimezone(tz).strftime("%d.%m. %H:%M" if with_date else "%H:%M")


def is_wait(reason: str) -> bool:
    return bool(reason) and reason not in STARTS


PATH = " | "  # PBS | datastore | namespace (timeline_view.PATH)


def place(pbs: str, store: str, ns: str = "") -> str:
    """A datastore is never named without its PBS: "pbs-a | store-a" (a store's name alone can be any PBS's)."""
    return PATH.join(p for p in (pbs, store, ns) if p)


def pbs_name(host: str) -> str:
    """The PBS's name as the diagram shows it, for a caller that only has the host; the host if unknown."""
    try:
        from app import db
        from app.services import pbs_topology

        names = pbs_topology.display_names(db.list_pbs_connections())
        return names.get(host) or names.get(host.lower()) or host
    except Exception:
        return host


def reason_words(reason: str, store: str, pbs: str, tr: Callable[..., str] = t) -> str:
    """What holds a restore test, as words ("GC läuft auf pbs-a | store-a"); `tr` = i18n.ts for server texts."""
    store = place(pbs, store)
    if not is_wait(reason):
        return tr("conductor.restore_gate.free", store=store)
    return tr(f"conductor.restore_gate.wait.{reason.removeprefix('restore_wait_')}", store=store, pbs=pbs)


def decision_reason(reason: str, store: str, pbs: str) -> str:
    if is_wait(reason):
        return t("conductor.restore_gate.waits", reason=reason_words(reason, store, pbs))
    return t("conductor.restore_gate.starts", store=place(pbs, store))


def state_text(row: Mapping[str, Any], words: str) -> str:
    wait = is_wait(row["reason"])
    if row["kind"] == KIND_MANUAL and wait:
        return t("conductor.restore_gate.state_manual", reason=words)
    if row["mode"] == "dry_run":
        return t("conductor.restore_gate.state_dry_wait" if wait else "conductor.restore_gate.state_dry_start")
    return t("conductor.restore_gate.state_held" if wait else "conductor.restore_gate.state_released")


def _run_id(row: Mapping[str, Any]) -> int | None:
    text = str(row.get("upid") or "").removeprefix(UPID_PREFIX)
    return int(text) if text.isdigit() else None


def _guest_label(run: Mapping[str, Any] | None, group: str) -> tuple[str, str]:
    name = (run or {}).get("vm_name") or ""
    return (name, group) if name else (group, "")


AFTER_COPY = ("finalizing", "network", "booting", "probing")  # the phases of a test after its data is copied


def after_copy_seconds(timings: Iterable[Mapping[str, Any]]) -> int | None:
    """How long a test takes after its copy (network, boot, checks): the median of the tests given
    (`db_conductor_restore.recent_phase_timings`); None when none of them tells."""
    took = sorted(
        sum(v for p in AFTER_COPY if isinstance(v := one.get(p), (int, float)) and not isinstance(v, bool))
        for one in timings
        if any(isinstance(one.get(p), (int, float)) for p in AFTER_COPY)
    )
    return int(took[len(took) // 2]) if took else None


def _mark(run: Mapping[str, Any], phases: Iterable[str]) -> datetime | None:
    """When the run entered the first of `phases` (its `phase_marks`, [[phase, iso time], ...])."""
    for mark in run.get("phase_marks") or []:
        if isinstance(mark, (list, tuple)) and len(mark) == 2 and mark[0] in phases:
            try:
                at = datetime.fromisoformat(str(mark[1]))
            except ValueError:
                return None
            return at if at.tzinfo else at.replace(tzinfo=UTC)
    return None


def expected_end(run: Mapping[str, Any], now: datetime, tail: int | None) -> tuple[datetime, str] | None:
    """When a running test would end, and what that is counted from: "pace" - the copy by its own pace so far
    (elapsed x rest / done) plus `tail`, the time earlier tests took after their copy; "guess" - after the
    copy, its end plus `tail`; "latest" - the end of the checks' window, when nothing else tells (the test
    ends earlier once every check is green). None before the copy has made progress: nothing is measured."""
    phase = run.get("phase") or "restoring"
    window = run.get("probe_ends_at")
    window = window if isinstance(window, datetime) and window > now else None
    if phase == "restoring":
        pct = int(run.get("percent") or 0)
        begun = _mark(run, ("restoring",)) or run.get("started_at")
        if not isinstance(begun, datetime) or not 0 < pct < 100 or now <= begun:
            return None
        copied = now + (now - begun) * (100 - pct) / pct
        return copied + timedelta(seconds=tail or 0), "pace"
    if phase not in AFTER_COPY:
        return None
    copied = _mark(run, AFTER_COPY)
    guess = copied + timedelta(seconds=tail) if copied is not None and tail is not None else None
    if guess is not None and guess > now:
        return (min(guess, window), "guess") if window else (guess, "guess")
    return (window, "latest") if window else None


def _rows(times: str, where: str) -> list[str]:
    from app.services.conductor.timeline_view import tip_rows  # that module imports this one

    return tip_rows(times, where)


def shape(
    rows: Iterable[Mapping[str, Any]],
    runs: Iterable[Mapping[str, Any]],
    since: datetime,
    until: datetime,
    now: datetime,
    names: Mapping[str, str],
    tz: tzinfo,
    guests: Mapping[int, str] | None = None,
    tail: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The lane's bar sources and the table rows (see the module docstring). `tail`: `after_copy_seconds`,
    for a running test's expected end. A wait ends with the next
    decision for its run or the run's start or end; a wait whose run was deleted, or is no longer queued,
    ended unseen and is shown at its moment only, never as "still waiting". `guests`: vmid -> name, for the
    rows of a deleted run."""
    runs_by_id = {int(r["id"]): r for r in runs}
    by_run: dict[int, list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: (r["decided_at"], r["id"])):
        run_id = _run_id(row)
        if run_id is not None and row["kind"] in (KIND, KIND_MANUAL):
            by_run.setdefault(run_id, []).append(row)

    planned: list[dict[str, Any]] = []
    table: list[dict[str, Any]] = []
    for run_id, items in sorted(by_run.items()):
        run = runs_by_id.get(run_id)
        for i, row in enumerate(items):
            pbs = names.get(row["pbs_host"]) or row["pbs_host"]
            store = row["store"]
            words = reason_words(row["reason"], store, pbs)
            wait = is_wait(row["reason"]) and row["kind"] == KIND
            over = False
            start = row["decided_at"]
            end = start
            stops: list[datetime] = []
            if wait:
                stops = [items[i + 1]["decided_at"]] if i + 1 < len(items) else []
                for moment in ((run or {}).get("started_at"), (run or {}).get("finished_at")):
                    if moment is not None and moment >= start:
                        stops.append(moment)
                # nothing ends it, yet the run is deleted or no longer queued: it does not wait any more
                over = not stops and (run is None or run.get("status") != "queued")
                end = min(stops) if stops else (start if over else max(now, start))
            guest, group = _guest_label(run, row["grp"])
            if run is None and not group:  # a deleted run: the guest's name from the cluster's guests
                vmid = str(row["grp"]).rpartition("/")[2]
                known = (guests or {}).get(int(vmid)) if vmid.isdigit() else None
                guest, group = (known, row["grp"]) if known else (guest, group)
            where = place(pbs, store, row["ns"] or "")
            what = t("conductor.restore_gate.what")
            state = state_text(row, words)
            reason = decision_reason(row["reason"], store, pbs)
            if not wait:
                times = _clock(start, tz, True)
            elif over:
                times = _clock(start, tz, True)
            elif not stops:  # still waiting
                times = t("conductor.restore_gate.waiting_since", start=_clock(start, tz, True))
            else:
                other_day = end.astimezone(tz).date() != start.astimezone(tz).date()
                times = f"{_clock(start, tz, True)} – {_clock(end, tz, other_day)}"
            # the headline: what and whom; when and from which datastore stand below (timeline_view.tip_rows)
            head = " ‖ ".join((f"{what} · {guest}" + (f" {group}" if group else ""), "", ""))
            tip = "\n".join([head, *_rows(times, where), state, reason])
            if wait and over and run is None:
                tip += "\n" + t("conductor.restore_gate.run_gone")
            # A scheduled test that waits is no row: dozens of them wait for one datastore at a time, and the
            # backups and verifies waiting their turn are not listed either. The restore page names each one's
            # reason; a manual test that would have waited stays (someone started it against the advice).
            if since <= row["decided_at"] < until and not wait:
                held = wait and row["mode"] == "active"
                table.append(
                    {
                        "id": row["id"],
                        "kind": "restore",
                        "mode": "virtual" if row["mode"] == "dry_run" else "active",
                        "outcome": "held"
                        if held
                        else ("ok" if row["mode"] == "active" and not is_wait(row["reason"]) else ""),
                        "host": row["pbs_host"],
                        "store": store,
                        "decided_at": row["decided_at"],
                        "when": _clock(row["decided_at"], tz, True),
                        "what": what,
                        "guest": guest,
                        "group": group,
                        "where": [where],
                        "reason": reason,
                        "note": "",
                        "state": state,
                        "tip": tip,
                        "aborted": False,
                    }
                )
            if end < since or start > until:
                continue
            planned.append(
                {
                    "kind": "restore",
                    "group": row["grp"],
                    "guest": guest if group else None,
                    "start": start,
                    "end": end,
                    "tick": not wait,
                    "reason": row["reason"],
                    "mode": row["mode"],
                    "aborted": False,
                    "tip": tip,
                }
            )

    ran: list[dict[str, Any]] = []
    for run in sorted(runs_by_id.values(), key=lambda r: r["id"]):
        started = run.get("started_at")
        if started is None or started > until:
            continue
        finished = run.get("finished_at")
        if finished is not None and finished < since:
            continue
        kind = "ct" if run.get("guest_type") == "lxc" else "vm"
        grp = f"{kind}/{run['vmid']}"
        guest, group = _guest_label(run, grp)
        ok = None if finished is None else _OK.get(str(run.get("result") or ""))
        guess = expected_end(run, now, tail) if finished is None else None
        live: list[str] = []
        if finished is None:
            times = t("conductor.rt_range_running", start=_clock(started, tz, True))
            result = ""
            phase = t(f"restore.phase_{run.get('phase') or 'restoring'}")
            pct = int(run.get("percent") or 0)
            if (run.get("phase") or "restoring") == "restoring" and pct > 0:
                live.append(t("conductor.rt_restore_state", pct=min(100, pct), phase=phase))
            else:
                live.append(t("conductor.rt_restore_phase", phase=phase))
            if guess is not None:
                other_day = guess[0].astimezone(tz).date() != now.astimezone(tz).date()
                live.append(t(f"conductor.rt_restore_end_{guess[1]}", when=_clock(guess[0], tz, other_day)))
        else:
            same = finished.astimezone(tz).date() == started.astimezone(tz).date()
            times = f"{_clock(started, tz, True)} – {_clock(finished, tz, not same)}"
            result = t("conductor.rt_failed") if ok is False else ""
        where = ""
        if run.get("source_datastore"):
            host = str(run.get("source_pbs") or "")
            where = place(names.get(host) or names.get(host.lower()) or host, run["source_datastore"])
        took = format_duration(max(0, int((finished - started).total_seconds()))) if finished is not None else ""
        subject = f"{t('conductor.restore_gate.what')} · {guest}" + (f" {group}" if group else "")
        lines = [" ‖ ".join((subject, "", took)), *_rows(times, where), *live]
        if result:
            lines.append(result)
        ran.append(
            {
                "kind": "restore",
                "group": grp,
                "guest": guest if group else None,
                "start": started,
                "end": finished,
                "expected_end": guess[0] if guess else None,
                "ok": ok,
                "ours": False,
                "tip": "\n".join(lines),
            }
        )
    return {"planned": planned, "ran": ran, "rows": table}


def load(
    cluster_id: int,
    since: datetime,
    until: datetime,
    now: datetime,
    names: Mapping[str, str],
    tz: tzinfo | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The restore lane of one cluster (two queries). `names`: PBS host -> display name."""
    rows = db_conductor_restore.gate_rows_between(cluster_id, since - LOOKBACK, until)
    ids = sorted({i for r in rows if (i := _run_id(r)) is not None})
    runs = db_conductor_restore.cluster_runs_between(cluster_id, since, until, ids)
    from app.services.conductor import guest_names

    running = any(r.get("started_at") is not None and r.get("finished_at") is None for r in runs)
    tail = after_copy_seconds(db_conductor_restore.recent_phase_timings()) if running else None
    return shape(
        rows, runs, since, until, now, names, tz or ZoneInfo(DEFAULT_TIMEZONE), guest_names.of_cluster(cluster_id), tail
    )


_HOLDER_WORDS = ("backup", "sync", "verify", "gc", "restore")


def _holder_end(note: Mapping[str, Any], holder: Mapping[str, Any], now: datetime) -> datetime | None:
    """When the task a run waits for would end, by the task's own log (a GC, a verify); None when nothing
    tells, or when the estimate is already over."""
    kind = holder.get("kind")
    if kind not in ("gc", "verify"):
        return None
    try:
        from app.services import pbs_activity
        from app.services.conductor import proposal_store
        from app.services.conductor.timeline_view import _verify_log_eta

        ids = [i for i, host in proposal_store.pbs_hosts().items() if host == note.get("pbs")]
        tasks = pbs_activity.running_on(ids, note["store"], kind)
        if kind == "gc":
            end = pbs_activity.gc_eta(tasks[0]) if tasks else None
        else:
            end = _verify_log_eta({"upid": holder.get("upid"), "group": holder.get("group")}, tasks)
    except Exception:
        return None
    return end if end is not None and end > now else None


def holder_parts(
    note: Mapping[str, Any],
    holder: Mapping[str, Any],
    now: datetime,
    tz: tzinfo,
    label: Callable[[Iterable[str]], str] | None = None,
) -> dict[str, str]:
    """What a queued run waits for, in parts: {"kind": "Verify", "guest": "NAME vm/103" or "", "store":
    "pbs-a | store-a", "until": "22:30" or "", "since": "09:37" or ""}. "until" when the task's own log tells
    its end; else "since", when the task was seen running."""
    from app.services.conductor.light import _ns  # a task's worker id spells a namespace "ns/a/ns/b"

    kind = str(holder.get("kind") or "")
    pbs = note.get("pbs_name") or pbs_name(note.get("pbs") or "")
    ns = _ns(str(holder.get("ns") or ""))
    parts = {
        "kind": t(f"conductor.rt_kind_{kind}") if kind in _HOLDER_WORDS else kind,
        "guest": "",
        "store": place(pbs, note["store"], ns),
        "until": "",
        "since": "",
    }
    group = str(holder.get("group") or "")
    if group:
        try:
            if label is None:
                from app.services.conductor import guest_names

                label = guest_names.labeller()
            parts["guest"] = label((note.get("pbs") or "", note["store"], ns, group))
        except Exception:
            parts["guest"] = group
    today = now.astimezone(tz).date()
    end = _holder_end(note, holder, now)
    started = holder.get("started")
    if end is not None:
        parts["until"] = _clock(end, tz, with_date=end.astimezone(tz).date() != today)
    elif isinstance(started, datetime):
        parts["since"] = _clock(started, tz, with_date=started.astimezone(tz).date() != today)
    return parts


def _holder_words(parts: Mapping[str, str]) -> str:
    """ "voraussichtlich bis 22:30 auf Verify NAME vm/103 auf pbs-a | store-a" from the parts."""
    what = f"{parts['kind']} {parts['guest']}".strip()
    if parts["until"]:
        return t("conductor.restore_gate.wait_until", until=parts["until"], what=what, store=parts["store"])
    if parts["since"]:
        return t("conductor.restore_gate.wait_since", since=parts["since"], what=what, store=parts["store"])
    return t("conductor.restore_gate.wait_for", what=what, store=parts["store"])


def queue_note_shown(
    note: Mapping[str, Any] | None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    label: Callable[[Iterable[str]], str] | None = None,
) -> dict[str, Any] | None:
    """The line under a queued run for the page: {"text": the whole sentence, "parts": the task it waits for
    in parts (None for a reason that is no task), "dry": only a dry run would wait}. None without a note."""
    if not note:
        return None
    parts = None
    if note.get("holder"):
        parts = holder_parts(note, note["holder"], now or datetime.now(UTC), tz or ZoneInfo(DEFAULT_TIMEZONE), label)
    return {"text": _queue_text(note, parts), "parts": parts, "dry": note["mode"] != "active"}


def queue_text(
    note: Mapping[str, Any] | None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    label: Callable[[Iterable[str]], str] | None = None,
) -> str:
    """The sentence of ``queue_note_shown``: the task a held queued run waits for and until when; for a
    reason that is no task, the reason. "" without a note."""
    shown = queue_note_shown(note, now, tz, label)
    return shown["text"] if shown else ""


def _queue_text(note: Mapping[str, Any], parts: Mapping[str, str] | None) -> str:
    if parts is not None:
        key = (
            "conductor.restore_gate.queue_note_task_held"
            if note["mode"] == "active"
            else "conductor.restore_gate.queue_note_task_dry"
        )
        return t(key, words=_holder_words(parts))
    words = reason_words(note["reason"], note["store"], note.get("pbs_name") or pbs_name(note.get("pbs") or ""))
    key = (
        "conductor.restore_gate.queue_note_held"
        if note["mode"] == "active"
        else "conductor.restore_gate.queue_note_dry"
    )
    return t(key, reason=words)
