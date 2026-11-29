"""Stage 4: the route switch in the datastore dialog (texts, buttons; active never in the select)."""

from datetime import UTC, datetime, timedelta

import jinja2

from app.i18n import set_language, t
from app.services.conductor import route_view

NOW = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)


def route(mode, **kw):
    return {"id": 3, "mode": mode, "dry_run_since": None, "active_since": None, **kw}


def test_route_switch_offers_take_from_dry_run_without_a_minimum_time() -> None:
    off = route_view.route_switch(route("off"), NOW)
    assert (off["can_set_dry_run"], off["can_take"], off["take_ready"], off["can_hand_back"]) == (True, False, False,
                                                                                                    False)  # fmt: skip
    # operator decision 2026-11-29: no minimum time in Dry-Run (looking at it first is advice)
    young = route_view.route_switch(route("dry_run", dry_run_since=NOW - timedelta(hours=1)), NOW)
    assert young["can_take"] and young["take_ready"] and young["dry_run_hours"] == 1
    ripe = route_view.route_switch(route("dry_run", dry_run_since=NOW - timedelta(hours=25)), NOW)
    assert ripe["take_ready"] and ripe["preview_url"] == "/conductor/route/3/activate-preview"


def _render(sw) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader("templates"), autoescape=True)
    env.globals["t"] = t
    env.filters.setdefault("urlencode", lambda v: "&".join(f"{k}={x}" for k, x in v.items()))
    template = env.get_template("_conductor_route_switch.html")
    return template.render(route={"switch": sw, "label": "pbs-berlin/nas-a → pbs-frankfurt/nas-off"},
                           dom_id="ds1", cluster={"slug": "pve-berlin"})  # fmt: skip


def test_route_box_has_text_labels_and_no_active_option_in_the_select() -> None:
    set_language("de")
    sw = route_view.route_switch(route("dry_run", dry_run_since=NOW - timedelta(hours=30)), NOW)
    html = _render(sw)
    assert "<legend>" in html and 'value="active"' not in html
    assert 'value="dry_run" selected' in html and "Dry-Run" in html and "Trockenlauf" not in html
    assert 'aria-label="' in html and "Aktiv schalten" in html
    assert 'data-takeover-open="conductor-route-take-ds1-r3"' in html


def test_an_active_route_shows_hand_back_and_no_select(monkeypatch) -> None:
    from app import db

    monkeypatch.setattr(db, "open_own_tasks", lambda: [{"kind": "sync", "route_id": 3}])
    monkeypatch.setattr(db, "list_route_jobs", lambda *a, **k: [])
    sw = route_view.route_switch(route("active", active_since=NOW - timedelta(days=1)), NOW)
    assert sw["own_running"] == 1 and sw["can_hand_back"] and not sw["can_set_dry_run"]
    html = _render(sw)
    assert "<select" not in html and "/conductor/route/3/hand-back" in html
