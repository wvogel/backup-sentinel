"""Maintenance windows against the database (gated: TRUNCATEs): the migration, the routes (who may, validation,
"end now" ends only the current occurrence, audit and report events), the observer and the executors' fresh check,
the missed-backup alarms, the view models and what the pages show. The clock is injected everywhere."""

import os
import re
import unittest
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import conductor_factories as f
from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, db_migrations
from app.services import conductor_report
from app.services.conductor import (
    backup_exec,
    emergency_backup,
    maintenance,
    maintenance_view,
    observer,
    sync_exec,
    timeline_view,
)
from app.web import auth, routes_clusters, routes_conductor_backup, routes_dashboard

BERLIN = ZoneInfo("Europe/Berlin")
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}


def local(day: int, hhmm: str, month: int = 12) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, month, day, h, m, tzinfo=BERLIN).astimezone(UTC)


NOW = local(1, "22:30")  # Tuesday 1 December 2026, 22:30 Berlin


def fixed(now: datetime):
    """A `datetime` whose now() is `now` (patched into a module that asks the clock)."""

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    return Fixed


def setUpModule() -> None:
    db.init_db()


def weekly_fields(weekday: int, at: str, minutes: int, reason: str) -> dict:
    h, m = (int(x) for x in at.split(":"))
    return {"kind": "weekly", "start_at": None, "weekday": weekday, "start_time": time(h, m),
            "duration_minutes": minutes, "reason": reason}  # fmt: skip


def once_fields(start: datetime, minutes: int, reason: str) -> dict:
    return {"kind": "once", "start_at": start, "weekday": None, "start_time": None, "duration_minutes": minutes,
            "reason": reason}  # fmt: skip


class Migration(unittest.TestCase):
    def test_41_creates_the_table_after_the_others_and_only_once(self) -> None:
        self.addCleanup(db.init_db)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS conductor_maintenance")
            cur.execute("DELETE FROM schema_migrations WHERE version IN (41, 42)")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [41, 42])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'conductor_maintenance'")
            columns = {r["column_name"] for r in cur.fetchall()}
        self.assertTrue({"cluster_id", "kind", "start_at", "weekday", "start_time", "duration_minutes", "reason",
                         "created_by", "ended_occurrence_start", "ended_at", "ended_by",
                         "extended_occurrence_start", "extended_minutes", "extended_by"} <= columns)  # fmt: skip
        self.assertEqual(db_migrations.run_migrations(), [])

    def test_the_database_refuses_what_the_form_refuses(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("m", "m", "https://pve-m.example.de:8006", "secret")
        cid = db.get_cluster_by_slug("m")["id"]
        for bad in (weekly_fields(7, "22:00", 60, "x"), weekly_fields(1, "22:00", 14, "x"),
                    once_fields(NOW, 60, ""), {**once_fields(NOW, 60, "x"), "weekday": 1}):  # fmt: skip
            with self.assertRaises(Exception):
                db.insert_maintenance(cid, bad, "alice", NOW)
        db.insert_maintenance(cid, weekly_fields(1, "22:00", 60, "x"), "alice", NOW)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_switches, conductor_cluster, conductor_tasks, conductor_decisions"
                        " RESTART IDENTITY CASCADE")  # fmt: skip
            cur.execute("SELECT COALESCE(max(id), 0) AS m FROM settings_audit_log")
            self.floor = cur.fetchone()["m"]
            conn.commit()
        observer.reset()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.addCleanup(self.clean)

    def clean(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()

    def add(self, fields: dict, by: str = "alice@example.com") -> int:
        return db.insert_maintenance(self.cid, fields, by, NOW - timedelta(days=1))

    def audits(self) -> list[tuple[str, str, str]]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT key, old_value, new_value, created_at FROM settings_audit_log WHERE id > %s ORDER BY id",
                        (self.floor,))  # fmt: skip
            return [dict(r) for r in cur.fetchall()]


