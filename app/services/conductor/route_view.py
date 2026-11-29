"""What the datastore dialog shows of a route's own switch (stage 4): the state line with the buttons, and the
confirm box of "Aktiv schalten …" (the fresh checklist, the sync jobs that will lose their schedule, the
confirmation when Sentinel would copy less than today, the emergency sync job's first fire time). Texts are
translated here; reads only."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.i18n import t
from app.services.conductor import app_defaults, emergency, emergency_sync, executor, readiness, route_readiness
from app.services.conductor import settings as chain
from app.services.proxmox_progress import APP_TIMEZONE

NOTICES = ("ok", "ok_emergency_later", "refused", "stopped", "handed_back", "handed_back_skipped", "hand_back_partial")


def _when(value: datetime | None) -> str:
    return value.astimezone(APP_TIMEZONE).strftime("%d.%m.%Y %H:%M") if value else "–"


def route_switch(route: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """{mode, since_text, can_set_dry_run, can_take, can_hand_back, preview_url, own_running, emergency_text}."""
    mode = str(route.get("mode") or "off")
    since = route.get("dry_run_since") if mode == "dry_run" else route.get("active_since") if mode == "active" else None
    hours = int((now - route["dry_run_since"]) // timedelta(hours=1)) if mode == "dry_run" and since else 0
    own_running = 0
    emergency_text = ""
    if mode == "active":
        try:
            own_running = sum(
                1 for r in db.open_own_tasks() if r["kind"] == "sync" and r.get("route_id") == route["id"]
            )
            rows = db.list_route_jobs(route["id"], kind="emergency_sync")
            if rows:
                emergency_text = t("conductor_offsite.emergency_line", job=rows[0]["job_id"],
                                   schedule=(rows[0].get("original") or {}).get("schedule", "–"))  # fmt: skip
        except Exception:
            emergency_text = ""
    return {
        "id": route["id"],
        "mode": mode,
        "mode_text": t(f"conductor_offsite.mode.{mode}"),
        "since_text": t("conductor_offsite.since", when=_when(since)) if since else "",
        "can_set_dry_run": mode != "active",
        "can_take": mode == "dry_run",
        "take_ready": mode == "dry_run" and hours >= readiness.MIN_DRY_RUN_HOURS,
        "dry_run_hours": hours,
        "min_hours": readiness.MIN_DRY_RUN_HOURS,
        "can_hand_back": mode == "active",
        "preview_url": f"/conductor/route/{route['id']}/activate-preview",
        "own_running": own_running,
        "emergency_text": emergency_text,
    }


def _rows(checks: list[readiness.Check]) -> list[dict[str, Any]]:
    rows = []
    for check in checks:
        state, mark = readiness._INFO_STATE if check.info and check.ok is None else readiness._STATE[check.ok]
        rows.append({"state": state, "mark": mark, "word": t(f"readiness.state_{state}"), "title": check.title,
                     "detail": check.detail, "fix": check.fix, "raw": check.raw, "confirm": check.confirm,
                     "confirm_label": t("conductor_offsite.confirm_less") if check.confirm else ""})  # fmt: skip
    return rows


def take_preview(route_id: int, now: datetime | None = None) -> dict[str, Any]:
    """The confirm box of a route's takeover."""
    now = now or datetime.now(UTC)
    route = db.get_conductor_route(route_id)
    checks = route_readiness.check_route(route_id, now=now)
    rows = _rows([c for c in checks if c.kind != "route_drift"])
    jobs: list[dict[str, str]] = []
    first_fire = ""
    if route is not None:
        try:
            live = route_readiness.route_jobs_live(route)
            jobs = [{"id": str(j["id"]), "schedule": str(j.get("schedule") or "–"), "owner": str(j.get("owner") or
                     route_readiness.ROOT_OWNER), "filters": ", ".join(j.get("group-filter") or []) or "–"}
                    for j in (live[0] if live else [])]  # fmt: skip
        except Exception:
            jobs = []
        conn = executor.connection_for(route["dst_host"])
        cycle = chain.resolve_route_value("cycle_start", route, app_defaults.load()).value
        tz = emergency._zone(route["dst_host"], conn, now)
        first_fire = _when(emergency_sync.fire_at(now, cycle, tz))
    blocking = route_readiness.blocking(checks, confirmed=True)
    confirmable = any(c.confirm and c.ok is False for c in checks)
    return {
        "route_id": route_id,
        "open": [r for r in rows if r["state"] != "ok"],
        "done": [r for r in rows if r["state"] == "ok"],
        "jobs": jobs,
        "first_fire": first_fire,
        "blocked": bool(blocking),
        "confirmable": confirmable,
    }
