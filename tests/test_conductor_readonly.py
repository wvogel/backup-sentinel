"""The conductor package never writes through the API by itself, and its pure
modules do no I/O and read no clock (AST scan of whatever modules exist).

The scan is name-based: a tripwire against the obvious ways in (imports,
names, attributes, string constants), not a sandbox. Code determined to hide
a call (e.g. building the name at runtime) gets past it."""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "app" / "services" / "conductor"
PURE = {
    "model.py",
    "planner.py",
    "settings.py",
    "prefill.py",
    "simulator.py",
    "validate.py",
    "job_retention.py",
    # --- stage 4: offsite ---
    "offsite_ids.py",
    # --- end stage 4 ---
}
WRITE_NAMES = {"api_send", "api_upload"}
# The TWO conductor modules that write may use `api_send` (imported from the API client, nothing else of the
# write names): pbs_write.py (to a PBS) and pve_write.py (task 9d: PVE's own retention, two calls, one
# parameter); every other module of the package is scanned for it.
WRITER_MODULE = "pbs_write.py"
PVE_WRITER_MODULE = "pve_write.py"
WRITER_MODULES = {WRITER_MODULE, PVE_WRITER_MODULE}
WRITER_MAY_USE = {"api_send"}
# The observer reads; from the API client a non-pure module may take only these
# two: the error type and the context that quietens read logging. Never the
# module itself, never a function that sends.
API_CLIENT_READ_ONLY = {"app.services.api_client.APIError", "app.services.api_client.quiet_reads"}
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
CLOCK_NAMES = {c.rsplit(".", 1)[1] for c in CLOCKS if c.startswith("time.")}  # from time import ...
DYNAMIC = {"__import__", "exec", "eval", "compile", "resolve_name"}  # code from strings
DYNAMIC_ATTRS = {"__import__", "resolve_name"}  # `re.compile` is fine; `builtins.compile` is not
PURE_IO_NAMES = {"open"}
PURE_IO_ATTRS = {("os", "system"), ("os", "popen")}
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
    may = WRITER_MAY_USE if name in WRITER_MODULES else set()
    write_names = WRITE_NAMES - may
    allowed_full = {f"app.services.api_client.{n}" for n in may}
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
        if {imported, alias.asname, module.split(".")[-1]} & write_names or (
            _is_under(full, "app.services.api_client") and (pure or full not in API_CLIENT_READ_ONLY | allowed_full)
        ):
            out.append(f"imports {full}")
        if imported in may and module != "app.services.api_client":
            out.append(f"imports {full} (not from the API client)")
        if _is_under(module, "importlib") or imported == "importlib" or imported in DYNAMIC:
            out.append(f"imports {full}")
        if pure and module == "time" and imported in CLOCK_NAMES:
            out.append(f"pure module imports clock {full}")
        if pure and any(_is_under(module, m) or _is_under(full, m) for m in IO_MODULES):
            out.append(f"pure module imports {full}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and (
            node.attr in write_names | DYNAMIC_ATTRS
            or (node.attr in DYNAMIC and _dotted(node.value) in (["builtins"], ["__builtins__"]))
        ):
            out.append(f"uses .{node.attr}")
        if isinstance(node, ast.Name) and node.id in write_names | DYNAMIC:
            out.append(f"uses {node.id}")
        if isinstance(node, ast.Constant) and node.value in write_names:
            out.append(f"names {node.value!r}")
        if not pure:
            continue
        if isinstance(node, ast.Name) and node.id in PURE_IO_NAMES:
            out.append(f"pure module uses {node.id}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("create_subprocess_"):
            out.append(f"pure module uses .{node.attr}")
        # Any reference to a clock, called or not (default_factory=datetime.now, f = time.time).
        if isinstance(node, ast.Attribute | ast.Name):
            dotted = _dotted(node)
            if not dotted:
                continue
            resolved = ".".join([bound.get(dotted[0], dotted[0]), *dotted[1:]])
            if resolved in CLOCKS or (len(dotted) >= 2 and tuple(dotted[-2:]) in CLOCK_TAILS):
                out.append(f"pure module references {'.'.join(dotted)} ({resolved})")
            if len(dotted) >= 2 and tuple(dotted[-2:]) in PURE_IO_ATTRS:
                out.append(f"pure module uses {'.'.join(dotted)}")
    return out


class ReadOnly(unittest.TestCase):
    def test_conductor_package_never_imports_api_send(self):
        modules = sorted(PACKAGE.rglob("*.py"))  # recursive: a sub-package cannot hide
        self.assertTrue({p.name for p in modules} >= PURE, "the pure modules exist")
        found = {p.name: problems(p.read_text(), p.name) for p in modules}
        self.assertEqual({k: v for k, v in found.items() if v}, {})

    def test_only_pbs_write_may_send(self):
        send = "from app.services.api_client import APIError, api_send\napi_send('POST', 'u', 'p', 'h')"
        # the writer modules are accepted ...
        self.assertEqual(problems(send, WRITER_MODULE), [])
        self.assertEqual(problems(send, PVE_WRITER_MODULE), [])
        # ... and ONLY it: the same source in any other conductor module is reported, observer.py included
        for name in (
            "observer.py", "dryrun.py", "page.py", "pbs_writer.py", "planner.py", "x_pbs_write.py", "pve_retention.py",
            "pve_prune.py", "pve_writer.py",
        ):  # fmt: skip
            with self.subTest(module=name):
                found = problems(send, name)
                self.assertTrue(any("imports" in p for p in found), found)
                self.assertTrue(any("uses api_send" in p for p in found), found)
        # the writer may not widen itself: uploads, the module itself, a look-alike import stay reported
        for source in (
            "from app.services.api_client import api_upload",
            "from app.services import api_client",
            "from somewhere_else import api_send",
            "import app.services.api_client as c\nc.api_upload(1)",
        ):
            with self.subTest(source=source):
                self.assertTrue(problems(source, WRITER_MODULE), source)
                self.assertTrue(problems(source, PVE_WRITER_MODULE), source)
        # the real package: the writer exists, and the package scan passes with it and finds api_send nowhere else
        real = {p.name for p in PACKAGE.rglob("*.py")}
        self.assertTrue(WRITER_MODULES <= real)
        sending = {
            p.name for p in PACKAGE.rglob("*.py") if "api_send" in _all_names(ast.parse(p.read_text(encoding="utf-8")))
        }
        self.assertEqual(sending, WRITER_MODULES)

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
            "import builtins\nbuiltins.__import__('x')": "uses .__import__",
            "__builtins__.__import__('x')": "uses .__import__",
            "exec('x')": "uses exec",
            "eval('1')": "uses eval",
            "import builtins\nbuiltins.exec('x')": "uses .exec",
            "compile('1', 'f', 'eval')": "uses compile",
            "import pkgutil\npkgutil.resolve_name('app.services.api_client:api_send')": "uses .resolve_name",
            "from pkgutil import resolve_name": "imports pkgutil.resolve_name",
        }
        pure_only = {
            "from app import db": "pure module imports",
            "import app.db_conductor": "pure module imports",
            "from app.services.proxmox import classify_schedule": "pure module imports",
            "from app.services import pbs": "pure module imports",
            "import urllib.request": "pure module imports",
            "from http import client": "pure module imports",
            "import subprocess": "pure module imports",
            "from datetime import datetime\ndatetime.now()": "pure module references",
            "from datetime import datetime as dt\ndt.now()": "pure module references",
            "import datetime as d\nd.datetime.utcnow()": "pure module references",
            "import datetime\ndatetime.datetime.now()": "pure module references",
            "from datetime import date\ndate.today()": "pure module references",
            "import time\ntime.time()": "pure module references",
            "import time as t\nt.monotonic()": "pure module references",
            "from time import perf_counter as pc\npc()": "pure module references",
            "from time import time\ntime()": "pure module",
            "from time import monotonic": "pure module imports clock",
            "from dataclasses import field\nfrom datetime import datetime\nx = field(default_factory=datetime.now)": (
                "pure module references"
            ),
            "import time\nf = time.time": "pure module references",
            "import time\nf = time.perf_counter": "pure module references",
            "open('f')": "pure module uses open",
            "import os\nos.system('ls')": "pure module uses os.system",
            "import asyncio\nasyncio.create_subprocess_exec('ls')": "pure module uses .create_subprocess_exec",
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
            "\nimport re\nre.compile('x')\ny = datetime.min"
        )
        self.assertEqual(problems(fine, "planner.py"), [])
        # Modules outside the pure set may use the DB and clocks, never the write API.
        self.assertEqual(
            problems("from app import db\nimport socket\nfrom datetime import datetime\ndatetime.now()", "page.py"), []
        )


