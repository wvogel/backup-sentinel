"""How stylesheets, scripts and the translations reach the browser: compressed, kept for good where their
address changes with a deploy, and the translations as a script of their own instead of inside every page."""

import json
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from app.main import SecurityHeadersMiddleware
from app.web import common, routes_dashboard

ROOT = Path(__file__).resolve().parent.parent
FOR_GOOD = "private, max-age=31536000, immutable"


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    app.include_router(routes_dashboard.router)

    @app.get("/page")
    def page() -> HTMLResponse:
        return HTMLResponse("<p>page</p>")

    return TestClient(app)


def test_a_static_file_linked_with_the_cache_buster_is_kept_for_good() -> None:
    client = _client()
    assert client.get("/static/style.css?v=123").headers["cache-control"] == FOR_GOOD
    assert "cache-control" not in client.get("/static/style.css").headers  # no version: the browser asks again
    assert client.get("/static/nothing.css?v=123").status_code == 404
    assert "cache-control" not in client.get("/static/nothing.css?v=123").headers
    assert client.get("/page").headers["cache-control"] == "no-store"  # pages: never


def test_stylesheets_and_scripts_leave_compressed() -> None:
    client = _client()
    for path in ("/static/style.css?v=1", "/static/js/common.js?v=1", "/i18n/de.js?v=1"):
        response = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert response.headers.get("content-encoding") == "gzip", path
    assert (
        "content-encoding" not in client.get("/static/style.css?v=1", headers={"Accept-Encoding": "identity"}).headers
    )


def test_the_translations_are_a_script_of_their_own() -> None:
    client = _client()
    response = client.get("/i18n/de.js?v=1")
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == FOR_GOOD
    prefix, suffix = "var BSENTINEL_I18N = ", ";\n"
    assert response.text.startswith(prefix) and response.text.endswith(suffix)
    payload = json.loads(response.text[len(prefix) : -len(suffix)])
    assert payload["lang"] == "de" and payload["languages"] == ["en", "de"]
    assert payload["translations"]["conductor.rt_legend_running"] == "bewegt: läuft gerade"
    assert client.get("/i18n/en.js").text != response.text
    assert client.get("/i18n/xx.js").status_code == 404
    assert client.get("/i18n/..%2Fde.js").status_code == 404


def test_no_text_of_the_catalogue_can_end_the_script_or_open_a_tag() -> None:
    with mock.patch.object(common, "get_translations", return_value={"k": "a</script><b>& "}):
        script = common.i18n_script("de")
    assert "<" not in script and ">" not in script and "&" not in script and " " not in script
    assert json.loads(script[len("var BSENTINEL_I18N = ") : -2])["translations"]["k"] == "a</script><b>& "


def test_the_pages_link_the_script_and_carry_no_catalogue() -> None:
    base = (ROOT / "templates" / "base.html").read_text()
    assert '<script src="/i18n/{{ get_language() }}.js?v={{ v }}"></script>' in base
    assert base.index("/i18n/") < base.index("/static/js/i18n.js")  # defined before the script that reads it
    assert "i18n_payload" not in base and "bsentinel-i18n" not in (ROOT / "static/js/i18n.js").read_text()