class Routes(Base):
    def setUp(self) -> None:
        super().setUp()
        for p in (mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
                  mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
                  mock.patch.object(routes_conductor_backup, "datetime", fixed(NOW))):  # fmt: skip
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(routes_conductor_backup.router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, path: str, data=None, headers=ADMIN):
        return self.client.post(f"/clusters/pve-berlin/conductor/{path}", data=data or {}, headers=headers)

    def form(self, **kw) -> dict:
        return {"kind": "once", "date": "2026-12-03", "time": "21:00", "preset": "120", "reason": "firmware"} | kw

    def test_only_admins_may_create_edit_delete_or_end_like_the_pause(self) -> None:
        wid = self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        for headers in (OPERATOR, VIEWER):
            for path in (
                "maintenance",
                f"maintenance/{wid}",
                f"maintenance/{wid}/delete",
                "maintenance-end",
                "maintenance-extend",
                "pause",
            ):
                self.assertEqual(self.post(path, self.form(), headers=headers).status_code, 403, (path, headers))
        self.assertEqual(len(db.list_maintenance(self.cid)), 1)
        self.assertIsNone(db.get_maintenance(wid)["ended_at"])

    def test_create_validates_on_the_server_and_comes_back_to_the_maintenance_tab(self) -> None:
        response = self.post("maintenance", self.form(reason="  "))
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].endswith("?maint_error=err_reason_missing#run-maintenance"))
        for bad, key in ((self.form(preset="custom", hours="0", minutes="5"), "err_duration_range"),
                         (self.form(time="25:00"), "err_time"), (self.form(date="2026-11-30"), "err_in_past"),
                         (self.form(kind="weekly", weekday="9"), "err_weekday"),
                         (self.form(reason="x" * 201), "err_reason_long")):  # fmt: skip
            self.assertIn(f"maint_error={key}", self.post("maintenance", bad).headers["location"])
        self.assertEqual(db.list_maintenance(self.cid), [])
        response = self.post("maintenance", self.form())
        self.assertTrue(response.headers["location"].endswith("?maint=saved#run-maintenance"))
        (row,) = db.list_maintenance(self.cid)
        self.assertEqual((row["kind"], row["start_at"], row["duration_minutes"], row["reason"], row["created_by"]),
                         ("once", local(3, "21:00"), 120, "firmware", "alice@example.com"))  # fmt: skip
        ((audit),) = self.audits()
        self.assertEqual((audit["key"], audit["old_value"]), ("conductor.maintenance_created", "pve-berlin"))
        self.assertEqual(audit["new_value"], "created: once · 2026-12-03 21:00 · 120 min — firmware")

    def test_edit_and_delete_are_audited(self) -> None:
        wid = self.add(once_fields(local(3, "21:00"), 120, "firmware"))
        self.assertEqual(self.post(f"maintenance/{wid}", self.form(kind="weekly", weekday="3", time="23:00",
                                                                  reason="nightly patch")).status_code, 303)  # fmt: skip
        row = db.get_maintenance(wid)
        self.assertEqual(
            (row["kind"], row["weekday"], row["start_time"], row["start_at"]), ("weekly", 3, time(23), None)
        )
        self.assertEqual(self.post(f"maintenance/{wid}/delete").status_code, 303)
        self.assertIsNone(db.get_maintenance(wid))
        self.assertEqual(
            [a["new_value"] for a in self.audits()],
            ["changed: once · 2026-12-03 21:00 · 120 min -> weekly_3 · 23:00 · 120 min — nightly patch",
             "deleted: weekly_3 · 23:00 · 120 min — nightly patch"],
        )  # fmt: skip

    def test_a_window_of_another_cluster_is_404(self) -> None:
        db.create_cluster("other", "other", "https://pve-other.example.com:8006", "secret")
        other = db.insert_maintenance(
            db.get_cluster_by_slug("other")["id"], weekly_fields(1, "22:00", 60, "x"), "a", NOW
        )
        self.assertEqual(self.post(f"maintenance/{other}/delete").status_code, 404)
        self.assertIsNotNone(db.get_maintenance(other))

    def test_end_now_ends_only_the_current_occurrence_and_keeps_a_manual_pause(self) -> None:
        series = self.add(weekly_fields(1, "22:00", 180, "switch swap"))  # Tuesdays 22:00-01:00: holds at NOW
        later = self.add(once_fields(local(3, "21:00"), 120, "firmware"))
        db.set_switch("cluster", str(self.cid), "pause", NOW + timedelta(hours=1), "alice@example.com")
        self.assertIsNotNone(observer.maintenance_now(self.cid, NOW))
        self.assertEqual(self.post("maintenance-end").status_code, 303)
        self.assertIsNone(observer.maintenance_now(self.cid, NOW + timedelta(minutes=1)))
        row = db.get_maintenance(series)
        self.assertEqual((row["ended_occurrence_start"], row["ended_at"], row["ended_by"]),
                         (local(1, "22:00"), NOW, "alice@example.com"))  # fmt: skip
        self.assertIsNotNone(observer.maintenance_now(self.cid, local(8, "22:30")), "next week comes again")
        self.assertIsNotNone(observer.maintenance_now(self.cid, local(3, "21:30")), "the other window is untouched")
        self.assertIsNone(db.get_maintenance(later)["ended_at"])
        self.assertEqual(observer.cluster_switches(NOW)[0][self.cid][0], NOW + timedelta(hours=1), "pause stays")
        (audit,) = self.audits()
        self.assertEqual(audit["new_value"], "ended: weekly_1 · 22:00 · 180 min — switch swap")

    def test_extend_adds_minutes_to_the_current_occurrence_only(self) -> None:
        series = self.add(weekly_fields(1, "22:00", 180, "switch swap"))  # Tuesdays 22:00-01:00: holds at NOW
        end = local(1, "22:00") + timedelta(hours=3)
        response = self.post("maintenance-extend", {"minutes": "30", "tab": "run-maintenance"})
        self.assertTrue(response.headers["location"].endswith("?maint=extended#run-maintenance"))
        self.assertEqual(observer.maintenance_now(self.cid, NOW).end, end + timedelta(minutes=30))
        response = self.post("maintenance-extend", {"minutes": "60"})  # from the Run tab: adds up
        self.assertTrue(response.headers["location"].endswith("?maint=extended#run"))
        self.assertEqual(observer.maintenance_now(self.cid, NOW).end, end + timedelta(minutes=90))
        row = db.get_maintenance(series)
        self.assertEqual((row["extended_occurrence_start"], row["extended_minutes"], row["extended_by"],
                          row["duration_minutes"]), (local(1, "22:00"), 90, "alice@example.com", 180))  # fmt: skip
        next_week = observer.maintenance_now(self.cid, local(8, "22:30"))
        self.assertEqual(next_week.end - next_week.start, timedelta(hours=3), "the series keeps its duration")
        self.assertEqual([a["new_value"] for a in self.audits()],
                         ["extended: weekly_1 · 22:00 · 210 min — switch swap",
                          "extended: weekly_1 · 22:00 · 270 min — switch swap"])  # fmt: skip
        # an extended window can still be ended at once
        self.assertEqual(self.post("maintenance-end", {"tab": "run-maintenance"}).headers["location"],
                         "/clusters/pve-berlin#run-maintenance")  # fmt: skip
        self.assertIsNone(observer.maintenance_now(self.cid, NOW + timedelta(minutes=1)))

    def test_extend_refuses_an_unknown_step_no_running_window_and_more_than_the_maximum(self) -> None:
        self.assertIn(
            "maint_error=err_not_running", self.post("maintenance-extend", {"minutes": "30"}).headers["location"]
        )
        wid = self.add(weekly_fields(1, "22:00", 7 * 24 * 60 - 20, "long"))
        for minutes in ("45", "", "x", "-30"):
            self.assertIn(
                "maint_error=err_extend", self.post("maintenance-extend", {"minutes": minutes}).headers["location"]
            )
        self.assertIn(
            "maint_error=err_duration_range", self.post("maintenance-extend", {"minutes": "30"}).headers["location"]
        )
        self.assertIsNone(db.get_maintenance(wid)["extended_minutes"])

    def test_editing_a_window_drops_its_extension(self) -> None:
        wid = self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        self.post("maintenance-extend", {"minutes": "120"})
        self.post(f"maintenance/{wid}", self.form(kind="weekly", weekday="1", time="22:00", preset="60"))
        row = db.get_maintenance(wid)
        self.assertEqual((row["extended_occurrence_start"], row["extended_minutes"]), (None, None))

    def test_the_report_lists_the_events_without_the_reason(self) -> None:
        self.post("maintenance", self.form())
        wid = db.list_maintenance(self.cid)[0]["id"]
        self.post(f"maintenance/{wid}", self.form(preset="60"))
        self.post(f"maintenance/{wid}/delete")
        rows = [{"key": a["key"], "target": a["old_value"], "details": a["new_value"], "created_at": a["created_at"]}
                for a in self.audits()]  # fmt: skip
        events = [e for r in rows for e in conductor_report._events(r, {}, {}, {}, BERLIN)]
        self.assertEqual(
            [(e["event"], e["target"], e["change"]) for e in events],
            [("maintenance_created", "pve-berlin", "once · 2026-12-03 21:00 · 120 min"),
             ("maintenance_changed", "pve-berlin", "once · 2026-12-03 21:00 · 120 min → once · 2026-12-03 21:00 · 60 min"),
             ("maintenance_deleted", "pve-berlin", "once · 2026-12-03 21:00 · 60 min")],
        )  # fmt: skip
        self.assertTrue(all("firmware" not in e["change"] for e in events))
        self.assertTrue(set(e["event"] for e in events) <= set(conductor_report.EVENTS))


