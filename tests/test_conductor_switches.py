"""The operator's switches through the whole chain: the real engine tick (real observer, planner, executor) on
fake PBS, the emergency push, the PBS light and the nav marker (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock
from urllib.parse import quote

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from fake_pbs import FakePbs
from jinja2 import ChoiceLoader, DictLoader
from test_conductor_executor import AUTHID, DS, GC, HOST, NOW, STORE, ExecutorTestCase

from app import db
from app.i18n import get_language, set_language
from app.services.conductor import emergency, engine, executor, observer, page, switch_view
from app.services.conductor.model import Datastore, State, Task
from app.web import common
from app.web.common import templates

HOST2 = "pbs-hamburg.example.com"
STORE2 = "nas-b"
WHO = "alice@example.com"


def setUpModule() -> None:
    db.init_db()


class SwitchTestCase(ExecutorTestCase):
    """Two PBS, a datastore each in mode `active` with a retention row (as a takeover writes them), two groups
    of five daily snapshots on each."""

    def setUp(self) -> None:
        super().setUp()
        emergency.reset()
        self.conn_id2 = db.upsert_pbs_connection(
            self.cid,
            {
                "name": "pbs-hamburg",
                "api_url": f"https://{HOST2}:8007",
                "api_token_id": AUTHID,
                "api_token_secret": "s",
            },
        )
        self.conn_id2 = next(c["id"] for c in db.list_pbs_connections(self.cid) if c["name"] == "pbs-hamburg")
        self.fake2 = FakePbs(HOST2)
        self.fake2.now = NOW
        self.fake2.add_datastore(STORE2)
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake2.patch(patcher)
        for host, store in ((HOST, STORE), (HOST2, STORE2)):
            db.set_conductor_datastore(host, store, mode="active", active_since=NOW - timedelta(days=1))
            db.set_conductor_namespace(host, store, "", {"keep-daily": 30, "keep-monthly": 6}, None)
        for fake, store in ((self.fake, STORE), (self.fake2, STORE2)):
            fake.datastores[store]["gc"] = {
                "last-run-endtime": int((NOW - timedelta(days=6, hours=23, minutes=58)).timestamp()),
                "last-run-state": "OK",
            }
            for backup_id in ("100", "101"):
                for days in range(5, 0, -1):
                    fake.add_snapshot(store, "vm", backup_id, NOW - timedelta(days=days, hours=-1))
        mock.patch.object(observer, "running_backups", return_value=({}, set())).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.clean)

    @staticmethod
    def clean() -> None:
        """Leave no switch or own task behind for the next test module."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_switches, conductor_tasks, conductor_datastore RESTART IDENTITY CASCADE")
            conn.commit()

    def tick(self, now: datetime) -> None:
        for fake, store, conn_id in ((self.fake, STORE, self.conn_id), (self.fake2, STORE2, self.conn_id2)):
            fake.now = now
            rows = [
                {
                    "backup_type": s["backup-type"],
                    "backup_id": s["backup-id"],
                    "backup_time": s["backup-time"],
                    "verify_state": (s.get("verification") or {}).get("state"),
                    "verify_upid": (s.get("verification") or {}).get("upid"),
                    "encrypted": False,
                }
                for s in fake.datastores[store]["snapshots"]
            ]
            db.replace_pbs_snapshots(conn_id, {(store, ""): rows})
        observer.invalidate()
        engine.tick(now, act=executor.act)

    def sw(self, scope: str, key: str, state: str, minutes: int | None = None) -> None:
        db.set_switch(scope, key, state, NOW + timedelta(minutes=minutes) if minutes else None, WHO)

    def started(self, fake: FakePbs) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _d in fake.calls if m == "POST" and p.startswith("/admin/datastore/")]

    def deleted(self, fake: FakePbs) -> list[str]:
        return [p for m, p, _d in fake.calls if m == "DELETE"]

    def open_own(self, kind: str) -> list[dict]:
        return [r for r in self.own() if r["kind"] == kind and r["ended_at"] is None]

    def pushed(self) -> int:
        return len(self.fake.jobs["prune"])