# What the observer and the dry run read through: GET helpers only. These read
# paths live partly outside the conductor package, so they get their own check.
SERVICES = PACKAGE.parent
READ_PATHS = ["conductor/observer.py", "conductor/dryrun.py", "pbs.py", "proxmox.py", "proxmox_progress.py"]
READ_PATH_WRITERS = WRITE_NAMES | {"_send_body"}


def _all_names(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            found |= {alias.name for alias in node.names}
            found.add(node.module or "")
        elif isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
    return found


class ReadPaths(unittest.TestCase):
    def test_observer_and_its_read_paths_never_write(self):
        for relative in READ_PATHS:
            names = _all_names(ast.parse((SERVICES / relative).read_text(encoding="utf-8")))
            self.assertFalse(names & READ_PATH_WRITERS, f"{relative} uses {sorted(names & READ_PATH_WRITERS)}")
            self.assertFalse(
                any("restore_server" in n or "restore_orchestrator" in n for n in names),
                f"{relative} reaches the restore host code",
            )


# Files that may name a write function of the API client: the client itself and the restore code
# (files named restore_*: the restore test is the one place that sends to PVE/PBS, on the user's start).
# and the one conductor module that writes to a PBS (app/services/conductor/pbs_write.py, exactly that path).
# Nothing else under app/services or app/web (the sync, the routes, the pages) may.
WRITE_ALLOWED = {"api_client.py"}


# The conductor modules that write to a PBS and to PVE (exactly these files, not any file of that name elsewhere).
WRITE_ALLOWED_PATHS = {PACKAGE / WRITER_MODULE, PACKAGE / PVE_WRITER_MODULE}


def _may_write(path):
    return path.name in WRITE_ALLOWED or path.name.startswith("restore_") or path in WRITE_ALLOWED_PATHS


class WholeAppScan(unittest.TestCase):
    def test_only_the_api_client_the_restore_code_and_pbs_write_name_a_write_function(self):
        app = SERVICES.parent
        files = sorted([*SERVICES.rglob("*.py"), *(app / "web").rglob("*.py")])
        self.assertIn(PACKAGE / "observer.py", files)
        offenders = {}
        for path in files:
            if _may_write(path):
                continue
            names = _all_names(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
            if names & READ_PATH_WRITERS:
                offenders[str(path.relative_to(app))] = sorted(names & READ_PATH_WRITERS)
        self.assertEqual(offenders, {})

    def test_the_scan_sees_a_stray_writer(self):
        stray = ast.parse("from app.services import api_client\napi_client.api_send(1)")
        self.assertTrue(_all_names(stray) & READ_PATH_WRITERS)
        self.assertFalse(_may_write(Path("app/web/sync.py")))
        self.assertTrue(_may_write(Path("app/services/restore_server.py")))
        self.assertTrue(_may_write(PACKAGE / WRITER_MODULE))
        self.assertTrue(_may_write(PACKAGE / PVE_WRITER_MODULE))
        # no other conductor module, and no file of that name elsewhere
        self.assertFalse(_may_write(PACKAGE / "observer.py"))
        self.assertFalse(_may_write(PACKAGE.parent.parent / "web" / WRITER_MODULE))
        self.assertFalse(_may_write(PACKAGE.parent.parent / "web" / PVE_WRITER_MODULE))
        self.assertFalse(_may_write(PACKAGE / "pve_retention.py"))

    def test_a_stray_api_send_in_another_conductor_module_is_reported(self):
        stray = ast.parse("from app.services import api_client\napi_client.api_send(1)")
        self.assertTrue(_all_names(stray) & READ_PATH_WRITERS)
        self.assertFalse(_may_write(PACKAGE / "observer.py"))


# Who may use the writer at all. A write THROUGH pbs_write is as much a write as api_send itself, so any
# reference to it (an import of the module or from it, relative or absolute, an attribute, the name as a
# string) is reported everywhere in app/services and app/web except in these files.
PBS_WRITE_USERS = {
    PACKAGE / "executor.py",  # stage 2, task 8: starts, prunes, aborts own verifies
    PACKAGE / "takeover.py",  # stage 2, task 9: disables and restores the jobs it takes over
    PACKAGE / "emergency.py",  # stage 2, task 10: creates, pushes and deletes its own emergency prune jobs
    PACKAGE / "job_tidy.py",  # deletes jobs that are off on a conducted datastore; its own note verify job
    # --- stage 4: offsite ---
    PACKAGE / "sync_exec.py",  # prepares, runs and aborts Backup Sentinel's own pulls; deletes idle own slot jobs
    PACKAGE / "emergency_sync.py",  # creates, pushes and deletes a route's emergency sync job
    PACKAGE / "route_takeover.py",  # removes and restores the schedule of a route's sync jobs; slot 0
    # --- end stage 4 ---
}


def _docstrings(tree):
    """The docstring nodes of the module, its classes and functions (prose may mention the writer)."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                found.add(id(first.value))
    return found


def writer_refs(source, word, filename="<src>"):
    """Every reference to the writer module `word` (`pbs_write` / `pve_write`) in `source` (docstrings left out)."""
    found = []
    tree = ast.parse(source, filename=filename)
    prose = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if word in a.name or word in (a.asname or "")]
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            if word in module:
                found.append(f"from {module} import ...")
            found += [f"from {module} import {a.name}" for a in node.names if word in a.name]
        elif isinstance(node, ast.Name) and word in node.id:
            found.append(f"uses {node.id}")
        elif isinstance(node, ast.Attribute) and word in node.attr:
            found.append(f"uses .{node.attr}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and word in node.value
            and id(node) not in prose
        ):
            found.append(f"names {word!r}")
    return found


def pbs_write_refs(source, filename="<src>"):
    return writer_refs(source, "pbs_write", filename)


def _may_use_pbs_write(path):
    return path in PBS_WRITE_USERS or path == PACKAGE / WRITER_MODULE


class WriterUsers(unittest.TestCase):
    def test_only_the_listed_modules_reference_pbs_write(self):
        app = SERVICES.parent
        files = sorted(app.rglob("*.py"))  # all of app/, not only services and web
        self.assertIn(PACKAGE / "executor.py", files)
        offenders = {}
        for path in files:
            if _may_use_pbs_write(path):
                continue
            refs = pbs_write_refs(path.read_text(encoding="utf-8"), str(path))
            if refs:
                offenders[str(path.relative_to(app))] = refs
        self.assertEqual(offenders, {})
        self.assertTrue(pbs_write_refs((PACKAGE / "executor.py").read_text(encoding="utf-8")), "the executor uses it")

    def test_every_way_of_reaching_the_writer_is_reported(self):
        for source in (
            "from app.services.conductor import pbs_write\npbs_write.prune_group(1)",
            "from .pbs_write import abort_task",
            "from . import pbs_write",
            "import app.services.conductor.pbs_write as w",
            "from app.services.conductor.pbs_write import start_gc as go",
            "import importlib\nimportlib.import_module('app.services.conductor.pbs_write')",
            "from app.services import conductor\nconductor.pbs_write.start_gc(1)",
        ):
            with self.subTest(source=source):
                self.assertTrue(pbs_write_refs(source), source)
        self.assertEqual(pbs_write_refs("from app.services.conductor import observer\nobserver.observe(1)"), [])
        # prose may name it; code may not
        documented = (
            '"""Module: the executor uses pbs_write."""\n'
            'class A:\n    """Not pbs_write."""\n'
            'def f():\n    """Calls nothing of pbs_write."""\n    return 1\n'
        )
        self.assertEqual(pbs_write_refs(documented), [])
        self.assertTrue(pbs_write_refs('def f():\n    """Doc."""\n    return "pbs_write"\n'))
        self.assertTrue(pbs_write_refs('X = 1\n"pbs_write"\n'))  # a bare string that is no docstring

    def test_a_reference_outside_the_allow_list_is_an_offender(self):
        # observer, dry run, page, readiness, light, a pure module and app/web may not use it
        for path in (
            PACKAGE / "observer.py",
            PACKAGE / "dryrun.py",
            PACKAGE / "page.py",
            PACKAGE / "readiness.py",
            PACKAGE / "light.py",
            PACKAGE / "planner.py",
            PACKAGE / "sub" / "executor.py",
            SERVICES.parent / "web" / "sync.py",
            SERVICES.parent / "web" / "executor.py",
            SERVICES.parent / "db_conductor.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(_may_use_pbs_write(path))
        self.assertTrue(_may_use_pbs_write(PACKAGE / "executor.py"))
        for source in ("from app.services.conductor import pbs_write", "from .pbs_write import abort_task"):
            self.assertTrue(pbs_write_refs(source, "observer.py"))
            self.assertTrue(pbs_write_refs(source, "planner.py"))
            self.assertTrue(pbs_write_refs(source, "app/web/sync.py"))


# Who may use the PVE writer (task 9d): the service module of the two routes "In PVE abstellen" and
# "PVE-Aufbewahrung wiederherstellen" and (stage 3) the three backup modules: starting and aborting own backups,
# the cluster's takeover and hand-back, Backup Sentinel's own emergency backup jobs. Exactly these paths (asserted by
# path, a file that does not exist yet is no exception). Any other reference anywhere in app/ is reported.
PVE_RETENTION_USER = PACKAGE / "pve_retention.py"
PVE_BACKUP_USERS = {PACKAGE / "backup_exec.py", PACKAGE / "cluster_takeover.py", PACKAGE / "emergency_backup.py"}
PVE_FLEECING_USER = PACKAGE / "fleecing_storage.py"  # v4.20.0: preallocation=off on a fleecing storage, on a click
PVE_WRITE_USERS = {PVE_RETENTION_USER, PVE_FLEECING_USER, *PVE_BACKUP_USERS}


def pve_write_refs(source, filename="<src>"):
    return writer_refs(source, "pve_write", filename)


class PveWriterUsers(unittest.TestCase):
    def test_only_the_retention_service_references_pve_write(self):
        app = SERVICES.parent
        offenders = {}
        for path in sorted(app.rglob("*.py")):
            if path in PVE_WRITE_USERS or path == PACKAGE / PVE_WRITER_MODULE:
                continue
            refs = pve_write_refs(path.read_text(encoding="utf-8"), str(path))
            if refs:
                offenders[str(path.relative_to(app))] = refs
        self.assertEqual(offenders, {})
        self.assertTrue(pve_write_refs(PVE_RETENTION_USER.read_text(encoding="utf-8")), "the retention service uses it")

    def test_backup_modules_are_the_only_new_pve_writer_users(self):
        self.assertEqual(PVE_WRITE_USERS - {PVE_RETENTION_USER, PVE_FLEECING_USER}, PVE_BACKUP_USERS)
        for name in ("backup_exec.py", "cluster_takeover.py", "emergency_backup.py"):
            self.assertIn(PACKAGE / name, PVE_WRITE_USERS)
        for path in (
            PACKAGE / "executor.py",
            PACKAGE / "planner.py",
            PACKAGE / "observer.py",
            PACKAGE / "engine.py",
            PACKAGE / "readiness.py",
            PACKAGE / "readiness_backup.py",
            PACKAGE / "job_options.py",
            SERVICES.parent / "web" / "routes_conductor_backup.py",
            SERVICES / "pve_tasks.py",
            PACKAGE / "sub" / "backup_exec.py",
        ):
            with self.subTest(path=path):
                self.assertNotIn(path, PVE_WRITE_USERS)

    def test_every_way_of_reaching_the_pve_writer_is_reported(self):
        for source in (
            "from app.services.conductor import pve_write\npve_write.storage_keep_all(1, 'x')",
            "from .pve_write import job_keep_all",
            "from . import pve_write",
            "import app.services.conductor.pve_write as w",
            "import importlib\nimportlib.import_module('app.services.conductor.pve_write')",
        ):
            with self.subTest(source=source):
                self.assertTrue(pve_write_refs(source), source)
                self.assertEqual(pbs_write_refs(source), [])

    def test_the_writers_do_not_reach_each_other(self):
        pve = (PACKAGE / PVE_WRITER_MODULE).read_text(encoding="utf-8")
        pbs = (PACKAGE / WRITER_MODULE).read_text(encoding="utf-8")
        self.assertEqual(pbs_write_refs(pve), [])
        self.assertEqual(pve_write_refs(pbs), [])
        self.assertNotIn(PACKAGE / PVE_WRITER_MODULE, PBS_WRITE_USERS)


class BothStagesWriters(unittest.TestCase):
    """After the merge of stage 3 (backups on PVE) and stage 4 (pulls on PBS): the two allow-lists hold exactly
    both stages' writers - each listed file exists and really uses its writer (no stale allowance), and the
    stage-3 modules never reach the PBS writer nor the stage-4 modules the PVE writer."""

    STAGE3 = frozenset({"backup_exec.py", "cluster_takeover.py", "emergency_backup.py"})
    STAGE4 = frozenset({"sync_exec.py", "emergency_sync.py", "route_takeover.py"})

    def test_the_allow_lists_are_exactly_both_stages_writers(self):
        self.assertEqual(
            {p.name for p in PBS_WRITE_USERS},
            {"executor.py", "takeover.py", "emergency.py", "job_tidy.py", *self.STAGE4},
        )
        self.assertEqual({p.name for p in PVE_WRITE_USERS}, {"pve_retention.py", "fleecing_storage.py", *self.STAGE3})
        self.assertFalse({p.name for p in PBS_WRITE_USERS} & self.STAGE3)
        self.assertFalse({p.name for p in PVE_WRITE_USERS} & self.STAGE4)

    def test_every_allowed_writer_exists_and_uses_its_writer(self):
        for path in PBS_WRITE_USERS:
            with self.subTest(path=path.name):
                self.assertTrue(pbs_write_refs(path.read_text(encoding="utf-8"), str(path)))
        for path in PVE_WRITE_USERS:
            with self.subTest(path=path.name):
                self.assertTrue(pve_write_refs(path.read_text(encoding="utf-8"), str(path)))