class ObserverAndExecutors(Base):
    def test_the_observed_cluster_carries_its_windows_and_the_executors_read_them_fresh(self) -> None:
        self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        self.add(once_fields(local(2, "00:30"), 120, "firmware"))  # overlaps: one maintenance until 02:30
        spans = observer.maintenance_spans(NOW)[self.cid]
        span = maintenance.active(spans, NOW)
        self.assertEqual((span.start, span.end, span.reason), (local(1, "22:00"), local(2, "02:30"),
                                                                "switch swap; firmware"))  # fmt: skip
        self.assertTrue(sync_exec.cluster_held(self.cid, NOW))
        self.assertFalse(sync_exec.cluster_held(self.cid, local(2, "02:30")))
        db.set_conductor_cluster(self.cid, mode="active")
        run = SimpleNamespace(now=NOW)
        with mock.patch.object(backup_exec, "night_now", return_value=True):
            self.assertEqual(
                backup_exec._Run.switch_reason(run, self.cid, "node-a", "pbs"), backup_exec.CLUSTER_MAINTENANCE
            )
            run.now = local(2, "02:30")
            self.assertIsNone(backup_exec._Run.switch_reason(run, self.cid, "node-a", "pbs"))
        self.assertIn(backup_exec.CLUSTER_MAINTENANCE, conductor_report.held_reasons())
        self.assertIn(backup_exec.CLUSTER_MAINTENANCE, timeline_view.HELD_REASONS)

    def test_the_emergency_backup_jobs_keep_being_pushed_during_maintenance(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        self.assertIn((self.cid, "push"), emergency_backup._targets(NOW))

    def test_trim_keeps_weekly_and_recent_one_time_windows(self) -> None:
        self.add(weekly_fields(1, "22:00", 60, "weekly"))
        self.add(once_fields(NOW - timedelta(days=100), 60, "old"))
        self.add(once_fields(NOW - timedelta(days=10), 60, "recent"))
        self.assertEqual(db.trim_maintenance(NOW - timedelta(days=maintenance.KEEP_PAST_DAYS)), 1)
        self.assertEqual(sorted(r["reason"] for r in db.list_maintenance(self.cid)), ["recent", "weekly"])


class MissedAlarms(Base):
    """No `backup_missed` for a night a maintenance window overlapped; no `hourly_missed` when every slot lay in one."""

    def obs(self, spans, cadence="daily", night_end=None):
        g = f.guest(100, cluster_id=self.cid, cadence=cadence)
        day_start = local(1, "18:30")
        cluster = f.cluster(self.cid)
        from dataclasses import replace

        cluster = replace(cluster, day_start=day_start, night_end=night_end or local(2, "07:00"), maintenance=spans)
        return SimpleNamespace(state=f.state([g], clusters=[cluster], snaps={})), g

    def test_backup_missed_is_not_sent_for_a_night_in_maintenance(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active", active_since=local(1, "12:00", month=11))
        sent = []
        quiet = mock.patch.multiple(backup_exec, _notify_hourly_missed=mock.DEFAULT, _notify_emergency_runs=mock.DEFAULT,
                                    _notify_foreign_jobs=mock.DEFAULT, _notify_unreachable_targets=mock.DEFAULT)  # fmt: skip
        with quiet, mock.patch.object(backup_exec, "_notify", lambda k, s, d="", **p: sent.append((k, s))):
            obs, _g = self.obs(())
            backup_exec.notify_state(obs, local(2, "07:05"))
            self.assertIn(("backup_missed", "pve-berlin/100"), sent)
            sent.clear()
            spans = tuple(
                maintenance.merged(
                    [maintenance.Occurrence(1, local(1, "23:00"), local(2, "03:00"), "patch", local(2, "03:00"))]
                )
            )
            obs, _g = self.obs(spans)
            backup_exec.notify_state(obs, local(2, "07:05"))
            self.assertEqual([k for k, _s in sent if k == "backup_missed"], [])

    def test_hourly_missed_only_when_a_slot_lay_outside_maintenance(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active", active_since=local(1, "12:00", month=11))
        sent = []
        whole = tuple(
            maintenance.merged(
                [maintenance.Occurrence(1, local(2, "06:00"), local(2, "20:00"), "move", local(2, "20:00"))]
            )
        )
        part = tuple(
            maintenance.merged(
                [maintenance.Occurrence(1, local(2, "06:00"), local(2, "12:00"), "move", local(2, "12:00"))]
            )
        )
        with mock.patch.object(backup_exec, "_notify", lambda k, s, d="", **p: sent.append((k, s))):
            obs, _g = self.obs(whole, cadence="hourly")
            backup_exec._notify_hourly_missed(obs, local(2, "19:05"), {self.cid: "pve-berlin"})
            self.assertEqual(sent, [])
            db.set_conductor_cluster(self.cid, hourly_judged_for=None)  # judged once a day: the other case anew
            obs, _g = self.obs(part, cadence="hourly")
            backup_exec._notify_hourly_missed(obs, local(2, "19:05"), {self.cid: "pve-berlin"})
            self.assertEqual(sent, [("hourly_missed", "pve-berlin/100")])

    def test_the_night_list_names_the_maintenance_instead_of_an_alarm(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 100,"
                        " 'app-01', 'daily')", (self.cid,))  # fmt: skip
            cur.execute("INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'node-a', 'online')", (self.cid,))
            conn.commit()
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "",
                                               "datastore": "store-a", "namespace": ""}])  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="active", night_end="07:00", default_storage="pbs-a")
        self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        settings = db.get_conductor_cluster(self.cid)
        detail = timeline_view.load_night_detail(self.cid, settings, NOW)
        (entry,) = detail["open"]
        self.assertEqual(entry["reason"], "Wartung bis 02.12. 01:00: switch swap")
        detail = timeline_view.load_night_detail(self.cid, settings, local(2, "07:30"))
        (entry,) = detail["open"]
        self.assertEqual(entry["reason"], "Wartung 01.12. 22:00–02.12. 01:00: switch swap")


