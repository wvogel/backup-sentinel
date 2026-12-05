from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette import status

from app import db
from app.config import APP_BASE_URL
from app.i18n import t
from app.services import theme, tls_trust
from app.services.conductor import app_defaults, switch_view, validate
from app.services.conductor import settings as chain
from app.services.conductor.prefill import KEEP_KEYS
from app.services.crypto import encrypt
from app.services.notifications import test_email_delivery, test_gotify_notification
from app.services.theme_store import active_theme
from app.web.common import PREVIEW_CSP, common_context, mask_setting_value, settings_actor, templates

router = APIRouter()
logger = logging.getLogger(__name__)


PERF_SCALE_MIN = 1024**3  # shown as "1 GB/s" (sizes scale binary, like the Proxmox GUI)


def perf_scale(rows: list[dict]) -> int:
    """Right end of the performance bar, in bytes/s: the same for every
    storage so the positions compare, starting at 0 and reaching 1 GB/s at
    least — further only when a storage is faster than that."""
    rates = [int((row.get("perf") or {}).get("bps") or 0) for row in rows]
    return max([PERF_SCALE_MIN, *rates])


def tls_state(api_url: str | None, pins: dict[tuple[str, int], dict]) -> dict:
    """What the lock symbol of a host shows: its address and, once the host was
    reached, the certificate remembered for it (app.services.tls_trust)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(api_url or "")
        host, port = parts.hostname or "", parts.port or 443
    except ValueError:
        host, port = "", 443
    pin = pins.get((host, port)) or {}
    fingerprint = pin.get("fingerprint") or ""
    return {
        "host": host,
        "port": port,
        "source": pin.get("source") or "",
        "pinned_at": pin.get("pinned_at"),
        # Two lines of 16 bytes: comparable by eye with what the host prints.
        "fingerprint_lines": [fingerprint[:47], fingerprint[48:]] if len(fingerprint) > 48 else [fingerprint],
        "seen_fingerprint": pin.get("seen_fingerprint") or "",
        "seen_at": pin.get("seen_at"),
    }


@router.get("/settings", response_class=HTMLResponse)
def settings(request: Request) -> HTMLResponse:
    clusters = sorted(db.list_clusters(), key=lambda c: c["name"].lower())
    pins = {(pin["host"], pin["port"]): pin for pin in db.list_tls_pins()}
    for cluster in clusters:
        cluster["pbs_connections"] = db.list_pbs_connections(cluster["id"])
        cluster["enrollment_active"] = db.enrollment_active(cluster)
        cluster["tls"] = tls_state(cluster.get("api_url"), pins)
        for pbs in cluster["pbs_connections"]:
            pbs["tls"] = tls_state(pbs.get("api_url"), pins)
    all_settings = db.get_settings_dict()
    all_settings["gotify_token"] = ""
    all_settings["email_password"] = ""
    from app.models import DISK_CLASSES
    from app.services import restore_config, restore_orchestrator

    _rs = restore_orchestrator.ui_target_storages() if restore_config.is_configured() else {"rows": [], "error": None}
    context = {
        "clusters": clusters,
        "app_base_url": APP_BASE_URL.rstrip("/"),
        "app_settings": all_settings,
        "settings_audit": db.list_settings_audit_entries(50),
        "audit_chain": db.verify_audit_log(),
        "tls_enforced": tls_trust.ENFORCE,
        "restore_tls": tls_state((restore_config.public_config() or {}).get("api_url"), pins),
        "enroll_open": int(request.query_params.get("enroll") or 0)
        if (request.query_params.get("enroll") or "").isdigit()
        else 0,
        "rc": restore_config.public_config(),
        "restore_storages": _rs.get("rows", []),
        "restore_perf_scale": perf_scale(_rs.get("rows", [])),
        "restore_storage_error": _rs.get("error"),
        "restore_storage_note": _rs.get("note"),
        "restore_fio_available": _rs.get("fio_available", False),
        "restore_perf_running": _rs.get("perf_running", ""),
        "restore_perf_progress": _rs.get("perf_progress") or {},
        "disk_classes": DISK_CLASSES,
        "restore_test": _load_restore_test(all_settings),
        "restore_saved": request.query_params.get("restore") == "saved",
        "restore_error": (
            all_settings.get("restore_server.last_error") or "Invalid configuration"
            if request.query_params.get("restore_error")
            else ""
        ),
        "conductor_defaults": _conductor_context(),
        "switch": _switch_line(),
        **_appearance_context(request),
    }
    return templates.TemplateResponse(request, "settings.html", common_context(request) | context)


def _switch_line() -> dict | None:
    """The operator's global switch, always shown at the top of the Run tab of Settings."""
    try:
        return switch_view.home_line(datetime.now(UTC), always=True)
    except Exception:
        logger.exception("The conductor's switches could not be read")
        return None


