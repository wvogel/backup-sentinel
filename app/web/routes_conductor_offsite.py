"""Stage 4: a route's own switch (admin only). The ordinary form knows `off` and `dry_run`; a route reaches
`active` only through the checked takeover (`/conductor/route/{id}/activate`) and leaves it only through the
hand-back. Every change is audited old -> new."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette import status

from app import db
from app.i18n import t
from app.services.conductor import route_takeover, route_view, validate
from app.services.conductor.validate import Invalid
from app.web.common import common_context, settings_actor, templates

router = APIRouter()
logger = logging.getLogger(__name__)


def _route(route_id: int) -> dict:
    route = db.get_conductor_route(route_id)
    if route is None:
        raise HTTPException(status_code=404, detail="Route not found")
    return route


def _with_query(url: str, **params: str) -> str:
    path, _, fragment = url.partition("#")
    joiner = "&" if "?" in path else "?"
    return f"{path}{joiner}{urlencode(params)}" + (f"#{fragment}" if fragment else "")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _audit(request: Request, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(settings_actor(request), event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


async def _run(handler):
    try:
        return await run_in_threadpool(handler)
    except Invalid as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/conductor/route/{route_id}/mode")
async def set_route_mode(request: Request, route_id: int) -> RedirectResponse:
    """off / Dry-Run of a route (never active here; an active route leaves only through the hand-back)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        route = _route(route_id)
        mode = validate.choice(str(form.get("mode") or ""), validate.ROUTE_MODES, "mode")
        back = validate.relative_path(str(form.get("next") or ""))
        old = route.get("mode") or "off"
        if old == "active":
            raise Invalid("mode: an active route is handed back, not switched")
        if mode != old:
            db.set_route_mode(route_id, mode)
            _audit(request, "conductor.route_mode", f"route {route_id}", f"{old} -> {mode}")
        return _redirect(back)

    return await _run(handle)


@router.get("/conductor/route/{route_id}/activate-preview", response_class=HTMLResponse)
def activate_preview(request: Request, route_id: int, next: str = "") -> HTMLResponse:
    """The confirm box of a route's takeover (admins only; GET requests to the PBS only)."""
    if getattr(request.state, "role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    _route(route_id)
    view = route_view.take_preview(route_id)
    return templates.TemplateResponse(
        request, "_conductor_route_takeover.html",
        common_context(request) | {"rv": view, "next": validate.relative_path(next)},
    )  # fmt: skip


@router.post("/conductor/route/{route_id}/activate")
async def activate_route(request: Request, route_id: int) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        _route(route_id)
        back = validate.relative_path(str(form.get("next") or ""))
        confirmed = f"route:{route_id}" in [str(v) for v in form.getlist("confirm_route")]
        result = route_takeover.take(route_id, settings_actor(request), datetime.now(UTC), confirmed=confirmed)
        if result.busy:
            raise HTTPException(status_code=409, detail=t("takeover.busy"))
        outcome = "ok" if result.ok else ("stopped" if result.failed else "refused")
        if result.ok and result.emergency_pending:
            outcome = "ok_emergency_later"
        return _redirect(_with_query(back, route_takeover=outcome, route=str(route_id)))

    return await _run(handle)


@router.post("/conductor/route/{route_id}/hand-back")
async def hand_back_route(request: Request, route_id: int) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        _route(route_id)
        back = validate.relative_path(str(form.get("next") or ""))
        result = route_takeover.hand_back(route_id, settings_actor(request), datetime.now(UTC))
        if result.busy:
            raise HTTPException(status_code=409, detail=t("takeover.busy"))
        outcome = (
            "hand_back_partial"
            if not result.ok
            else ("handed_back_skipped" if result.skipped or result.changed else "handed_back")
        )
        return _redirect(_with_query(back, route_takeover=outcome, route=str(route_id)))

    return await _run(handle)
