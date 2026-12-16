"""What the datastore dialog shows of the takeover: the confirm box of "Aktiv schalten …" (the fresh
checklist, exactly which jobs and which schedule are switched off, the retention per namespace today vs
Backup Sentinel's) and the state line with the hand-back's list of what will be switched on again. Texts are
translated here; reads only (the checklist asks the PBS with GET requests)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app import db
from app.i18n import t
from app.services import pbs_topology
from app.services.conductor import job_retention, readiness
from app.services.conductor.readiness import Inspection
from app.services.proxmox_progress import APP_TIMEZONE

NOTICES = (
    "ok",
    "ok_emergency_later",
    "refused",
    "stopped",
    "handed_back",
    "handed_back_skipped",
    "hand_back_partial",
    "emergency_left",
    "pve_adopted",
)


def _when(value: datetime | None) -> str:
    return value.astimezone(APP_TIMEZONE).strftime("%d.%m.%Y %H:%M") if value else "–"


def _job_line(kind: str, job: Mapping[str, Any]) -> dict[str, str]:
    ns = str(job.get("ns") or "")
    parts = [t("takeover.job_ns", ns=ns or t("conductor.ns_root"))]
    if kind == "prune":
        depth = job.get("max-depth")
        if depth not in (None, ""):
            parts.append(t("takeover.job_depth", depth=depth))
        parts.append(readiness.keep_text(job_retention.keep_of(job)))
    return {
        "what": t(f"takeover.kind_{kind}", id=str(job.get("id"))),
        "schedule": str(job.get("schedule") or ""),
        "detail": " · ".join(parts),
    }


def _after(plan: readiness.NsPlan, keep: Mapping[str, int]) -> Mapping[str, int]:
    if plan.follows:
        return keep
    if plan.adopt == "keep":
        return plan.adopt_keep
    if plan.adopt == "no_prune":
        return {}
    return keep


def pve_adopt(plan: readiness.NsPlan) -> dict[str, int] | None:
    """PVE's keep values for the namespace when the PVE rules pruning there are all the same (one rule, or several
    identical ones); else None - which of several different ones to take is the admin's call in the grid."""
    keeps = {tuple(sorted(keep.items())) for _label, keep, _said in plan.pve}
    return dict(next(iter(keeps))) if len(keeps) == 1 else None


def _namespace(store: str, plan: readiness.NsPlan) -> dict[str, Any]:
    if not plan.valid:
        state, word = "missing", t("takeover.ns_invalid")
    elif plan.stricter:
        state, word = "missing", t("takeover.ns_stricter")
    elif plan.follows:
        state, word = "ok", t("takeover.ns_ok")
    elif plan.adopt == "keep":
        state, word = "ok", t("takeover.ns_adopt_keep")
    elif plan.adopt == "no_prune":
        state, word = "ok", t("takeover.ns_adopt_no_prune")
    elif plan.stricter:
        state, word = "missing", t("takeover.ns_stricter")
    else:
        state, word = "ok", t("takeover.ns_ok")
    return {
        "ns": plan.ns or t("conductor.ns_root"),
        "state": state,
        "word": word,
        "today": readiness.today_text(plan.today),
        # What Backup Sentinel keeps once it has taken over: an adopted retention replaces what it would inherit.
        "sentinel": (
            [{"label": t("conductor.ret_offsite"), "keep": t("takeover.follows", root=plan.follows)}]
            if plan.follows
            else [
                {"label": t(f"conductor.ret_{kind}"), "keep": readiness.keep_text(_after(plan, keep))}
                for kind, keep in plan.sentinel
            ]
        ),
        "follow_keep": readiness.keep_text(plan.sentinel[0][1]) if plan.follows else "",
        "strict_guests": list(plan.strict_guests),
        # PVE's own prunes here (task 9c): one line each, and its values to adopt when there is exactly one rule.
        "ns_raw": plan.ns,
        "pve": [f"{label}: {readiness.keep_text(keep)}" for label, keep, _said in plan.pve],
        "pve_said": [line for _label, _keep, said in plan.pve for line in said],
        "pve_adopt": pve_adopt(plan),
        "pve_differs": len({tuple(sorted(keep.items())) for _l, keep, _s in plan.pve}) > 1,
        "own": plan.own,
        "stricter": plan.stricter,
        "token": readiness.confirm_token(store, plan.ns),
        "overrides": t("takeover.ns_overrides", count=plan.overrides) if plan.overrides else "",
    }


def _title(host: str, store: str) -> str:
    from app import db

    name = pbs_topology.display_names(db.list_pbs_connections()).get(host) or host
    return f"{name} | {store}"


def preview_of(insp: Inspection, title: str) -> dict[str, Any]:
    rows = readiness.datastore_rows(insp.checks)
    jobs = [_job_line("prune", j) for j in insp.prune_jobs] + [_job_line("verify", j) for j in insp.verify_jobs]
    if insp.gc_schedule:
        jobs.append({"what": t("takeover.kind_gc"), "schedule": insp.gc_schedule, "detail": t("takeover.gc_detail")})
    blocking = [r for r in rows if r["blocking"]]
    return {
        "host": insp.host,
        "store": insp.store,
        "title": title,
        "rows": rows,
        "open": [r for r in rows if r["state"] != "ok"],
        "done": [r for r in rows if r["state"] == "ok"],
        "jobs": jobs,
        "left_off": [t(f"takeover.kind_{kind}", id=job_id) for kind, job_id in insp.left_off],
        "namespaces": [_namespace(insp.store, p) for p in insp.namespaces],
        "blocked": bool(blocking),
        "stricter": [r["confirm"] for r in rows if r["confirm"] and r["state"] != "ok"],
        "reachable": insp.conn is not None and not any(r["key"] == "ds_reachable" and r["state"] != "ok" for r in rows),
        "role": readiness.DS_ROLE,
        "path": f"/datastore/{insp.store}",
        "token": str((insp.conn or {}).get("api_token_id") or "–"),
    }