class PauseTests(SwitchTestCase):
    def test_pause_starts_nothing_keeps_running_and_still_pushes(self) -> None:
        self.tick(NOW)  # both PBS: a verify and a prune each
        verify_rows = self.open_own("verify")
        self.assertEqual(len(verify_rows), 2)
        calls = len(self.fake.calls)
        self.sw("global", "", "pause", 60)
        self.fake.advance(minutes=1)
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.own()), 4)  # nothing new
        self.assertEqual(self.deleted(self.fake) + self.deleted(self.fake2), [])  # nothing aborted
        self.assertEqual(len(self.open_own("verify")), 2)  # the running verifies keep running
        self.assertEqual([m for m, _p, _d in self.fake.calls[calls:] if m != "GET"], [])
        self.assertEqual(self.pushed(), 0)
        emergency.push(NOW + timedelta(minutes=1))
        self.assertEqual(self.pushed(), 1)  # a pause still pushes the emergency job

    def test_pause_expires_by_itself(self) -> None:
        self.sw("global", "", "pause", 5)
        self.tick(NOW)
        self.assertEqual(self.own(), [])
        self.tick(NOW + timedelta(minutes=4))
        self.assertEqual(self.own(), [])
        self.tick(NOW + timedelta(minutes=6))  # nobody did anything: the limit passed
        self.assertTrue(self.started(self.fake))
        self.assertTrue(self.started(self.fake2))
        self.assertEqual(len(db.list_switches()), 1)  # the row is not deleted on read
        self.assertEqual(switch_view.global_switch(db.list_switches(), NOW + timedelta(minutes=6))["state"], "running")


class StopTests(SwitchTestCase):
    def test_stop_aborts_own_verify_once_not_gc(self) -> None:
        self.act_gc_and_verify()  # an own GC and an own verify run on the first PBS
        gc_upid = self.open_own("gc")[0]["upid"]
        verify_upid = self.open_own("verify")[0]["upid"]
        self.fake.calls.clear()
        self.sw("global", "", "stop")
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.deleted(self.fake)), 1)
        self.assertIn(quote(verify_upid, safe=""), self.deleted(self.fake)[0])
        self.assertNotIn(quote(gc_upid, safe=""), "".join(self.deleted(self.fake)))
        self.assertEqual(len(self.open_own("gc")), 1)
        self.tick(NOW + timedelta(minutes=2))  # the verify is gone: not aborted again, the GC still runs
        self.tick(NOW + timedelta(minutes=3))
        self.assertEqual(len(self.deleted(self.fake)), 1)
        self.assertEqual(len(self.open_own("gc")), 1)
        self.assertEqual(self.started(self.fake), [])
        self.assertEqual(self.started(self.fake2), [])  # nothing new anywhere

    def test_stop_skips_the_emergency_push_and_pause_does_not(self) -> None:
        self.sw("global", "", "stop")
        emergency.push(NOW)
        self.assertEqual(self.pushed(), 0)
        db.clear_switch("global", "")
        self.sw("global", "", "pause", 60)
        emergency.push(NOW)
        self.assertEqual(self.pushed(), 1)

    def test_continue_resumes_starts_and_the_push(self) -> None:
        self.sw("global", "", "stop")
        self.tick(NOW)
        emergency.push(NOW)
        self.assertEqual((self.own(), self.pushed()), ([], 0))
        db.clear_switch("global", "")
        self.tick(NOW + timedelta(minutes=1))
        self.assertTrue(self.started(self.fake))
        emergency.push(NOW + timedelta(minutes=1))
        self.assertEqual(self.pushed(), 1)


class MaintenanceTests(SwitchTestCase):
    def test_maintenance_holds_only_that_pbs(self) -> None:
        self.sw("pbs", HOST, "maintenance", 120)
        self.tick(NOW)
        self.assertEqual(self.started(self.fake), [])  # nothing new on the PBS in maintenance
        self.assertTrue(self.started(self.fake2))  # another PBS is unaffected
        self.assertEqual({r["pbs_host"] for r in self.own()}, {HOST2})
        emergency.push(NOW)
        self.assertEqual(self.pushed(), 1)  # the push continues
        db.clear_switch("pbs", HOST)
        self.tick(NOW + timedelta(minutes=1))
        self.assertTrue(self.started(self.fake))


