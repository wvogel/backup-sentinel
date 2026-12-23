"""The log excerpt of a failed own task: kept when it is settled, shown in the Run tab, the whole log on request,
its lines in the notification; a failed verify is not repeated while its group has not changed (gated: database
tests TRUNCATE tables)."""

import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from fake_pbs import FakePbs
from test_conductor_backup_exec import ExecCase
from test_conductor_executor import DS, GC, HOST, NOW, REAL_NOTIFY, STORE, ExecutorTestCase, verify
from test_conductor_run_box import decision

from app import db, db_migrations
from app.config import REPORT_LANGUAGE
from app.i18n import tl
from app.services import notifications
from app.services.conductor import backup_exec, executor, observer, planner
from app.services.conductor.model import Snap

CHUNK = "chunk 29dd7cdda6a68079b6e286b4bf6c1135f463a7374a72ecf7255eb8807042f44b was marked as corrupt"
MANIFEST = (
    "verify store-b:vm/119/2026-11-12T09:51:26Z - manifest load error: unable to load blob"
    " '\"/mnt/store-b/vm/119/2026-11-12T09:51:26Z/index.json.blob\"' - No such file or directory (os error 2)"
)
VERIFY_LOG = [
    "verify group nas-a:vm/100 (1 snapshots)",
    "  verified 100.00/200.00 MiB in 1.00 seconds, speed 100.00/200.00 MiB/s (0 errors)",
    "  verified 15600.43/55244.00 MiB in 65.98 seconds, speed 236.46/837.34 MiB/s (1 errors)",
    "verify nas-a:vm/100/2026-11-28T12:00:00Z/drive-scsi4.img.fidx failed: chunks could not be verified",
    CHUNK,
    "Failed to verify the following snapshots/groups:",
]
FAILED = "verification failed - please check the log for details"


def setUpModule() -> None:
    db.init_db()


