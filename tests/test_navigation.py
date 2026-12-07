"""The header shows three labelled main areas; notifications and settings stay icons."""

import re
from types import SimpleNamespace

from jinja2 import ChoiceLoader, DictLoader

from app.i18n import get_language, set_language
from app.web.common import templates

CHILD = '{% extends "base.html" %}{% block content %}x{% endblock %}'


def _render(path: str, lang: str = "en", **extra) -> str:
    saved = get_language()
    set_language(lang)
    try:
        env = templates.env.overlay(loader=ChoiceLoader([DictLoader({"child.html": CHILD}), templates.env.loader]))
        ctx = {"request": SimpleNamespace(url=SimpleNamespace(path=path)), "role": "admin", "v": "t"}
        ctx.update(extra)
        return env.get_template("child.html").render(**ctx)
    finally:
        set_language(saved)


def test_three_labelled_areas():
    html = _render("/")
    for label in ("Backup", "Restore", "Reports"):
        assert f'<span class="nav-label">{label}</span>' in html


def test_german_labels():
    html = _render("/", lang="de")
    for label in ("Backup", "Restore", "Berichte"):
        assert f'<span class="nav-label">{label}</span>' in html


def test_active_area():
    assert re.search(r'header-nav-area is-active[^>]*href="/restore"', _render("/restore"))
    assert re.search(r'header-nav-area is-active[^>]*href="/"', _render("/"))
    assert re.search(r'header-nav-area is-active[^>]*href="/"', _render("/clusters/x"))
    assert re.search(r'header-nav-area is-active[^>]*href="/reports"', _render("/reports"))


def test_bell_and_gear_stay_icons():
    html = _render("/")
    for href in ("/notifications", "/settings"):
        anchor = re.search(rf'<a[^>]*href="{href}"[^>]*>.*?</a>', html, re.S)
        assert anchor, href
        assert "nav-label" not in anchor.group(0)


def test_conductor_state_hook_renders_nothing_when_undefined():
    assert "conductor-" not in _render("/")
    assert "conductor-ok" in _render("/", conductor_state="ok")


def test_dry_run_marker_on_the_backup_area():
    html = _render("/clusters/x", conductor_state="dry_run")
    anchor = re.search(r'<a class="header-nav-area[^"]*conductor-dry_run"[^>]*>', html)
    assert anchor, html
    assert 'href="/"' in anchor.group(0)
    assert 'data-tooltip="Overview · Dry run active"' in anchor.group(0)
    assert "Dry-Run aktiv" in _render("/", lang="de", conductor_state="dry_run")


def test_conductor_state_from_the_modes():
    from unittest import mock

    from app.services.conductor import switch_view
    from app.web import common

    # nothing of Backup Sentinel's own runs and no switch is set: whatever an earlier test left in the database
    quiet = mock.patch.object(switch_view, "nav_state", return_value="")
    with quiet, mock.patch.object(common, "_dry_run_active", return_value=True):
        assert common._conductor_state() == "dry_run"
    with quiet, mock.patch.object(common, "_dry_run_active", return_value=False):
        assert common._conductor_state() == ""
    with quiet, mock.patch.object(common, "_dry_run_active", side_effect=RuntimeError("db down")):
        assert common._conductor_state() == ""