class LightTests(SwitchTestCase):
    """The light dialog of a PBS in maintenance, from the last tick."""

    TOPOLOGY: ClassVar[dict] = {"columns": [[{"conn_id": 1, "server": "pbs-frankfurt"}]]}

    def lights(self, obs_state: State, now: datetime = NOW) -> dict:
        engine._set_last((observer.Observation(obs_state, gc_est_s={DS: 1800}, verify_est_s={}), []))
        return page.lights(self.TOPOLOGY, {1: HOST}, now)

    def state(self, *tasks: Task) -> State:
        ds = Datastore(DS, "active", False, 7, 30, NOW - timedelta(days=1), True)
        return State(now=NOW, datastores=(ds,), tasks=tuple(tasks))

    def gc_task(self, started: datetime) -> Task:
        return Task(kind="gc", ds=DS, ns="", group="", node="", src=None, started=started, ours=False, upid="u1")

    def test_free_now_when_nothing_runs(self) -> None:
        self.sw("pbs", HOST, "maintenance", 120)
        light = self.lights(self.state())[1]
        self.assertTrue(light["maintenance"])
        self.assertEqual(light["free_line"], "Jetzt frei: nichts läuft mehr.")
        self.assertIn("Wartung", light["aria"])

    def test_free_from_is_the_longest_estimate_only_when_all_have_one(self) -> None:
        self.sw("pbs", HOST, "maintenance", 120)
        light = self.lights(self.state(self.gc_task(NOW - timedelta(minutes=10))))[1]
        clock = (NOW + timedelta(minutes=20)).astimezone(page.APP_TIMEZONE).strftime("%H:%M")
        self.assertEqual(light["free_line"], f"Frei ab ca. {clock} (Schätzung nach dem letzten Lauf)")
        backup = Task(kind="backup", ds=DS, ns="", group="vm/1", node="", src=None, started=NOW, ours=False, upid="u2")
        light = self.lights(self.state(self.gc_task(NOW - timedelta(minutes=10)), backup))[1]
        self.assertEqual(light["free_line"], "Wann es frei wird, lässt sich nicht abschätzen.")

    def test_no_maintenance_no_extra_word(self) -> None:
        light = self.lights(self.state())[1]
        self.assertIsNone(light["maintenance"])
        self.assertEqual(light["free_line"], "")

    def render(self, light: dict, role: str) -> str:
        child = '{% extends "base.html" %}{% block content %}{% from "_conductor_light.html" import badge, dialog with context %}{{ badge(l) }}{{ dialog(l) }}{% endblock %}'
        env = templates.env.overlay(loader=ChoiceLoader([DictLoader({"c.html": child}), templates.env.loader]))
        ctx = {"request": SimpleNamespace(url=SimpleNamespace(path="/")), "role": role, "v": "t", "l": light}
        ctx["cluster"] = {"slug": "pve-berlin"}
        saved = get_language()
        set_language("de")
        try:
            return env.get_template("c.html").render(**ctx)
        finally:
            set_language(saved)

    def test_the_dialog_offers_the_switch_to_admins_only(self) -> None:
        light = self.lights(self.state())[1]
        admin, viewer = self.render(light, "admin"), self.render(light, "viewer")
        self.assertIn('action="/conductor/pbs/maintenance"', admin)
        self.assertNotIn("/conductor/pbs/maintenance", viewer)
        self.sw("pbs", HOST, "maintenance", 120)
        light = self.lights(self.state())[1]
        admin, viewer = self.render(light, "admin"), self.render(light, "viewer")
        self.assertIn('<span class="topo-light-maint">Wartung</span>', admin)
        self.assertIn("Wartung vorbereitet bis", viewer)
        self.assertIn('action="/conductor/pbs/continue"', admin)
        self.assertNotIn("/conductor/pbs/continue", viewer)

    def test_two_registrations_of_one_pbs_host_get_the_same_light(self) -> None:
        engine._set_last((observer.Observation(self.state(self.gc_task(NOW - timedelta(minutes=10))),
                                               gc_est_s={DS: 1800}, verify_est_s={}), []))  # fmt: skip
        topology = {"columns": [[{"conn_id": 1, "server": "pbs-frankfurt"}, {"conn_id": 2, "server": "pbs-frankfurt"}]]}
        lights = page.lights(topology, {1: HOST, 2: HOST}, NOW)
        self.assertEqual(set(lights), {1, 2})
        same = lambda light: {k: v for k, v in light.items() if k != "id"}  # noqa: E731
        self.assertEqual(same(lights[1]), same(lights[2]))
        self.assertEqual(lights[1]["color"], "red")

    def test_a_task_name_with_markup_is_escaped_in_the_dialog(self) -> None:
        odd = Task(kind="verify", ds=DS, ns="", group="vm/<b>9</b>", node="", src=None, started=NOW, ours=False,
                   upid="u3")  # fmt: skip
        html = self.render(self.lights(self.state(odd))[1], "admin")
        self.assertNotIn("<b>9</b>", html)
        self.assertIn("&lt;b&gt;9&lt;/b&gt;", html)

    def test_page_lights_makes_no_pbs_or_pve_call(self) -> None:
        from app.services import api_client

        with (
            mock.patch.object(api_client, "_send", side_effect=AssertionError("no PBS/PVE call")),
            mock.patch.object(api_client, "_send_body", side_effect=AssertionError("no PBS/PVE call")),
            mock.patch.object(api_client, "_https", side_effect=AssertionError("no PBS/PVE call")),
        ):
            light = self.lights(self.state(self.gc_task(NOW - timedelta(minutes=10))))[1]
        self.assertEqual(light["color"], "red")