class SettleKeepsTheExcerpt(ExecutorTestCase):
    def failed_verify(self, log: list[str], flagged: set[int] | None = None) -> dict:
        self.snapshot()
        self.act([verify()])
        upid = self.fake.tasks[0]["upid"]
        self.fake.finish(upid, ok=False, status=FAILED, failed=flagged if flagged is not None else set(), log=log)
        self.act([])
        return self.own()[0]

    def test_a_failed_verify_keeps_its_error_lines_the_group_listing_and_one_general_alarm(self) -> None:
        when = NOW - timedelta(days=1)
        task = self.failed_verify([*VERIFY_LOG, MANIFEST])
        excerpt = task["log_excerpt"].splitlines()
        self.assertIn(CHUNK, excerpt)
        self.assertIn(MANIFEST, excerpt)
        self.assertEqual(excerpt[-1], f"TASK ERROR: {FAILED}")
        self.assertNotIn("(0 errors)", task["log_excerpt"].split("(1 errors)")[1])  # (kept: it is in the tail)
        self.assertEqual(task["group_snapshots"], [int(when.timestamp())])
        self.assertEqual(
            [(k, s, d) for k, s, d in self.notified], [("verify_failed", f"{HOST}/{STORE}/vm/100", FAILED)]
        )
        log = self.notified_kw[0]["log"].splitlines()
        self.assertEqual(
            log[0], "  verified 15600.43/55244.00 MiB in 65.98 seconds, speed 236.46/837.34 MiB/s (1 errors)".strip()
        )
        self.assertIn(CHUNK, log)
        self.assertLessEqual(len(log), 5)
        self.assertEqual(self.notified_kw[0]["task"], str(task["id"]))
        # the log was read twice, each the line count and then the window: for what it read volume by volume
        # (the ended verify's tooltip) and for the excerpt
        logs = [c for c in self.fake.calls if c[1].endswith("/log")]
        self.assertEqual(len(logs), 4)

    def test_a_flagged_snapshot_gives_the_corrupt_alarm_instead_with_the_lines(self) -> None:
        when = NOW - timedelta(days=1)
        self.failed_verify(VERIFY_LOG, flagged={int(when.timestamp())})
        self.assertEqual([k for k, _s, _d in self.notified], ["verify_corrupt"])
        self.assertIn(CHUNK, self.notified_kw[0]["log"])

    def test_an_unreadable_log_settles_all_the_same_without_excerpt(self) -> None:
        self.snapshot()
        self.act([verify()])
        upid = self.fake.tasks[0]["upid"]
        self.fake.finish(upid, ok=False, status=FAILED, failed=set())
        real = self.fake.request

        def no_log(method, path, data=None):
            if path.split("?")[0].endswith("/log"):
                raise executor.APIError("PBS API timed out")
            return real(method, path, data)

        with (
            mock.patch.object(self.fake, "request", side_effect=no_log),
            self.assertLogs("app.services.conductor.task_log", "INFO"),
        ):
            self.act([])
        (task,) = self.own()
        self.assertEqual((task["ok"], task["detail"], task["log_excerpt"]), (False, FAILED, None))
        self.assertEqual([k for k, _s, _d in self.notified], ["verify_failed"])
        self.assertEqual(self.notified_kw[0]["log"], "")

    def test_an_aborted_task_reads_no_log_an_ok_verify_keeps_its_data_a_gc_with_warnings_its_lines(self) -> None:
        self.snapshot()
        self.act([verify()])
        self.fake.finish(self.fake.tasks[0]["upid"])
        self.act([])
        self.assertIsNone(self.own()[0]["log_excerpt"])
        # an OK verify's log is read for what it read per archive (the next verify's card), not for an excerpt
        read = len([c for c in self.fake.calls if c[1].endswith("/log")])
        self.assertGreater(read, 0)
        self.assertIsNotNone(db.verify_before_data(self.own()[0]["id"]))
        db.note_own_task(self.own()[0]["id"], "x")  # (no effect: ended)
        self.act([verify("vm/100")], now=NOW + timedelta(minutes=5))
        own = self.own()[-1]
        db.note_own_task(own["id"], f"{executor.ABORT_PREFIX}: backup_due")
        self.fake.finish(own["upid"], ok=False, status="abort requested - aborting task")
        self.act([], now=NOW + timedelta(minutes=6))
        self.assertIsNone(self.own()[-1]["ok"])
        self.assertEqual(len([c for c in self.fake.calls if c[1].endswith("/log")]), read)  # the abort: no read
        self.act([GC], now=NOW + timedelta(minutes=7))
        gc = self.own()[-1]
        self.fake.finish(gc["upid"], status="WARNINGS: 1", log=["WARN: unable to access chunk 0123: No such file"])
        self.act([], now=NOW + timedelta(minutes=8))
        gc = self.own()[-1]
        self.assertTrue(gc["ok"])
        self.assertIn("WARN: unable to access chunk 0123", gc["log_excerpt"])
        self.assertEqual(self.notified, [])

    def test_no_retry_while_the_group_is_unchanged_survives_a_restart(self) -> None:
        when = NOW - timedelta(days=1)
        self.failed_verify([*VERIFY_LOG, MANIFEST])
        observer.reset()  # a restart: nothing in memory
        executor.reset()
        rows = db.list_own_tasks(NOW - timedelta(days=35))
        listed = {(*DS, "", "vm/100"): (Snap(when, when + timedelta(minutes=5), None, True),)}
        self.assertEqual(observer.failed_verify_unchanged(rows, listed), {(*DS, "", "vm/100")})
        later = NOW + timedelta(hours=30)  # past every back-off
        newer = (*listed[(*DS, "", "vm/100")], Snap(later - timedelta(hours=1), later, None, True))
        self.assertEqual(observer.failed_verify_unchanged(rows, {(*DS, "", "vm/100"): newer}), set())


class NotificationText(ExecutorTestCase):
    def test_the_lines_follow_the_detail_and_a_task_is_announced_once(self) -> None:
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            for _ in range(2):
                REAL_NOTIFY("verify_failed", f"{HOST}/{STORE}/vm/100", FAILED, log=f"{CHUNK}\n{MANIFEST}", task="7")
            REAL_NOTIFY("verify_failed", f"{HOST}/{STORE}/vm/100", FAILED, log=MANIFEST, task="8")  # the next task
        self.assertEqual(len(sent), 2)
        message = sent[0]["message"]
        heading = tl(REPORT_LANGUAGE, "notify.conductor_log_lines")
        self.assertLess(message.index(FAILED), message.index(heading))
        self.assertTrue(message.endswith(f"{CHUNK}\n{MANIFEST}"))
        self.assertEqual(
            sent[0]["title"],
            tl(REPORT_LANGUAGE, "notify.conductor_verify_failed_title", subject=f"{HOST}/{STORE}/vm/100"),
        )
        self.assertEqual(tl("de", "notify.conductor_verify_failed_title", subject="x"), "Verify fehlgeschlagen: x")