class ViewModels(Base):
    def test_the_box_lists_running_and_upcoming_first_and_folds_the_past(self) -> None:
        self.add(once_fields(local(3, "21:00"), 120, "firmware"))
        self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        self.add(once_fields(local(20, "10:00", month=11), 60, "old"))
        box = maintenance_view.box(self.cid, NOW)
        self.assertEqual(
            [(r["reason"], r["running"]) for r in box["rows"]], [("switch swap", True), ("firmware", False)]
        )
        self.assertEqual([r["kind"] for r in box["rows"]], ["wöchentlich Di 22:00", "einmalig"])
        self.assertEqual(box["rows"][0]["running_text"], "läuft bis 02.12. 01:00")
        self.assertEqual([r["reason"] for r in box["past"]], ["old"])
        self.assertEqual(box["rows"][1]["next"], "Do 03.12.2026 21:00")
        self.assertEqual(box["rows"][0]["form"]["weekday"], 1)

    def test_the_run_tab_line_names_what_still_runs_and_the_stop_wins(self) -> None:
        self.assertIsNone(maintenance_view.status(self.cid, NOW))
        self.add(weekly_fields(1, "22:00", 180, "switch swap"))
        running = [{"vmid": 101, "name": "db-01", "in_progress_since": local(1, "21:40")}]
        line = maintenance_view.status(self.cid, NOW, running, stopped=True)
        self.assertEqual(line["text"], "Wartung bis 02.12. 01:00 – switch swap")
        self.assertEqual(line["running"], ["Noch laufend: Backup von db-01 (101) seit 21:40"])
        self.assertTrue(line["stopped"])
        once = self.add(once_fields(local(3, "21:00"), 120, "firmware"))
        self.add(once_fields(local(20, "10:00", month=11), 60, "old"))  # over: no wrench
        series = db.list_maintenance(self.cid)[0]["id"]
        self.assertEqual(maintenance_view.wrenches(NOW), {self.cid: [
            {"id": series, "active": True, "tip": "Wartung bis 02.12. 01:00: switch swap"},
            {"id": once, "active": False, "tip": "Wartung geplant: Do 03.12.2026 21:00 · 2 h – firmware"},
        ]})  # fmt: skip
        db.end_maintenance_occurrence(series, local(1, "22:00"), NOW, "alice@example.com")
        (ended,) = [w for w in maintenance_view.wrenches(NOW, self.cid)[self.cid] if w["id"] == series]
        self.assertEqual((ended["active"], ended["tip"]), (
            False, "Wartung wöchentlich Di 22:00 · 3 h – switch swap (nächste: Di 08.12.2026 22:00)"))  # fmt: skip

    def test_the_band_is_in_percent_with_its_tooltip(self) -> None:
        spans = [maintenance.Span(local(1, "22:00"), local(2, "01:00"), ("switch swap",))]
        bands = timeline_view.maintenance_bands(spans, NOW - timedelta(hours=24), NOW + timedelta(hours=12), BERLIN)
        (band,) = bands
        self.assertEqual(band["x"], timeline_view._num(timeline_view._pct(local(1, "22:00"), NOW - timedelta(hours=24),
                                                                         NOW + timedelta(hours=12))))  # fmt: skip
        self.assertEqual(band["tip"], "Wartung: switch swap · 01.12. 22:00–02.12. 01:00")
        self.assertEqual(
            timeline_view.maintenance_bands(spans, NOW + timedelta(hours=3), NOW + timedelta(hours=4), BERLIN), []
        )


