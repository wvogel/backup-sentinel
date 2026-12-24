"""Restore tests in the Run tab (stage 5): the lane, the gate's rows in the decisions table, the texts.
Pure except the last class (DB-gated: it truncates tables). Neutral names only."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.i18n import set_language
from app.services.conductor import restore_timeline as rt
from app.services.conductor import timeline_view as tv

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)
SINCE, UNTIL = NOW - tv.BACK, NOW + tv.AHEAD
HOST = "pbs-a.example.com"
NAMES = {HOST: "pbs-a"}
LANES = [{"id": f"ds:{HOST}/store-a", "kind": "datastore", "label": "x", "host": HOST, "store": "store-a"}]


def gate_row(i, at, reason, *, run_id=7, mode="active", kind="restore_test", cluster_id=1):
    return {
        "id": i,
        "decided_at": at,
        "cluster_id": cluster_id,
        "pbs_host": HOST,
        "store": "store-a",
        "ns": "",
        "grp": "vm/100",
        "kind": kind,
        "reason": reason,
        "mode": mode,
        "upid": f"restore-run:{run_id}",
    }


def run(run_id=7, *, started=None, finished=None, result=None, status="queued"):
    return {
        "id": run_id,
        "vm_id": 1,
        "vmid": 100,
        "guest_type": "qemu",
        "vm_name": "web",
        "status": status,
        "result": result,
        "trigger": "scheduled",
        "queued_at": NOW - timedelta(hours=3),
        "started_at": started,
        "finished_at": finished,
        "source_pbs": "pbs-a",
        "source_datastore": "store-a",
        "source_namespace": "",
    }


def shape(rows, runs):
    return rt.shape(rows, runs, SINCE, UNTIL, NOW, NAMES, BERLIN)


def box(restore=None, decisions=(), mode="dry_run"):
    data = {
        "now": NOW,
        "since": SINCE,
        "until": UNTIL,
        "lanes": list(LANES),
        "real": [],
        "virtual": [],
        "decisions": list(decisions),
    }
    if restore is not None:
        data["restore"] = restore
    info = tv.Info(cluster_id=1, cluster_mode="off", ds_modes={(HOST, "store-a"): mode})
    return tv.build(data, info, NAMES, BERLIN)


class Texts(unittest.TestCase):
    def setUp(self):
        set_language("de")


class RestoreLaneTests(Texts):
    def test_a_running_test_says_how_far_it_is_and_when_it_would_end(self):
        started = NOW - timedelta(minutes=62)
        copying = run(started=started, status="running") | {
            "phase": "restoring",
            "percent": 25,
            "phase_marks": [
                ["helper", (started).isoformat()],
                ["restoring", (NOW - timedelta(minutes=60)).isoformat()],
            ],
            "probe_ends_at": None,
        }
        # 60 min for a quarter: three more hours of copy, then what earlier tests took after theirs (10 min)
        (ran,) = rt.shape([], [copying], SINCE, UNTIL, NOW, NAMES, BERLIN, tail=600)["ran"]
        self.assertEqual(ran["expected_end"], NOW + timedelta(minutes=190))
        self.assertEqual(
            ran["tip"].split("\n")[2:],
            ["Stand: ⟦25 run⟧ 25 % · Wiederherstellen", "Fertig: ≈ 29.11. 00:10 (hochgerechnet)"],
        )
        lane = next(lane for lane in box({"planned": [], "ran": [ran], "rows": []})["lanes"] if lane["id"] == "restore")
        self.assertTrue(lane["rows"][0]["bars"][0]["guess_w"])  # the rest of it, dotted after the bar
        # nothing copied yet: nothing measured, no end named
        idle = copying | {"percent": 0}
        (ran,) = rt.shape([], [idle], SINCE, UNTIL, NOW, NAMES, BERLIN, tail=600)["ran"]
        self.assertIsNone(ran["expected_end"])
        self.assertEqual(ran["tip"].split("\n")[2:], ["Phase: Wiederherstellen"])
        # after the copy: its end plus what earlier tests took; never later than the checks' window
        booting = copying | {
            "phase": "booting",
            "percent": 100,
            "phase_marks": copying["phase_marks"] + [["network", (NOW - timedelta(minutes=4)).isoformat()]],
        }
        (ran,) = rt.shape([], [booting], SINCE, UNTIL, NOW, NAMES, BERLIN, tail=600)["ran"]
        self.assertEqual(ran["expected_end"], NOW + timedelta(minutes=6))
        self.assertEqual(ran["tip"].split("\n")[2:], ["Phase: Hochfahren", "Fertig: ≈ 21:06 (wie die letzten Tests)"])
        late = booting | {"phase": "probing", "probe_ends_at": NOW + timedelta(minutes=3)}
        (ran,) = rt.shape([], [late], SINCE, UNTIL, NOW, NAMES, BERLIN, tail=120)["ran"]
        self.assertEqual(ran["expected_end"], NOW + timedelta(minutes=3))
        self.assertEqual(ran["tip"].split("\n")[-1], "Fertig: spätestens 21:03")

    def test_the_time_after_the_copy_is_the_median_of_the_tests_that_tell(self):
        timings = [{"restoring": 900, "network": 20, "booting": 100, "probing": 60}, {"restoring": 50}]
        timings += [{"restoring": 5, "booting": 30, "probing": None}, {"restoring": 5, "network": 400}]
        self.assertEqual(rt.after_copy_seconds(timings), 180)
        self.assertIsNone(rt.after_copy_seconds([{"restoring": 50}]))

    def test_a_held_run_draws_a_wait_span_until_it_starts(self):
        wait_at, start_at = NOW - timedelta(hours=2), NOW - timedelta(minutes=50)
        started = start_at + timedelta(minutes=1)
        out = shape(
            [gate_row(1, wait_at, "restore_wait_gc"), gate_row(2, start_at, "restore_start")],
            [run(started=started, status="running")],
        )
        span, tick = out["planned"]
        self.assertEqual((span["start"], span["end"], span["tick"]), (wait_at, start_at, False))
        self.assertEqual((tick["start"], tick["tick"]), (start_at, True))
        (ran,) = out["ran"]
        self.assertEqual((ran["start"], ran["end"], ran["ok"]), (started, None, None))
        view = box(out)
        lane = next(lane for lane in view["lanes"] if lane["id"] == "restore")
        self.assertEqual(lane["label"], "Restore-Tests")
        (ran_row,) = lane["rows"]  # what ran only: a held test is not drawn (the restore page says why it waits)
        self.assertEqual(ran_row["caption"], "Läufe")  # named as the datastore lanes' row
        self.assertFalse(ran_row["virtual"])
        self.assertIn("is-restore", ran_row["bars"][0]["cls"])
        self.assertIn("is-running", ran_row["bars"][0]["cls"])
        self.assertEqual(lane, view["lanes"][-1])  # after the datastore lanes

    def test_a_still_waiting_run_draws_until_now(self):
        out = shape([gate_row(1, NOW - timedelta(hours=1), "restore_wait_busy_slow")], [run()])
        self.assertEqual(out["planned"][0]["end"], NOW)
        self.assertIn("wartet noch", out["planned"][0]["tip"])

    def test_a_wait_whose_run_was_deleted_does_not_wait_any_more(self):
        at = NOW - timedelta(hours=1)
        out = rt.shape([gate_row(1, at, "restore_wait_busy_slow")], [], SINCE, UNTIL, NOW, NAMES, BERLIN, {100: "web"})
        (bar,) = out["planned"]
        self.assertEqual(bar["end"], at)
        self.assertNotIn("wartet noch", bar["tip"])
        self.assertIn("Lauf gelöscht", bar["tip"])
        self.assertIn("web vm/100", bar["tip"])  # the guest's name, though the run is gone

    def test_a_wait_whose_run_left_the_queue_does_not_wait_any_more(self):
        at = NOW - timedelta(hours=1)
        out = shape([gate_row(1, at, "restore_wait_busy_slow")], [run(status="cancelled")])
        self.assertEqual(out["planned"][0]["end"], at)
        self.assertNotIn("wartet noch", out["planned"][0]["tip"])
        self.assertNotIn("Lauf gelöscht", out["planned"][0]["tip"])

    def test_a_scheduled_test_that_waits_is_no_row(self):
        # dozens wait for one datastore at a time; the backups and verifies waiting their turn are no rows either
        out = shape([gate_row(1, NOW - timedelta(hours=1), "restore_wait_gc")], [run()])
        self.assertEqual(out["rows"], [])
        self.assertEqual(len(out["planned"]), 1)  # the restore page and the light still learn why it waits

    def test_a_released_row_says_where_and_whom(self):
        (row,) = shape([gate_row(1, NOW - timedelta(hours=1), "restore_start")], [run()])["rows"]
        self.assertEqual((row["mode"], row["kind"]), ("active", "restore"))
        self.assertEqual(row["where"], ["pbs-a | store-a"])
        self.assertEqual((row["guest"], row["group"]), ("web", "vm/100"))

    def test_a_release_is_ok_and_says_so(self):
        (row,) = shape([gate_row(1, NOW - timedelta(hours=1), "restore_start")], [run()])["rows"]
        self.assertEqual((row["state"], row["outcome"]), ("Freigegeben", "ok"))

    def test_dry_run_rows_say_dry_run_never_trockenlauf(self):
        out = shape(
            [
                gate_row(1, NOW - timedelta(hours=2), "restore_wait_gc", mode="dry_run"),
                gate_row(2, NOW - timedelta(hours=1), "restore_start", mode="dry_run"),
            ],
            [run()],
        )
        states = [r["state"] for r in out["rows"]]
        self.assertEqual(states, ["Dry-Run: würde starten"])  # the wait is no row
        self.assertEqual({r["mode"] for r in out["rows"]}, {"virtual"})
        self.assertEqual({r["outcome"] for r in out["rows"]}, {""})
        texts = " ".join(str(v) for r in out["rows"] for v in r.values()) + " ".join(p["tip"] for p in out["planned"])
        self.assertNotIn("Trocken", texts)
        self.assertNotIn("Probelauf", texts)

    def test_manual_row_says_it_started_anyway(self):
        (row,) = shape([gate_row(1, NOW - timedelta(hours=1), "restore_wait_gc", kind="restore_test_manual")], [run()])[
            "rows"
        ]
        self.assertEqual(row["state"], "Manuell gestartet trotz: GC läuft auf pbs-a | store-a")
        self.assertEqual(row["outcome"], "")  # never held
        (bar,) = shape([gate_row(1, NOW - timedelta(hours=1), "restore_wait_gc", kind="restore_test_manual")], [run()])[
            "planned"
        ]
        self.assertTrue(bar["tick"])

    def test_every_wait_reason_has_words_in_both_languages(self):
        from app.services.conductor import planner, restore_gate

        for lang in ("de", "en"):
            set_language(lang)
            for reason in (*planner.RESTORE_WAITS, *restore_gate.GATE_WAITS):
                words = rt.reason_words(reason, "store-a", "pbs-a")
                self.assertNotIn("conductor.", words, (lang, reason))
        set_language("de")

    def test_no_restore_lane_without_bars(self):
        self.assertNotIn("restore", [lane["id"] for lane in box()["lanes"]])
        self.assertNotIn("restore", [lane["id"] for lane in box({"planned": [], "ran": [], "rows": []})["lanes"]])
        old = shape([gate_row(1, SINCE - timedelta(hours=30), "restore_start")], [run()])
        self.assertNotIn("restore", [lane["id"] for lane in box(old)["lanes"]])

    def test_a_waiting_test_takes_no_place_in_the_table(self):
        start = NOW - timedelta(hours=20)
        ordinary = [
            {
                "id": 1000 + i,
                "kind": "verify",
                "group": "vm/1",
                "guest": None,
                "start": start + timedelta(minutes=i),
                "end": start + timedelta(minutes=i + 1),
                "reason": "",
                "aborted": False,
                "abort_reason": "",
                "decided_at": start + timedelta(hours=1, minutes=i),
                "aborted_at": None,
                "host": HOST,
                "store": "store-a",
                "ns": "",
                "node": "",
                "src_host": "",
                "src_store": "",
                "lanes": [],
            }
            for i in range(40)
        ]
        held = shape([gate_row(1, NOW - timedelta(hours=23), "restore_wait_gc")], [run()])
        view = box(held, decisions=ordinary)
        ids = [r["id"] for r in view["decisions"]]
        self.assertNotIn(1, ids)
        self.assertEqual(len(ids), tv.LATEST_DECISIONS)

    def test_a_finished_run_shows_its_result(self):
        started = NOW - timedelta(hours=3)
        out = shape([], [run(started=started, finished=started + timedelta(hours=1), result="failed", status="failed")])
        self.assertEqual(out["ran"][0]["ok"], False)
        view = box(out)
        lane = next(lane for lane in view["lanes"] if lane["id"] == "restore")
        self.assertIn("is-failed", lane["rows"][0]["bars"][0]["cls"])
        ok = shape(
            [], [run(started=started, finished=started + timedelta(hours=1), result="limited", status="limited")]
        )
        self.assertTrue(ok["ran"][0]["ok"])

    def test_the_light_dialog_says_why_a_restore_test_waits(self):
        from app.services.conductor import page
        from app.services.conductor.light import LightLine

        line = page._light_line(LightLine("wait_restore", "store-a | vm/100", NOW, "restore_wait_gc"), NOW, pbs="pbs-a")
        # never a datastore without its PBS
        self.assertEqual(line["text"], "Restore-Test pbs-a | store-a | vm/100 wartet: GC läuft auf pbs-a | store-a")
        due = page._light_line(LightLine("due_restore", "store-a | vm/100", NOW, "due"), NOW)
        self.assertEqual(due["text"], "Restore-Test store-a | vm/100")

    def test_queue_text(self):
        note = {"reason": "restore_wait_gc", "mode": "active", "store": "store-a", "pbs": HOST}
        self.assertEqual(rt.queue_text(note), f"Wartet auf den Ablauf: GC läuft auf {HOST} | store-a")
        self.assertEqual(
            rt.queue_text({**note, "mode": "dry_run"}), f"Dry-Run: würde warten – GC läuft auf {HOST} | store-a"
        )
        self.assertEqual(rt.queue_text(None), "")

    def test_queue_text_names_the_task_it_waits_for(self):
        from datetime import UTC, datetime
        from unittest import mock
        from zoneinfo import ZoneInfo

        tz, now = ZoneInfo("UTC"), datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
        started = datetime(2026, 1, 5, 9, 37, tzinfo=UTC)
        holder = {"kind": "verify", "ns": "", "group": "vm/103", "started": started, "upid": "UPID:x"}
        note = {
            "reason": "restore_wait_busy_slow",
            "mode": "active",
            "store": "store-a",
            "pbs": HOST,
            "pbs_name": HOST,
            "holder": holder,
        }
        where = f"{HOST} | store-a"

        def shown(key):
            return f"NAME {tuple(key)[3]}"

        with mock.patch.object(rt, "_holder_end", return_value=None):
            self.assertIn("Wartet auf Verify ", rt.queue_text(note, now, tz, shown))
            self.assertTrue(rt.queue_text(note, now, tz, shown).endswith(f"vm/103 auf {where} (läuft seit 09:37)"))
            just = {**note, "holder": {**holder, "started": None}}
            self.assertTrue(rt.queue_text(just, now, tz, shown).endswith(f"vm/103 auf {where}"))
        with mock.patch.object(rt, "_holder_end", return_value=datetime(2026, 1, 5, 22, 30, tzinfo=UTC)):
            said = rt.queue_text(note, now, tz, shown)
            self.assertTrue(said.startswith("Wartet voraussichtlich bis 22:30 auf Verify "), said)
            self.assertTrue(said.endswith(f"vm/103 auf {where}"), said)
            dry = rt.queue_text({**note, "mode": "dry_run"}, now, tz, shown)
            self.assertTrue(dry.startswith("Dry-Run: würde warten voraussichtlich bis 22:30 auf Verify "), dry)
        with mock.patch.object(rt, "_holder_end", return_value=datetime(2026, 1, 6, 1, 5, tzinfo=UTC)):
            self.assertIn("voraussichtlich bis 06.01. 01:05 auf", rt.queue_text(note, now, tz, shown))  # another day

    def test_a_task_in_a_namespace_is_named_by_its_guest(self):
        """A task's worker id spells its namespace "ns/a": the guest is looked up under "a" (else the group
        stood alone), and the place names the namespace."""
        from datetime import UTC, datetime
        from unittest import mock
        from zoneinfo import ZoneInfo

        now = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
        holder = {"kind": "verify", "ns": "ns/site-a", "group": "vm/103", "started": now, "upid": "UPID:x"}
        note = {"reason": "restore_wait_busy_slow", "mode": "active", "store": "store-a", "pbs": HOST, "pbs_name": HOST}
        asked = []

        def shown(key):
            asked.append(tuple(key))
            return "NAME vm/103"

        with mock.patch.object(rt, "_holder_end", return_value=None):
            parts = rt.queue_note_shown({**note, "holder": holder}, now, ZoneInfo("UTC"), shown)["parts"]
        self.assertEqual(asked, [(HOST, "store-a", "site-a", "vm/103")])
        self.assertEqual((parts["guest"], parts["store"]), ("NAME vm/103", f"{HOST} | store-a | site-a"))


@unittest.skipUnless(os.environ.get("BSENTINEL_DB_TESTS") == "1", "database test (truncates tables)")
class LoadTests(Texts):
    def setUp(self):
        super().setUp()
        from app import db, db_restore

        db.init_db()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_decisions RESTART IDENTITY CASCADE")
            conn.commit()
        self.cids = []
        self.vms = {}
        for slug in ("pve-berlin", "pve-hamburg"):
            db.create_cluster(slug, slug, f"https://{slug}.example.com:8006", "secret")
            cid = db.get_cluster_by_slug(slug)["id"]
            self.cids.append(cid)
            db.sync_cluster_inventory(
                cid,
                [{"name": "pve1", "status": "online"}],
                [
                    {
                        "node_name": "pve1",
                        "vmid": 100,
                        "name": f"web-{slug}",
                        "backup_kind": "daily",
                        "last_backup_at": None,
                    }
                ],
            )
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT id FROM vms WHERE cluster_id = %s", (cid,))
                self.vms[cid] = cur.fetchone()["id"]
        self.db, self.db_restore = db, db_restore

    def test_runs_of_other_clusters_are_not_drawn(self):
        mine, other = self.cids
        now = datetime.now(UTC)
        for cid in (mine, other):
            run_id = self.db_restore.create_run(self.vms[cid])
            self.db_restore.update_run(run_id, status="running", started_at=now - timedelta(hours=1))
            self.db.insert_conductor_decisions(
                [
                    {
                        **gate_row(0, now - timedelta(hours=2), "restore_wait_gc", run_id=run_id, cluster_id=cid),
                        "virtual_start": now - timedelta(hours=2),
                        "virtual_end": now - timedelta(hours=2),
                        "ended": True,
                        "node": "",
                        "src_host": "",
                        "src_store": "",
                    }
                ]
            )
        out = rt.load(mine, now - tv.BACK, now + tv.AHEAD, now, NAMES, BERLIN)
        self.assertEqual(out["rows"], [])  # a wait is no row
        self.assertEqual([b["guest"] for b in out["ran"]], ["web-pve-berlin"])
        self.assertEqual(len(out["planned"]), 1)