class BackupExcerpt(ExecCase):
    def test_a_failed_backup_keeps_its_lines_and_the_alarm_carries_the_others(self) -> None:
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, d, p)))
        self.act(self.action(100))
        lines = ["INFO: creating Proxmox Backup Server archive 'drive-scsi0.img.fidx'",
                 "ERROR: unable to open chunk store - permission denied",
                 "ERROR: Backup of VM 100 failed - job failed with err -5 - Input/output error"]  # fmt: skip
        self.fake.finish(self.own()["upid"], "job errors", log=lines)
        self.act(now=NOW + timedelta(minutes=1))
        row = db.get_own_task(self.own()["id"])
        self.assertIn("ERROR: unable to open chunk store - permission denied", row["log_excerpt"])
        ((kind, detail, params),) = sent
        self.assertEqual(kind, "backup_failed")
        self.assertIn("Input/output error", detail)
        self.assertEqual(params["log"].splitlines()[0], "ERROR: unable to open chunk store - permission denied")
        self.assertNotIn("Input/output error", params["log"])  # in the detail already

    def test_a_backup_that_waited_for_the_lock_keeps_nothing(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"], "job errors",
                         log=["INFO: trying to get global lock - waiting...",
                              "ERROR: can't acquire lock '/var/run/vzdump.lock' - got timeout"])  # fmt: skip
        self.act(now=NOW + timedelta(minutes=1))
        self.assertIsNone(db.get_own_task(self.own()["id"])["log_excerpt"])


HOST_A = "pbs-a.example.de"