class NavMarkerTests(SwitchTestCase):
    def test_no_marker_without_anything(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="off")
        db.set_conductor_datastore(HOST2, STORE2, mode="off")
        self.assertEqual(common._conductor_state(), "")

    def test_each_state(self) -> None:
        self.assertEqual(common._conductor_state(), "")  # active datastores, nothing of ours runs
        self.act([GC])
        self.assertEqual(common._conductor_state(), "running")
        # the marker reads the wall clock: a limit relative to it (NOW is a fixed day)
        db.set_switch("global", "", "pause", datetime.now(UTC) + timedelta(minutes=30), WHO)
        self.assertEqual(common._conductor_state(), "paused")
        self.sw("global", "", "stop")
        self.assertEqual(common._conductor_state(), "stopped")
        db.clear_switch("global", "")
        self.assertEqual(common._conductor_state(), "running")
        db.set_switch("global", "", "pause", datetime.now(UTC) - timedelta(minutes=1), WHO)  # expired
        self.assertEqual(common._conductor_state(), "running")

    def test_a_switch_shows_without_any_active_datastore(self) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="off")
        db.set_conductor_datastore(HOST2, STORE2, mode="off")
        db.set_switch("global", "", "stop", None, WHO)
        self.assertEqual(common._conductor_state(), "stopped")

    def render(self, state: str, lang: str = "de") -> str:
        child = '{% extends "base.html" %}{% block content %}x{% endblock %}'
        env = templates.env.overlay(loader=ChoiceLoader([DictLoader({"c.html": child}), templates.env.loader]))
        saved = get_language()
        set_language(lang)
        try:
            ctx = {"request": SimpleNamespace(url=SimpleNamespace(path="/")), "role": "admin", "v": "t"}
            return env.get_template("c.html").render(conductor_state=state, **ctx)
        finally:
            set_language(saved)

    def test_the_marker_is_rendered_with_words(self) -> None:
        for state, word in (("running", "Sentinel arbeitet"), ("paused", "Pausiert"), ("stopped", "Gestoppt")):
            html = self.render(state)
            self.assertIn(f"conductor-{state}", html)
            self.assertIn(f'aria-label="Backup · {word}"', html)
        self.assertNotIn("conductor-", self.render(""))


class SwitchLineTests(SwitchTestCase):
    """The status line (the macro of templates/_conductor_switch.html) per state and role."""

    def render(self, role: str, lang: str = "de") -> str:
        switch = switch_view.global_switch(db.list_switches(), datetime.now(UTC))
        saved = get_language()
        set_language(lang)
        try:
            module = templates.env.get_template("_conductor_switch.html").make_module({"role": role})
            return str(module.line(switch, "/clusters/pve-berlin#run"))
        finally:
            set_language(saved)

    def test_running_offers_pause_and_stop(self) -> None:
        html = self.render("admin")
        self.assertIn("Läuft", html)
        self.assertIn("Gilt für alle Cluster.", html)
        self.assertIn('data-open-dialog="sw-pause"', html)
        self.assertIn('data-open-dialog="sw-stop"', html)
        self.assertNotIn("/conductor/continue", html)
        self.assertIn("NICHT abgebrochen", html)

    def test_paused_offers_continue_and_stop(self) -> None:
        db.set_switch("global", "", "pause", datetime.now(UTC) + timedelta(minutes=90), WHO)
        html = self.render("admin")
        self.assertIn("Pausiert bis", html)
        self.assertNotIn('data-open-dialog="sw-pause"', html)
        self.assertIn('data-open-dialog="sw-stop"', html)
        self.assertIn('action="/conductor/continue"', html)

    def test_stopped_offers_continue_only(self) -> None:
        db.set_switch("global", "", "stop", None, WHO)
        html = self.render("admin")
        self.assertIn("Gestoppt seit", html)
        self.assertNotIn('id="sw-pause"', html)
        self.assertNotIn('id="sw-stop"', html)
        self.assertIn('action="/conductor/continue"', html)

    def test_everybody_sees_the_status_only_admins_the_buttons(self) -> None:
        db.set_switch("global", "", "stop", None, WHO)
        for role in ("viewer", "operator"):
            html = self.render(role)
            self.assertIn("Gestoppt seit", html)
            self.assertNotIn("<button", html)
            self.assertNotIn("<dialog", html)