def _conductor_context() -> dict:
    """The app defaults of the Run tab as its forms show them: what is set, else the built-in constant
    (prefilled), and which fields are set at all."""
    stored = app_defaults.load()
    values = {field: stored.get(field, chain.BUILTINS[field]) for field in chain.APP_FIELDS}
    rows = [
        {
            "kind": kind,
            "label": t(f"conductor.ret_{kind}"),
            "own": values[f"retention_{kind}"],
            "placeholders": {},
            "title": "",
        }
        for kind in ("daily", "weekly", "offsite")
    ]
    return {
        "current": values,
        "set": {field: field in stored for field in chain.APP_FIELDS},
        "grid": {"rows": rows},
        "new_window": chain.DEFAULT_WINDOWS[0],
        "keep_keys": KEEP_KEYS,
        "groups": list(app_defaults.GROUPS),
    }


def _optional_number(form, name: str, low: int, high: int) -> int | None:
    raw = str(form.get(name) or "").strip()
    return validate.number(raw, low, high, name) if raw else None


def _optional_time(form, name: str) -> str | None:
    raw = str(form.get(name) or "").strip()
    return validate.hhmm(raw, name) if raw else None


def _group_values(group: str, form) -> dict:
    """The fields of one group of the Run tab, validated (None = not set: the built-in applies)."""
    if group == "retention":
        return {
            f"retention_{kind}": validate.retention(
                {k: str(form.get(f"ret.{kind}.{k}") or "").strip() for k in KEEP_KEYS}
            )
            for kind in ("daily", "weekly", "offsite")
        }
    if group == "maintenance":
        return {
            "gc_interval_days": _optional_number(form, "gc_interval_days", 1, chain.GC_INTERVAL_MAX_DAYS),
            "verify_recheck_days": _optional_number(form, "verify_recheck_days", 1, 365),
            "verify_every_days": _optional_number(form, "verify_every_days", 1, 90),
        }
    if group == "day":
        return {
            "start_time": _optional_time(form, "start_time"),
            "night_end": _optional_time(form, "night_end"),
            "weekly_day": _optional_number(form, "weekly_day", 0, 6),
        }
    lists = [form.getlist(k) for k in ("win_from_day", "win_from_time", "win_to_day", "win_to_time")]
    rows = list(zip(*lists, strict=False)) if len({len(x) for x in lists}) == 1 else []
    if not rows and any(lists):
        raise validate.Invalid("windows: incomplete rows")
    return {
        "windows": validate.windows(rows) if rows else None,
        "cycle_start": validate.cycle_start(str(form.get("cycle_day") or ""), str(form.get("cycle_time") or "")),
        "pulls_per_direction": _optional_number(form, "pulls_per_direction", 1, 8),
        "pulls_per_link": _optional_number(form, "pulls_per_link", 1, 8),
    }


