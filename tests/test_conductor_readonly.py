"""The conductor package never writes through the API by itself, and its pure
modules do no I/O and read no clock (AST scan of whatever modules exist)."""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "app" / "services" / "conductor"
PURE = {"model.py", "planner.py", "settings.py", "prefill.py", "simulator.py", "validate.py"}
WRITE_NAMES = {"api_send", "api_upload"}
IO_MODULES = (
    "app.db",
    "app.services.api_client",
    "app.services.proxmox",
    "app.services.pbs",
    "psycopg",
    "socket",
    "http",
    "urllib",
    "requests",
    "httpx",
    "subprocess",
)
CLOCKS = {
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
    "datetime.datetime.today",
    "datetime.date.today",
    "time.time",
    "time.time_ns",
    "time.monotonic",
    "time.monotonic_ns",
    "time.perf_counter",
    "time.perf_counter_ns",
}
# Without alias information (e.g. a parameter named `datetime`), the last two parts.
CLOCK_TAILS = {tuple(c.split(".")[-2:]) for c in CLOCKS}


def _imports(tree):
    """(module, name, bound name) per import; `import a.b` gives ("a.b", None, "a")."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, None, alias.asname or alias.name.split(".")[0], alias
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node.module or "", alias.name, alias.asname or alias.name, alias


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
    return []


def problems(source, name):
    """What the scan finds in `source` of the module file `name`."""
    pure = name in PURE
    tree = ast.parse(source, filename=name)
    out = []
    bound = {}  # local name -> what it refers to
    for module, imported, local, alias in _imports(tree):
        full = f"{module}.{imported}" if imported else module
        if imported is None:
            bound[local] = module if alias.asname else local
        else:
            bound[local] = full
        if imported == "*":
            out.append(f"import * from {module}")
        if {imported, alias.asname, module.split(".")[-1]} & WRITE_NAMES or _is_under(full, "app.services.api_client"):
            out.append(f"imports {full}")
        if _is_under(module, "importlib") or imported == "importlib":
            out.append(f"imports {full}")
        if pure and any(_is_under(module, m) or _is_under(full, m) for m in IO_MODULES):
            out.append(f"pure module imports {full}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in WRITE_NAMES:
            out.append(f"uses .{node.attr}")
        if isinstance(node, ast.Name) and node.id in WRITE_NAMES | {"__import__"}:
            out.append(f"uses {node.id}")
        if isinstance(node, ast.Constant) and node.value in WRITE_NAMES:
            out.append(f"names {node.value!r}")
        if pure and isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            if not dotted:
                continue
            resolved = ".".join([bound.get(dotted[0], dotted[0]), *dotted[1:]])
            if resolved in CLOCKS or tuple(dotted[-2:]) in CLOCK_TAILS:
                out.append(f"pure module calls {'.'.join(dotted)}() ({resolved})")
    return out


class ReadOnly(unittest.TestCase):
    def test_conductor_package_never_imports_api_send(self):
        modules = sorted(PACKAGE.glob("*.py"))
        self.assertTrue({p.name for p in modules} >= PURE, "the pure modules exist")
        found = {p.name: problems(p.read_text(), p.name) for p in modules}
        self.assertEqual({k: v for k, v in found.items() if v}, {})

    def test_the_scan_catches_what_it_bans(self):
        everywhere = {
            "from app.services.api_client import api_send": "imports",
            "from app.services import api_client": "imports",
            "import app.services.api_client as c": "imports",
            "from x import y as api_send": "imports",
            "x.api_upload(1)": "uses .api_upload",
            "api_send(1)": "uses api_send",
            "getattr(client, 'api_send')": "names 'api_send'",
            "from app.services.api_client import *": "import *",
            "import importlib": "imports importlib",
            "from importlib import import_module": "imports importlib",
            "m = __import__('app.services.api_client')": "uses __import__",
        }
        pure_only = {
            "from app import db": "pure module imports",
            "import app.db_conductor": "pure module imports",
            "from app.services.proxmox import classify_schedule": "pure module imports",
            "from app.services import pbs": "pure module imports",
            "import urllib.request": "pure module imports",
            "from http import client": "pure module imports",
            "import subprocess": "pure module imports",
            "from datetime import datetime\ndatetime.now()": "pure module calls",
            "from datetime import datetime as dt\ndt.now()": "pure module calls",
            "import datetime as d\nd.datetime.utcnow()": "pure module calls",
            "import datetime\ndatetime.datetime.now()": "pure module calls",
            "from datetime import date\ndate.today()": "pure module calls",
            "import time\ntime.time()": "pure module calls",
            "import time as t\nt.monotonic()": "pure module calls",
            "from time import perf_counter as pc\npc()": "pure module calls",
            "from time import time\ntime()": "pure module calls",
        }
        for source, expected in {**everywhere, **pure_only}.items():
            with self.subTest(source=source):
                found = problems(source, "planner.py")
                self.assertTrue(any(expected in p for p in found), found)
        for source, expected in everywhere.items():
            with self.subTest(source=source, module="page.py"):
                self.assertTrue(any(expected in p for p in problems(source, "page.py")))
        fine = (
            "from datetime import UTC, datetime\nx = datetime(2026, 1, 1)\nimport app.dbx_none\nimport time\ntime.sleep"
        )
        self.assertEqual(problems(fine, "planner.py"), [])
        # Modules outside the pure set may use the DB and clocks, never the write API.
        self.assertEqual(
            problems("from app import db\nimport socket\nfrom datetime import datetime\ndatetime.now()", "page.py"), []
        )
