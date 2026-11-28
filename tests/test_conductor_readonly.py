"""The conductor package never writes through the API by itself, and its pure
modules do no I/O and read no clock (AST scan of whatever modules exist)."""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "app" / "services" / "conductor"
PURE = {"model.py", "planner.py", "settings.py", "prefill.py", "simulator.py", "validate.py"}
WRITE_NAMES = {"api_send", "api_upload"}
IO_MODULES = ("app.db", "psycopg", "socket", "http", "urllib", "requests", "httpx", "subprocess")
CLOCK_CALLS = {("datetime", "now"), ("datetime", "utcnow"), ("datetime", "today"), ("date", "today"), ("time", "time")}


def _imported(tree):
    """(module, name) per import; `import a.b` gives ("a.b", None)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, None
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node.module or "", alias.name


def _is_under(module, banned):
    return module == banned or module.startswith(banned + ".") or module.startswith(banned + "_")


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return list(reversed(parts))


def problems(source, name):
    """What the scan finds in `source` of the module file `name`."""
    pure = name in PURE
    tree = ast.parse(source, filename=name)
    out = []
    for module, alias in _imported(tree):
        full = f"{module}.{alias}" if alias else module
        if alias in WRITE_NAMES or module.split(".")[-1] in WRITE_NAMES or _is_under(full, "app.services.api_client"):
            out.append(f"imports {full}")
        if pure and any(_is_under(module, m) or _is_under(full, m) for m in IO_MODULES):
            out.append(f"pure module imports {full}")
        if pure and (module, alias) == ("time", "time"):
            out.append("pure module imports time.time")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in WRITE_NAMES:
            out.append(f"uses .{node.attr}")
        if pure and isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            if len(dotted) >= 2 and (dotted[-2], dotted[-1]) in CLOCK_CALLS:
                out.append(f"pure module calls {'.'.join(dotted)}()")
    return out


class ReadOnly(unittest.TestCase):
    def test_conductor_package_never_imports_api_send(self):
        modules = sorted(PACKAGE.glob("*.py"))
        self.assertTrue({p.name for p in modules} >= PURE, "the pure modules exist")
        found = {p.name: problems(p.read_text(), p.name) for p in modules}
        self.assertEqual({k: v for k, v in found.items() if v}, {})

    def test_the_scan_catches_what_it_bans(self):
        cases = {
            "from app.services.api_client import api_send": "imports",
            "from app.services import api_client": "imports",
            "import app.services.api_client as c": "imports",
            "x.api_upload(1)": "uses .api_upload",
            "from app import db": "pure module imports",
            "import app.db_conductor": "pure module imports",
            "import urllib.request": "pure module imports",
            "from http import client": "pure module imports",
            "import subprocess": "pure module imports",
            "from datetime import datetime\ndatetime.now()": "pure module calls",
            "import datetime\ndatetime.datetime.now()": "pure module calls",
            "import time\ntime.time()": "pure module calls",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                found = problems(source, "planner.py")
                self.assertTrue(any(expected in p for p in found), found)
        fine = "from datetime import UTC, datetime\nx = datetime(2026, 1, 1)\nimport app.dbx_none"
        self.assertEqual(problems(fine, "planner.py"), [])
        # Modules outside the pure set may use the DB, never the write API.
        self.assertEqual(problems("from app import db\nimport socket", "page.py"), [])
        self.assertTrue(problems("from app.services.api_client import api_send", "page.py"))