class Pages(ClusterPageCase):
    """The cluster page and the start page (English, the fixture's language)."""

    def setUp(self) -> None:
        super().setUp()
        for p in (mock.patch.object(routes_clusters, "datetime", fixed(NOW)),
                  mock.patch.object(timeline_view, "datetime", fixed(NOW)),
                  mock.patch.object(routes_dashboard, "datetime", fixed(NOW))):  # fmt: skip
            p.start()
            self.addCleanup(p.stop)

    def test_settings_box_for_admins_only_with_the_form(self) -> None:
        db.insert_maintenance(self.cid, weekly_fields(1, "22:00", 180, "switch swap"), "alice@example.com", NOW)
        html = self.page(ADMIN)
        box = re.search(r'<fieldset class="dash-section mw-box" id="maintenance">.*?\n</fieldset>', html, re.S).group(0)
        self.assertIn('<legend>Maintenance windows <span class="help-dot"', box)
        self.assertNotIn("conductor-intro", box)  # the explanation is behind the "?"
        self.assertIn("weekly Tue 22:00", box)
        self.assertIn('action="/clusters/a/conductor/maintenance"', box)
        self.assertIn("js-confirm-submit", box)
        self.assertIn('name="reason" value="" required maxlength="200"', box)
        self.assertNotIn('id="maintenance"', self.page(VIEWER))

    def test_run_tab_line_and_wrench_while_a_window_holds(self) -> None:
        html = self.page(ADMIN)
        self.assertNotIn("maint-wrench", html)
        self.assertNotIn('id="maintenance-line"', html)
        db.insert_maintenance(self.cid, weekly_fields(1, "22:00", 180, "switch swap"), "alice@example.com", NOW)
        html = self.page(ADMIN)
        line = re.search(r'<div class="sw-line sw-maint" id="maintenance-line">.*?</div>\n</div>', html, re.S).group(0)
        self.assertIn("Maintenance until 02.12. 01:00 – switch swap", line)
        self.assertIn('action="/clusters/a/conductor/maintenance-end"', line)
        self.assertEqual(re.findall(r'name="minutes" value="(\d+)"', line), ["30", "60", "120"])
        self.assertIn('name="tab" value="run"', line)
        # the tab "Wartung" carries the same line (coming back to itself) above the box, and a wrench at its label
        tab = re.search(r'id="panel-run-maintenance".*?id="panel-run-settings"', html, re.S).group(0)
        self.assertIn('name="tab" value="run-maintenance"', tab)
        self.assertLess(tab.index("maintenance-extend"), tab.index('id="maintenance"'))
        self.assertRegex(html, r'id="tab-run-maintenance"[^>]*>Maintenance<span class="tab-marker tab-marker-maint"')
        self.assertEqual(html.count('id="maintenance-line"'), 1)
        wid = db.list_maintenance(self.cid)[0]["id"]
        # after the cluster's name: the running window's wrench leads an admin to its edit form
        self.assertIn(f'A<a class="maint-wrench is-active" href="/clusters/a#mw-{wid}" '
                      'aria-label="Maintenance until 02.12. 01:00: switch swap"', html)  # fmt: skip
        self.assertIn(f'id="mw-{wid}"', html)
        self.assertIn('<details class="mw-edit" data-open-on-target>', html)
        viewer = self.page(VIEWER)
        self.assertIn('id="maintenance-line"', viewer)
        self.assertNotIn("maintenance-end", viewer)
        self.assertIn('<span class="maint-wrench is-active" role="img"', viewer)  # no tab to link to
        self.assertNotIn("#mw-", viewer)

    def test_the_timeline_band_and_its_legend(self) -> None:
        db.insert_maintenance(self.cid, weekly_fields(1, "22:00", 180, "switch swap"), "alice@example.com", NOW)
        response = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN)
        self.assertEqual(response.status_code, 200)
        self.assertIn('class="rt-maint is-axis"', response.text)
        self.assertIn('class="rt-maint"', response.text)  # behind the node lanes (the cluster is in dry run)
        self.assertIn("Maintenance: switch swap · 01.12. 22:00–02.12. 01:00", response.text)
        self.assertIn("Cluster maintenance", response.text)
        db.delete_maintenance(db.list_maintenance(self.cid)[0]["id"])
        html = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN).text
        self.assertNotIn(
            "rt-maint",
            html.replace('id="rt-hatch-maint"', "").replace("rt-maint-tint", "").replace("rt-maint-line", ""),
        )
        self.assertNotIn("Cluster maintenance", html)

    def test_the_band_is_drawn_for_an_active_cluster_too(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")  # no node lanes then: axis and night lanes carry it
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="active")
        db.insert_maintenance(self.cid, weekly_fields(1, "22:00", 180, "switch swap"), "alice@example.com", NOW)
        html = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN).text
        self.assertIn('class="rt-maint is-axis"', html)
        self.assertIn('class="rt-maint"', html)  # behind a datastore lane that shows the night
        self.assertIn("Cluster maintenance", html)

    def test_guests_held_for_one_reason_name_it_once(self) -> None:
        held = "Maintenance until 22:00: switch swap"
        detail = {
            "open": [
                {"name": "vm100", "vmid": 100, "reason": held},
                {"name": "vm101", "vmid": 101, "reason": "Node pve2 is offline"},
                {"name": "vm102", "vmid": 102, "reason": held},
            ],
            "failed": [],
        }
        (line,) = timeline_view.night_lists(detail)
        self.assertEqual(
            [(g["reason"], [x["vmid"] for x in g["guests"]]) for g in line["groups"]],
            [(held, [100, 102]), ("Node pve2 is offline", [101])],
        )

    def test_the_start_page_marks_the_cluster(self) -> None:
        app = FastAPI()
        app.include_router(routes_dashboard.router)
        client = TestClient(app)
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            self.assertNotIn("maint-wrench", client.get("/").text)
            db.insert_maintenance(self.cid, weekly_fields(1, "22:00", 180, "switch swap"), "alice@example.com", NOW)
            db.insert_maintenance(self.cid, once_fields(local(3, "21:00"), 120, "firmware"), "a", NOW)
            html = client.get("/").text
        first, second = (w["id"] for w in db.list_maintenance(self.cid))
        # one wrench per window after the name; inside the card (a link) a span that leads to the edit form
        self.assertEqual(
            re.findall(r'<span class="(maint-wrench[^"]*)" role="link" tabindex="0" data-href="([^"]*)"', html),
            [("maint-wrench is-active", f"/clusters/a#mw-{first}"), ("maint-wrench", f"/clusters/a#mw-{second}")],
        )
        self.assertIn("Maintenance planned: Thu 03.12.2026 21:00 · 2 h – firmware", html)


import test_conductor_backup_exec as be


class EngineEndToEnd(be.EndToEnd):
    """The real engine on an active cluster: nothing starts while its window holds, the due guests right after."""

    test_shortest_first_one_at_a_time_retry_last_and_a_second_failure_left_alone = None  # (run in its own module)

    def test_nothing_starts_in_the_window_and_the_backups_follow_it(self) -> None:
        # be.NOW is Sunday 29.11. 21:00 Berlin: a weekly Sunday window 20:30-22:30
        db.insert_maintenance(self.cid, weekly_fields(6, "20:30", 120, "storage firmware"), "alice@example.com", be.NOW)
        self.assertEqual(self.tick(0), [])
        self.assertEqual(self.tick(60), [])
        self.assertEqual(self.decisions(), [], "the planner plans nothing: no held row either")
        self.assertEqual(self.tick(90), ["101"], "the window ended at 22:30 (90 minutes on): the shortest starts")


if __name__ == "__main__":
    unittest.main()