class ReachabilityTests(ClusterPageCase):
    """A stop must always be reachable (and liftable): on the Run tab of every conducted cluster whatever the
    dry-run box does, on the start page and in Settings."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(SwitchTestCase.clean)
        SwitchTestCase.clean()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import auth, routes_dashboard, routes_settings

        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(routes_dashboard.router)
        app.include_router(routes_settings.router)
        self.home = TestClient(app)
        self.conducted(False)

    def conducted(self, on: bool, mode: str = "active") -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode=mode if on else "off")

    def run_tab(self, headers: dict = ADMIN) -> str:
        """The tab "Ablauf" ("" when the cluster has none: nothing happens there)."""
        from test_cluster_tabs import panel

        html = self.page(headers)
        return panel(html, "run") if 'id="panel-run"' in html else ""

    def start_page(self, headers: dict = ADMIN) -> str:
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            response = self.home.get("/", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def settings(self, headers: dict = ADMIN) -> str:
        response = self.home.get("/settings", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_an_active_datastore_without_any_dry_run_has_the_stop_button_on_the_run_tab(self) -> None:
        self.conducted(True)
        self.assertIn("data-run-fragment", self.page(ADMIN))  # the box shows what an active datastore really runs
        run = self.run_tab()
        self.assertIn('data-open-dialog="sw-stop"', run)
        self.assertIn('data-open-dialog="sw-pause"', run)

    def test_a_dry_run_datastore_has_it_too_a_viewer_only_the_status(self) -> None:
        self.conducted(True, "dry_run")
        self.assertIn('data-open-dialog="sw-stop"', self.run_tab())
        viewer = self.run_tab(VIEWER)
        self.assertIn("sw-line", viewer)
        self.assertNotIn("data-open-dialog", viewer)

    def test_a_cluster_that_is_not_conducted_shows_no_line(self) -> None:
        self.assertNotIn("sw-line", self.run_tab())
        self.assertNotIn("sw-line", self.page(ADMIN))  # on no other tab either

    def test_a_live_stop_shows_with_continue_on_the_start_page_and_in_settings(self) -> None:
        db.set_switch("global", "", "stop", None, WHO)  # nothing in dry run, no datastore active
        for html in (self.start_page(), self.settings()):
            self.assertIn("Stopped since", html)
            self.assertIn('action="/conductor/continue"', html)
        for html in (self.start_page(VIEWER),):
            self.assertIn("Stopped since", html)
            self.assertNotIn('action="/conductor/continue"', html)

    def test_start_page_line_follows_an_active_datastore(self) -> None:
        self.assertNotIn("sw-line", self.start_page())  # production today: nothing
        self.conducted(True)
        html = self.start_page()
        self.assertIn("sw-running", html)
        self.assertIn('data-open-dialog="sw-stop"', html)

    def test_start_page_line_shows_for_an_active_datastore_in_no_clusters_diagram(self) -> None:
        db.set_conductor_datastore("pbs-zzz.example.de", "orphan-store", mode="active")  # in no diagram
        html = self.start_page()
        self.assertIn("sw-running", html)
        self.assertIn('data-open-dialog="sw-stop"', html)

    def test_settings_omits_the_line_when_the_switches_cannot_be_read(self) -> None:
        with mock.patch("app.services.conductor.switch_view.home_line", side_effect=RuntimeError("db gone")):
            html = self.settings()
        self.assertNotIn("sw-line", html)
        self.assertIn('id="panel-conductor"', html)

    def test_settings_always_shows_the_line_to_admins(self) -> None:
        html = self.settings()
        self.assertIn("sw-running", html)
        self.assertIn('data-open-dialog="sw-stop"', html)


class MaintenancePlannerTests(unittest.TestCase):
    """A PBS in maintenance holds a sync INTO it and a sync OUT of it (the planner on the observed switch state;
    FakePbs does not run syncs in stage 2, so the real-observer chain ends at the planner here)."""

    def test_both_ends_of_a_sync_hold(self) -> None:
        import test_conductor_planner_sync as ps

        from app.services.conductor.planner import plan

        g = ps.sguest(100)
        until = ps.NOW + timedelta(hours=1)
        self.assertEqual(ps.syncs(plan(ps.sstate([g]))), ["vm/100"])
        self.assertEqual(plan(ps.sstate([g], pbs_maintenance={"pbs-a": until})), [])  # out of it (the source)
        self.assertEqual(plan(ps.sstate([g], pbs_maintenance={"pbs-b": until})), [])  # into it (the target)
        self.assertEqual(ps.syncs(plan(ps.sstate([g], pbs_maintenance={"pbs-c": until}))), ["vm/100"])