def preview(host: str, store: str) -> dict[str, Any]:
    """The confirm box of switching (host, store) to active (a fresh checklist)."""
    return preview_of(readiness.datastore_inspection(host, store, fresh=True), _title(host, store))


def _undo_line(row: Mapping[str, Any]) -> str:
    original = row.get("original") or {}
    if row["kind"] == "gc_schedule":
        return t("takeover.undo_gc", schedule=original.get("gc-schedule") or "?")
    kind = "prune" if row["kind"] == "prune_job" else "verify"
    return t(f"takeover.undo_{kind}", id=row["job_id"], schedule=original.get("schedule") or "?")


def dialog_state(
    row: Mapping[str, Any], open_rows: list[Mapping[str, Any]], pve: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The takeover part of a datastore dialog: its mode, since when it is active, and what a hand-back
    switches on again (the open takeover rows; also after a takeover stopped half-way). `pve`: what Backup Sentinel
    switched off in PVE for clusters backing up into this datastore (pve_retention.for_datastore) - the
    hand-back dialog OFFERS to restore each, never does it by itself."""
    mode = row.get("mode") or "off"
    duties = [r for r in open_rows if r["kind"] in ("prune_job", "verify_job", "gc_schedule")]
    changed = [r for r in duties if (r.get("original") or {}).get("skipped") == "changed"]
    # A hand-back switches on what is open and unchanged; a changed item gets the dismiss action instead.
    undo = [_undo_line(r) for r in duties if r not in changed]
    still_off = [{"id": r["id"], "text": _still_off(r)} for r in changed]
    # A non-active datastore with only emergency rows left: the push removes the job by itself, tick by tick.
    emergency_removing = mode != "active" and not duties and any(r["kind"] == "emergency_prune" for r in open_rows)
    return {
        "still_off": still_off,
        "mode": mode,
        "active_since": _when(row.get("active_since")) if mode == "active" else "",
        "dry_run_since": _when(row.get("dry_run_since")) if mode == "dry_run" else "",
        "undo": undo,
        "can_take": mode == "dry_run",
        "can_hand_back": mode == "active" or bool(undo) or bool(still_off),
        "min_hours": readiness.MIN_DRY_RUN_HOURS,
        "emergency_removing": emergency_removing,
        "pve_restore": list(pve or []),
        "request_protected": _request_protected(row) if mode == "active" else 0,
    }


def _request_protected(row: Mapping[str, Any]) -> int:
    """Snapshots here that a backup on request still protects: after a hand-back they stay protected until the
    datastore is active again (nothing removes the flag meanwhile)."""
    try:
        return db.count_request_protections(row["pbs_host"], row["store"])
    except Exception:
        return 0


def _still_off(row: Mapping[str, Any]) -> str:
    """An item a hand-back left alone because it was changed on the PBS: still off (switch it on by hand), or
    switched on again with another schedule or configuration (check it)."""
    original = row.get("original") or {}
    seen = original.get("seen") or {}
    if row["kind"] == "gc_schedule":
        what = t("takeover.kind_gc")
        if seen.get("on"):
            return t("takeover.changed_gc", now=seen.get("now") or "?", was=original.get("gc-schedule") or "?")
    else:
        kind = "prune" if row["kind"] == "prune_job" else "verify"
        what = t("takeover.kind_" + kind, id=row["job_id"])
        if seen.get("on") and kind == "verify":
            return t(
                "takeover.changed_verify", id=row["job_id"], now=seen.get("now") or "?",
                was=original.get("schedule") or "?",
            )  # fmt: skip
        if seen.get("on"):
            return t("takeover.changed_on", what=what)
    return t("takeover.still_off", what=what)


def notice(request_query: Mapping[str, str]) -> dict[str, Any] | None:
    """The result line after a takeover or hand-back (`?takeover=<outcome>&ds=<host/store>`). After a
    hand-back that left changed jobs off, it names each of them (read from the open takeover rows)."""
    outcome = request_query.get("takeover")
    if outcome not in NOTICES:
        return None
    ds = str(request_query.get("ds") or "")[:200]
    msg = t(f"takeover.notice_{outcome}", ds=ds)
    host, _, store = ds.partition("/")
    listed = False  # the notice names what was left as it is: it stays until dismissed
    if outcome == "handed_back_skipped":
        from app import db

        lines = [_still_off(r) for r in db.list_takeover(host, store) if (r.get("original") or {}).get("skipped")]
        msg = " ".join([msg, *lines])
        listed = listed or bool(lines)
    if outcome in ("handed_back", "handed_back_skipped", "hand_back_partial") and host and store:
        from app.services.conductor import pve_retention

        left = pve_retention.for_datastore(host, store)
        if left:
            msg = " ".join([msg, t("pve_retention.hand_back_left", list=", ".join(r["label"] for r in left))])
            listed = True
    ok = outcome in ("ok", "ok_emergency_later", "handed_back", "pve_adopted")
    return {
        "ok": ok,
        "title": t(f"takeover.notice_{outcome}_title"),
        "msg": msg,
        "sticky": not ok or listed,  # a failure or a "left as is" list is not hidden after 2.6 s
    }