class RunTabAndLog(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()
        observer.reset()
        self.now = datetime.now(UTC)  # the box shows the last 24 hours from now: only relative times below
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(HOST_A, "store-a", mode="active")
        self.fake = FakePbs(HOST_A, authid="t")
        self.fake.add_datastore("store-a")
        mp = pytest.MonkeyPatch()
        self.addCleanup(mp.undo)
        self.fake.patch(mp)
        self.conn_id = db.list_pbs_connections()[0]["id"]
        self.addCleanup(self._forget)

    @staticmethod
    def _forget() -> None:
        """Own tasks of "now" would make the next run's page tests see Backup Sentinel at work (the database stays)."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()

    def failed(self, excerpt: str, *, store: str = "store-a", upid: str | None = None) -> int:
        start = self.now - timedelta(hours=2)
        upid = upid or self.fake.request("POST", f"/api2/json/admin/datastore/{store}/verify",
                                         {"backup-type": "vm", "backup-id": "100"})  # fmt: skip
        task = db.record_own_task(pbs_host=HOST_A, store=store, grp="vm/100", kind="verify", upid=upid,
                                  started_at=start, ended_at=start + timedelta(minutes=10), ok=False, detail=FAILED,
                                  pbs_connection_id=self.conn_id)  # fmt: skip
        db.note_own_task_log(task, excerpt)
        db.insert_conductor_decisions([decision(None, "start_verify", start, start, mode="active", task_id=task)])
        return task

    def box(self, headers: dict = ADMIN) -> str:
        response = self.client.get("/clusters/a/conductor/run-fragment", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_a_failed_row_opens_its_escaped_excerpt_with_the_reason_inline(self) -> None:
        bad = "verify store-a:vm/100/x failed: <script>alert(1)</script> & more"
        self.failed(f"… 3 …\n{bad}\n{CHUNK}\nTASK ERROR: {FAILED}")
        box = self.box()
        cell = re.search(r'<td class="rt-says is-failed">.*?</td>', box, re.S).group(0)
        self.assertIn('<details class="rt-log" data-keep-open="rt-log-d', cell)
        summary = re.search(r"<summary>(.*?)</summary>", cell, re.S).group(1)
        self.assertEqual(
            summary,
            "failed – verify store-a:vm/100/x failed: &lt;script&gt;alert(1)&lt;/script&gt; &amp; more",
        )
        self.assertNotIn("<script>", box)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", cell)
        self.assertIn('<span class="rt-log-skip">… 3 lines left out …</span>', cell)
        self.assertIn('<pre class="rt-log-text" tabindex="0"', cell)
        self.assertIn(">Whole log</button>", cell)
        self.assertNotIn(">Whole log</button>", self.box(VIEWER))  # the live read is an admin's
        self.assertIn('class="rt-log"', self.box(VIEWER))  # the excerpt everybody sees

    def test_without_a_better_line_pbs_summary_stays(self) -> None:
        self.failed(f"TASK ERROR: {FAILED}")
        self.assertIn(f"<summary>failed – {FAILED}</summary>", self.box())

    def test_a_failed_task_stands_once_in_the_one_table(self) -> None:
        self.failed(f"{CHUNK}\nTASK ERROR: {FAILED}")
        box = self.box()
        self.assertEqual(box.count('<details class="rt-log"'), 1)  # its decision's row; no second row for the task
        self.assertNotIn("rt-jobs", box)

    def test_the_whole_log_is_read_live_for_an_admin_as_plain_text(self) -> None:
        upid = self.fake.request("POST", "/api2/json/admin/datastore/store-a/verify",
                                 {"backup-type": "vm", "backup-id": "100"})  # fmt: skip
        self.fake.finish(upid, ok=False, status=FAILED, log=["<b>not markup</b>", CHUNK])
        task = self.failed(CHUNK, upid=upid)
        response = self.client.get(f"/clusters/a/conductor/task-log/{task}", headers=ADMIN)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))
        self.assertEqual(response.text.splitlines(), ["starting verify_group", "<b>not markup</b>", CHUNK,
                                                      f"TASK ERROR: {FAILED}"])  # fmt: skip
        self.assertNotIn("x-log-truncated", response.headers)
        self.assertEqual(self.client.get(f"/clusters/a/conductor/task-log/{task}", headers=VIEWER).status_code, 403)
        self.assertEqual(self.client.get("/clusters/a/conductor/task-log/999", headers=ADMIN).status_code, 404)
        self.assertEqual(self.client.get(f"/clusters/none/conductor/task-log/{task}", headers=ADMIN).status_code, 404)

    def test_only_the_last_lines_with_a_note(self) -> None:
        upid = self.fake.request("POST", "/api2/json/admin/datastore/store-a/verify",
                                 {"backup-type": "vm", "backup-id": "100"})  # fmt: skip
        self.fake.finish(upid, ok=False, status=FAILED, log=[f"line {i}" for i in range(2500)])
        task = self.failed(CHUNK, upid=upid)
        response = self.client.get(f"/clusters/a/conductor/task-log/{task}", headers=ADMIN)
        self.assertEqual(len(response.text.splitlines()), 2000)
        self.assertEqual(response.text.splitlines()[-1], f"TASK ERROR: {FAILED}")
        self.assertEqual(response.headers["x-log-truncated"], str(2502 - 2000))

    def test_a_task_of_a_datastore_not_in_the_diagram_is_refused(self) -> None:
        start = self.now - timedelta(hours=1)
        foreign = db.record_own_task(pbs_host="pbs-z.example.de", store="other", grp="vm/100", kind="verify",
                                     upid="UPID:z", started_at=start, ended_at=start, ok=False,
                                     pbs_connection_id=self.conn_id)  # fmt: skip
        self.assertEqual(self.client.get(f"/clusters/a/conductor/task-log/{foreign}", headers=ADMIN).status_code, 404)

    def test_a_gone_log_says_so(self) -> None:
        task = self.failed(CHUNK, upid="UPID:pbs-a:00000001:00000002:00000003:6745A000:verify_group:store-a:t:")
        response = self.client.get(f"/clusters/a/conductor/task-log/{task}", headers=ADMIN)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.text, "The log is no longer on the PBS, or the PBS cannot be reached.")

    def test_the_note_for_a_group_not_verified_again(self) -> None:
        with mock.patch.object(
            observer, "verify_unchanged", return_value=frozenset({(HOST_A, "store-a", "", "vm/100")})
        ):
            box = self.box(VIEWER)
        self.assertIn(
            "Verify of vm100 vm/100 on pbs-a | store-a not started: the last verify of this group failed;"
            " nothing has changed since.",
            box,
        )

    def test_the_script_keeps_blocks_open_and_writes_the_log_as_text(self) -> None:
        from pathlib import Path

        script = (Path(__file__).resolve().parents[1] / "static/js/run-box.js").read_text()
        self.assertIn("details[data-keep-open][open]", script)
        self.assertIn("pre.textContent = entry.text", script)
        self.assertNotIn("innerHTML = entry", script)
        self.assertEqual(script.count("innerHTML"), 1)  # only the fragment (server-escaped markup)


class Migration40(unittest.TestCase):
    def test_a_database_without_40_gets_both_columns(self) -> None:
        self.addCleanup(db.init_db)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM schema_migrations WHERE version = 40")
            cur.execute("ALTER TABLE conductor_tasks DROP COLUMN IF EXISTS log_excerpt")
            cur.execute("ALTER TABLE conductor_tasks DROP COLUMN IF EXISTS group_snapshots")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [40])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = 'conductor_tasks'"
            )
            columns = {r["column_name"]: r["is_nullable"] for r in cur.fetchall()}
        self.assertEqual((columns["log_excerpt"], columns["group_snapshots"]), ("YES", "YES"))
        self.assertEqual(db_migrations.run_migrations(), [])

    def test_the_excerpt_goes_with_its_task_row(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_tasks RESTART IDENTITY")
            conn.commit()
        old = NOW - timedelta(days=100)
        task = db.record_own_task(pbs_host=HOST, store=STORE, kind="verify", started_at=old, ended_at=old, ok=False)
        db.note_own_task_log(task, "failed", [1, 2])
        self.assertEqual(db.trim_own_tasks(NOW - timedelta(days=90)), 1)
        self.assertIsNone(db.get_own_task(task))


def test_the_planner_documents_the_rule() -> None:
    assert "verify_unchanged" in planner.__doc__