@router.post("/settings/conductor/{group}")
async def update_conductor_defaults(request: Request, group: str) -> RedirectResponse:
    """One group of the app-wide run defaults (admin only, audited; `reset` = back to the built-in constants)."""
    if group not in app_defaults.GROUPS:
        raise HTTPException(status_code=404, detail="Unknown group")
    form = await request.form()
    actor = settings_actor(request)

    def handle() -> None:
        if form.get("reset"):
            app_defaults.reset(group, actor)
        else:
            app_defaults.save(group, _group_values(group, form), actor)

    try:
        await run_in_threadpool(handle)
    except validate.Invalid as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse(url="/settings#conductor", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/settings/tls/accept")
def tls_accept(request: Request, host: str = Form(...), port: int = Form(...)) -> RedirectResponse:
    """Pin the certificate the host presented last (admin only, app.web.auth)."""
    accepted = db.accept_tls_change(host, port)
    if accepted:
        tls_trust.forget(host, port)
        db.append_audit_event(settings_actor(request), "tls.accepted", f"{host}:{port}", accepted)
    return RedirectResponse(url="/settings#cluster", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/settings/tls/dismiss")
def tls_dismiss(request: Request, host: str = Form(...), port: int = Form(...)) -> RedirectResponse:
    """Drop the report of a changed certificate; the pinned one stays."""
    if db.dismiss_tls_change(host, port):
        tls_trust.forget(host, port)
        db.append_audit_event(settings_actor(request), "tls.dismissed", f"{host}:{port}")
    return RedirectResponse(url="/settings#cluster", status_code=status.HTTP_303_SEE_OTHER)


def _load_restore_test(all_settings: dict[str, str]) -> dict | None:
    raw = all_settings.get("restore_server.last_test")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def save_appearance(form: dict[str, str], actor: str) -> tuple[list[str], list[theme.ContrastWarning]]:
    """Validate and store the theme settings.

    Returns (invalid field names, contrast warnings). Nothing is saved when a
    field is invalid; contrast problems only warn. Colours equal to the
    preset are stored empty so the stylesheet defaults keep applying.
    """
    preset_name = (form.get("preset") or "").strip()
    if preset_name not in theme.PRESETS:
        return ["preset"], []
    preset = theme.PRESETS[preset_name]
    reset = bool(form.get("reset"))
    errors: list[str] = []
    values: dict[str, str] = {}
    for key in theme.BASE_KEYS:
        raw = "" if reset else (form.get(key) or "").strip()
        normalized = theme.normalize_hex(raw) if raw else ""
        if normalized is None:
            errors.append(key)
            continue
        values[key] = "" if normalized == getattr(preset.base, key) else normalized
    custom_css = theme.normalize_custom_css(form.get("custom_css"))
    if custom_css is None:
        errors.append("custom_css")
    if errors:
        return errors, []

    new_settings = {
        "theme_preset": preset_name,
        **{f"theme_{key}": value for key, value in values.items()},
        "theme_custom_css": custom_css,
    }
    existing = db.get_settings_dict("theme_")
    audit_entries = [
        {"actor": actor, "key": key, "old_value": existing.get(key, ""), "new_value": value}
        for key, value in new_settings.items()
        if existing.get(key, "") != value
    ]
    db.save_settings(new_settings)
    db.append_settings_audit_entries(audit_entries)
    _, base = theme.resolve(preset_name, values)
    return [], theme.check_contrast(base)


@router.post("/settings/appearance")
def update_appearance(
    request: Request,
    preset: str = Form(default=""),
    primary: str = Form(default=""),
    accent: str = Form(default=""),
    background: str = Form(default=""),
    running: str = Form(default=""),
    custom_css: str = Form(default=""),
    reset: str = Form(default=""),
) -> RedirectResponse:
    # Plain `def`: FastAPI runs it in the threadpool, so the DB calls don't block the event loop.
    form = {
        "preset": preset,
        "primary": primary,
        "accent": accent,
        "background": background,
        "running": running,
        "custom_css": custom_css,
        "reset": reset,
    }
    errors, warnings = save_appearance(form, settings_actor(request))
    if errors:
        query = "appearance_error=" + ",".join(errors)
    else:
        query = "appearance=saved"
        if warnings:
            query += "&warn=" + ",".join(f"{w.key}:{w.ratio}:{w.minimum}" for w in warnings)
    return RedirectResponse(url=f"/settings?{query}#appearance", status_code=status.HTTP_303_SEE_OTHER)


def _appearance_context(request: Request) -> dict:
    preset, base = active_theme()
    preset_name = next((name for name, p in theme.PRESETS.items() if p == preset), theme.DEFAULT_PRESET)
    warnings = []
    for item in (request.query_params.get("warn") or "").split(","):
        # The values come from the URL: accept only numbers so a crafted link
        # can't put arbitrary text into a warning.
        parts = item.split(":")
        if len(parts) != 3 or parts[0] not in theme.BASE_KEYS:
            continue
        try:
            ratio, minimum = float(parts[1]), float(parts[2])
        except ValueError:
            continue
        warnings.append({"key": parts[0], "ratio": f"{ratio:g}", "minimum": f"{minimum:g}"})
    errors = [e for e in (request.query_params.get("appearance_error") or "").split(",") if e]
    return {
        "theme_preset_name": preset_name,
        "theme_base": base,
        "theme_presets": list(theme.PRESETS),
        "theme_presets_json": json.dumps({name: asdict(p.base) for name, p in theme.PRESETS.items()}),
        "theme_keys": theme.BASE_KEYS,
        "theme_custom_css": db.get_settings_dict("theme_custom_css").get("theme_custom_css", ""),
        "appearance_saved": request.query_params.get("appearance") == "saved",
        "appearance_warnings": warnings,
        "appearance_errors": errors,
    }


@router.post("/settings/notifications")
def save_notification_settings(
    request: Request,
    gotify_url: str = Form(default=""),
    gotify_token: str = Form(default=""),
    notify_gotify_enabled: str = Form(default="false"),
    email_host: str = Form(default=""),
    email_port: str = Form(default="465"),
    email_user: str = Form(default=""),
    email_password: str = Form(default=""),
    email_tls: str = Form(default="ssl"),
    email_from: str = Form(default=""),
    email_recipients: str = Form(default=""),
    notify_email_enabled: str = Form(default="false"),
    notify_weekly_report: str = Form(default="false"),
    notify_restore_overdue: str = Form(default="false"),
    notify_quiet_enabled: str = Form(default="false"),
    notify_quiet_start: str = Form(default="22:00"),
    notify_quiet_end: str = Form(default="07:00"),
) -> RedirectResponse:
    existing = db.get_settings_dict()
    gotify_token_value = gotify_token.strip()
    email_password_value = email_password.strip()
    new_settings = {
        "gotify_url": gotify_url.strip().rstrip("/"),
        "gotify_token": encrypt(gotify_token_value) if gotify_token_value else existing.get("gotify_token", ""),
        "notify_gotify_enabled": "true" if notify_gotify_enabled == "true" else "false",
        "email_host": email_host.strip(),
        "email_port": email_port.strip(),
        "email_user": email_user.strip(),
        "email_password": encrypt(email_password_value) if email_password_value else existing.get("email_password", ""),
        "email_tls": email_tls.strip().lower() if email_tls.strip().lower() in ("ssl", "starttls", "none") else "ssl",
        "email_from": email_from.strip(),
        "email_recipients": email_recipients.strip(),
        "notify_email_enabled": "true" if notify_email_enabled == "true" else "false",
        "notify_weekly_report": "true" if notify_weekly_report == "true" else "false",
        "notify_restore_overdue": "true" if notify_restore_overdue == "true" else "false",
        "notify_quiet_enabled": "true" if notify_quiet_enabled == "true" else "false",
        "notify_quiet_start": notify_quiet_start.strip(),
        "notify_quiet_end": notify_quiet_end.strip(),
    }
    audit_entries: list[dict[str, str]] = []
    actor = settings_actor(request)
    for key, new_value in new_settings.items():
        old_value = existing.get(key, "")
        if old_value == new_value:
            continue
        audit_entries.append(
            {
                "actor": actor,
                "key": key,
                "old_value": mask_setting_value(key, old_value),
                "new_value": mask_setting_value(key, new_value),
            }
        )
    db.save_settings(new_settings)
    db.append_settings_audit_entries(audit_entries)
    return RedirectResponse(url="/settings#benachrichtigungen", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/settings/notifications/toggle")
async def toggle_notification_setting(request: Request) -> JSONResponse:
    body = await request.json()
    key = body.get("key", "")
    value = body.get("value", "")
    allowed_keys = {"notify_gotify_enabled", "notify_email_enabled", "notify_quiet_enabled"}
    if key not in allowed_keys:
        return JSONResponse({"ok": False, "detail": "Invalid key"}, status_code=400)
    clean_value = "true" if value is True or value == "true" else "false"
    existing = db.get_settings_dict()
    old_value = existing.get(key, "")
    if old_value != clean_value:
        db.save_settings({key: clean_value})
        db.append_settings_audit_entries(
            [
                {
                    "actor": settings_actor(request),
                    "key": key,
                    "old_value": old_value,
                    "new_value": clean_value,
                }
            ]
        )
    return JSONResponse({"ok": True, "key": key, "value": clean_value})


@router.post("/settings/notifications/test-gotify")
def test_gotify() -> JSONResponse:
    ok, detail = test_gotify_notification()
    return JSONResponse({"ok": ok, "detail": detail}, status_code=200 if ok else 503)


@router.post("/settings/notifications/test-email")
def test_email() -> JSONResponse:
    ok, detail = test_email_delivery()
    return JSONResponse({"ok": ok, "detail": detail}, status_code=200 if ok else 503)


@router.get("/settings/notifications/weekly-preview", response_class=HTMLResponse)
def weekly_report_preview() -> HTMLResponse:
    """The weekly report email as it would be sent now."""
    from app.web.sync import weekly_report_email

    _subject, _text, html, _pngs = weekly_report_email(inline_images=False)
    return HTMLResponse(html, headers={"Content-Security-Policy": PREVIEW_CSP})
