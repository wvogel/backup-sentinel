"""Every answer names the build, so a page left open across a deploy can tell and load itself anew."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import CACHE_BUSTER
from app.main import app

ROOT = Path(__file__).resolve().parents[1]


def test_an_answer_names_the_build_and_a_static_file_does_not():
    client = TestClient(app)
    assert client.get("/healthz").headers["X-Assets-Version"] == CACHE_BUSTER
    assert "X-Assets-Version" not in client.get("/static/favicon.svg").headers


def test_the_page_carries_its_build_and_the_script_compares():
    assert 'data-assets="{{ v }}"' in (ROOT / "templates/base.html").read_text()
    script = (ROOT / "static/js/common.js").read_text()
    assert "X-Assets-Version" in script and "location.reload()" in script


def test_every_script_and_the_stylesheet_are_linked_with_the_build():
    for page in (ROOT / "templates").glob("*.html"):
        for link in re.findall(r'(?:src|href)="(/static/[^"]+\.(?:js|css)[^"]*)"', page.read_text()):
            assert link.endswith("?v={{ v }}"), f"{page.name}: {link}"
