"""Backup Sentinel's emergency prune jobs (dead-man's switch): the pure parts, the push against the fake PBS and the
database (gated: TRUNCATEs tables), the hand-back and the return from an emergency."""

import logging
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from fake_pbs import FakePbs, _calendar

from app.services.conductor import emergency, job_retention, observer
from app.services.conductor.model import Snap
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import MARK

HOST = "pbs-frankfurt.example.com"
STORE = "nas-a"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
BERLIN = ZoneInfo("Europe/Berlin")
AUTHID = "sentinel@pbs!conductor"


# --- pure ------------------------------------------------------------------------------------------


class PureTests(unittest.TestCase):
    def test_job_id_is_stable_short_unique_and_a_pbs_name(self) -> None:
        ids = {emergency.job_id(s, ns) for s in ("nas-a", "nas-b") for ns in ("", "a", "a/b", "b")}
        self.assertEqual(len(ids), 8)
        for jid in ids:
            self.assertTrue(jid.startswith("bs-emg-"))
            self.assertLessEqual(len(jid), 32)
            self.assertRegex(jid, r"^[A-Za-z0-9_][A-Za-z0-9._\-]*$")
        self.assertEqual(emergency.job_id("nas-a", "a"), emergency.job_id("nas-a", "a"))
        # the pair is hashed, not concatenated: ("a", "b/c") and ("a/b", "c") differ
        self.assertNotEqual(emergency.job_id("nas-a", "b"), emergency.job_id("nas-ab", ""))

    def test_the_comment_carries_the_mark_first(self) -> None:
        self.assertTrue(emergency.COMMENT.startswith(MARK))
        self.assertLessEqual(len(emergency.COMMENT), 128)

    def test_keep_is_the_most_generous(self) -> None:
        daily = {"keep-daily": 30, "keep-monthly": 6}
        weekly = {"keep-weekly": 5, "keep-monthly": 12}
        offsite = {"keep-last": 4}
        override = {"keep-daily": 60, "keep-yearly": 2}
        short = {"keep-last": 1}
        keep = emergency.keep_for([daily, weekly, offsite], [override, short])
        self.assertEqual(
            keep, {"keep-last": 4, "keep-daily": 60, "keep-weekly": 5, "keep-monthly": 12, "keep-yearly": 2}
        )
        # never stricter than any single source, in every option that source uses
        for source in (daily, weekly, offsite, override, short):
            for option, value in source.items():
                self.assertGreaterEqual(keep[option], value, (source, option))
        self.assertEqual(list(keep), [k for k in KEEP_KEYS if k in keep])  # PBS's order
        self.assertEqual(emergency.keep_for([daily], []), daily)

    def test_the_job_fires_after_days_nothing_pruned_and_must_not_delete_more_then_either(self) -> None:
        # rev2: a daily history pruned by {keep-monthly 8} up to a month's end, then 7 days without Backup Sentinel:
        # the merged job takes the new week's slots and deletes the only snapshot of the old month.
        sources = [{"keep-monthly": 8}, {"keep-daily": 1, "keep-weekly": 2}]
        keep = emergency.keep_for([], sources)
        self.assertEqual(keep, {"keep-daily": 1, "keep-weekly": 2, "keep-monthly": 8})
        self.assertTrue(emergency.mixed(keep, sources))
        # the same options with values >= are not safe by themselves either after the unpruned gap (rev2)
        rule, wider = {"keep-weekly": 1, "keep-monthly": 8}, {"keep-weekly": 2, "keep-monthly": 12}
        self.assertTrue(job_retention.dominates(wider, rule))
        self.assertTrue(job_retention.gap_loses(rule, wider, emergency.GAP_DAYS))

    def test_identical_retentions_are_always_safe(self) -> None:
        same = [{"keep-daily": 30, "keep-monthly": 6}, {"keep-daily": 30, "keep-monthly": 6}]
        self.assertFalse(emergency.mixed(emergency.keep_for([], same), same))
        self.assertFalse(job_retention.gap_loses({"keep-last": 3}, {"keep-last": 3}, 7))

    def test_a_maximum_that_could_delete_more_than_a_groups_own_rule_is_mixed(self) -> None:
        # PBS's prune is not monotone: {keep-monthly 5} + {keep-weekly 1} -> {keep-monthly 5, keep-weekly 1}
        # can delete the only snapshot of a month the first group's own rule keeps.
        sources = [{"keep-monthly": 5}, {"keep-weekly": 1}]
        keep = emergency.keep_for([], sources)
        self.assertEqual(keep, {"keep-weekly": 1, "keep-monthly": 5})
        self.assertTrue(emergency.mixed(keep, sources))
        # the same option set (values <=) is safe; so is a simulated superset
        self.assertFalse(emergency.mixed({"keep-daily": 30}, [{"keep-daily": 30}, {"keep-daily": 7}]))
        same = [{"keep-daily": 30, "keep-monthly": 6}, {"keep-last": 50, "keep-daily": 7}]
        self.assertFalse(emergency.mixed(emergency.keep_for([], same), same))

    def test_schedule_first_fires_seven_days_after_the_last_sign_of_life(self) -> None:
        # 12:00 UTC = 13:00 Berlin; 7 days later 13:00 → the first 03:00 after it is the morning after.
        self.assertEqual(emergency.schedule(NOW, BERLIN), "2026-12-07 03:00")
        early = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)  # 02:00 Berlin → 03:00 on day 7 is after it
        self.assertEqual(emergency.schedule(early, BERLIN), "2026-12-06 03:00")
        for alive in (NOW, early, datetime(2026, 3, 25, 1, 59, tzinfo=UTC), datetime(2026, 10, 24, 2, 0, tzinfo=UTC)):
            text = emergency.schedule(alive, BERLIN)
            fire = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BERLIN)
            self.assertGreaterEqual(fire, alive + timedelta(days=7), alive)
            self.assertLess(fire, alive + timedelta(days=8), alive)
            self.assertEqual(_calendar("schedule", text), text)  # a calendar event PBS accepts
        # pushed once a day: the wanted string only changes at 03:00 local
        texts = {emergency.schedule(NOW + timedelta(hours=h), BERLIN) for h in range(0, 14)}
        self.assertEqual(texts, {"2026-12-07 03:00"})
        self.assertEqual(emergency.schedule(NOW + timedelta(hours=14, minutes=1), BERLIN), "2026-12-08 03:00")

    def test_fired_since_keeps_finished_prune_job_runs_after_the_last_sign_of_life(self) -> None:
        def row(kind, started, group="", ended=True):
            return {"host": HOST, "store": STORE, "kind": kind, "group": group, "started": started,
                    "ended": started + timedelta(minutes=5) if ended else None, "ok": True, "upid": str(started)}  # fmt: skip

        later = NOW + timedelta(days=7)
        history = [
            row("prune", NOW - timedelta(days=1)),  # before
            row("prune", later),
            row("prune", later, group="vm/100"),  # a group prune: Backup Sentinel's or someone's, no job run
            row("gc", later),
            row("prune", later + timedelta(hours=1), ended=False),  # still running
        ]
        runs = emergency.fired_since(history, NOW)
        self.assertEqual([r["started"] for r in runs], [later])


class PruneJobAttributionTests(unittest.TestCase):
    """Observer: a `prunejob` run (worker id = store only) marks groups pruned only through the job config."""

    def setUp(self) -> None:
        self.snaps = {
            (HOST, STORE, ns, "vm/100"): (Snap(NOW - timedelta(days=1), NOW - timedelta(days=1), True, True),)
            for ns in ("", "a", "a/b", "c")
        }
        self.run = {"host": HOST, "store": STORE, "ns": "", "group": "", "kind": "prune", "ok": True,
                    "started": NOW - timedelta(hours=2), "ended": NOW - timedelta(hours=1)}  # fmt: skip

    def pruned(self, jobs) -> set[str]:
        last_prune, _nb, _est = observer._group_history([self.run], self.snaps, {(HOST, STORE): jobs})
        return {key[2] for key in last_prune}

    def test_an_emergency_run_marks_only_its_namespace_pruned(self) -> None:
        job = {"id": emergency.job_id(STORE, "a"), "ns": "a", "max-depth": 0, "comment": emergency.COMMENT}
        self.assertEqual(self.pruned([job]), {"a"})  # not the child a/b, not the root, not c

    def test_a_job_with_depth_or_without_ns_covers_what_pbs_covers(self) -> None:
        self.assertEqual(self.pruned([{"id": "j", "ns": "a"}]), {"a", "a/b"})  # no max-depth: full depth
        self.assertEqual(self.pruned([{"id": "j", "ns": "a", "max-depth": "1"}]), {"a", "a/b"})
        self.assertEqual(self.pruned([{"id": "j"}]), {"", "a", "a/b", "c"})  # no ns: the whole store
        self.assertEqual(self.pruned([{"id": "j", "max-depth": 0}]), {""})

    def test_a_run_with_several_enabled_prune_jobs_or_none_marks_nothing(self) -> None:
        one = {"id": emergency.job_id(STORE, "a"), "ns": "a", "max-depth": 0}
        two = {"id": emergency.job_id(STORE, "c"), "ns": "c", "max-depth": 0}
        self.assertEqual(self.pruned([one, two]), set())
        self.assertEqual(self.pruned([]), set())
        last_prune, _nb, _est = observer._group_history([self.run], self.snaps)  # no job configs at all
        self.assertEqual(last_prune, {})

    def test_a_job_without_its_configuration_marks_nothing(self) -> None:
        self.assertEqual(self.pruned([None]), set())  # M6: no raw config stored: not attributed, not depth 7

    def test_a_group_prune_still_marks_its_group(self) -> None:
        row = {**self.run, "ns": "c", "group": "vm/100"}
        last_prune, _nb, _est = observer._group_history([row], self.snaps, {})
        self.assertEqual(set(last_prune), {(HOST, STORE, "c", "vm/100")})


# --- against the fake PBS and the database ----------------------------------------------------------

DB = os.environ.get("BSENTINEL_DB_TESTS") == "1"


@unittest.skipUnless(DB, "set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")
class PushTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from app import db

        db.init_db()

    def setUp(self) -> None:
        from app import db
        from app.services.conductor import executor, readiness

        self.db = db
        emergency.reset()
        observer.reset()
        readiness.reset()
        executor.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_route, conductor_datastore, conductor_namespace,"
                " conductor_pbs, conductor_decisions, conductor_tasks, conductor_takeover, conductor_switches,"
                " notification_dedup RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.upsert_pbs_connection(
            self.cid,
            {
                "name": "pbs-frankfurt",
                "api_url": f"https://{HOST}:8007",
                "api_token_id": AUTHID,
                "api_token_secret": "s",
            },
        )
        self.conn = executor.connection_for(HOST)
        self.pid = self.conn["id"]
        self.fake = FakePbs(HOST)
        self.fake.now = NOW
        self.fake.add_datastore(STORE)
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake.patch(patcher)
        # `remove` (the hand-back) reads the clock itself: the tests' NOW, not the wall clock - its warnings
        # are deduplicated per day, so a remove on the real date followed by a push on NOW's date logs again.
        patcher.setattr(emergency, "_now", lambda: NOW)
        db.set_conductor_datastore(HOST, STORE, mode="active", active_since=NOW - timedelta(days=1))
        self.groups({"": ["vm/100"], "a": ["vm/101"], "a/b": ["vm/102"]})
        # The takeover writes a retention row for every namespace (an active datastore prunes no namespace
        # without one): here the daily default.
        for ns in ("", "a", "a/b"):
            db.set_conductor_namespace(HOST, STORE, ns, {"keep-daily": 30, "keep-monthly": 6}, None)

    # --- helpers ---

    def groups(self, by_ns: dict[str, list[str]]) -> None:
        listed = {}
        for ns, groups in by_ns.items():
            rows = []
            for group in groups:
                btype, bid = group.split("/")
                rows.append({"backup_type": btype, "backup_id": bid, "backup_time": int(NOW.timestamp()) - 86400})
                self.fake.add_snapshot(STORE, btype, bid, NOW - timedelta(days=1), ns=ns)
            listed[(STORE, ns)] = rows
        self.db.replace_pbs_snapshots(self.pid, listed)

    def sync_configs(self) -> None:
        """The hourly job-config sync: the fake's prune jobs into scheduled_jobs."""
        from app.services import pbs

        self.db.replace_scheduled_jobs(("pbs", self.pid), pbs.fetch_pbs_job_configs(dict(self.conn)), kinds={"prune"})

    def writes(self) -> list[tuple[str, str, dict]]:
        return [(m, p, {k: v for k, v in d.items() if k != "digest"}) for m, p, d in self.fake.calls if m != "GET"]

    def job(self, ns: str) -> dict:
        return self.fake.jobs["prune"][emergency.job_id(STORE, ns)]

    def push(self, at: datetime = NOW) -> None:
        emergency.push(at)

    # --- creating and pushing ---

    def test_push_creates_one_job_per_namespace_this_namespace_only(self) -> None:
        self.push()
        self.assertEqual(len(self.fake.jobs["prune"]), 3)
        for ns in ("", "a", "a/b"):
            job = self.job(ns)
            self.assertEqual(job["store"], STORE)
            self.assertEqual(str(job.get("ns") or ""), ns)
            self.assertEqual(int(job["max-depth"]), 0)  # never a child namespace
            self.assertEqual(job["comment"], emergency.COMMENT)
            self.assertEqual(job["schedule"], "2026-12-07 03:00")
            self.assertEqual({k: int(job[k]) for k in KEEP_KEYS if k in job}, {"keep-daily": 30, "keep-monthly": 6})
        remembered = self.db.list_takeover(HOST, STORE)
        self.assertEqual({r["kind"] for r in remembered}, {"emergency_prune"})
        self.assertEqual({r["original"]["ns"] for r in remembered}, {"", "a", "a/b"})

    def test_push_writes_once_a_day(self) -> None:
        self.push()
        self.fake.calls.clear()
        self.push(NOW + timedelta(minutes=1))
        self.push(NOW + timedelta(hours=10))
        self.assertEqual(self.fake.calls, [], "the same day: nothing is asked or written")
        tomorrow = NOW + timedelta(days=1)
        self.push(tomorrow)
        self.push(tomorrow + timedelta(minutes=1))
        puts = [(m, p, d) for m, p, d in self.writes()]
        self.assertEqual(len(puts), 3)  # one PUT per job, once
        self.assertTrue(all(m == "PUT" and d == {"schedule": "2026-12-08 03:00"} for m, _p, d in puts), puts)
        # after a restart the stored job configuration says the schedule is current: no write again
        self.sync_configs()
        emergency.reset()
        self.fake.calls.clear()
        self.push(tomorrow + timedelta(minutes=2))
        self.assertEqual(self.writes(), [])
        self.assertEqual([p for _m, p, _d in self.fake.calls], ["/nodes/localhost/time"])  # the PBS's zone, once

    def test_a_stop_set_during_the_push_stops_the_next_schedule_write(self) -> None:
        self.push()
        self.fake.calls.clear()
        real = emergency.pbs_write.set_job_schedule

        def write_then_stop(*args, **kw):
            result = real(*args, **kw)
            self.db.set_switch("global", "", "stop", None, "alice@example.com")
            return result

        with mock.patch.object(emergency.pbs_write, "set_job_schedule", side_effect=write_then_stop):
            self.push(NOW + timedelta(days=1))
        self.assertEqual(len(self.writes()), 1)  # the first of three; the stop holds the other two

    def test_push_survives_an_unreachable_pbs(self) -> None:
        self.fake.deny("/config/prune")
        with self.assertLogs("app.services.conductor.emergency", level=logging.WARNING) as logs:
            self.push()
            self.push(NOW + timedelta(minutes=1))  # held: not asked again yet
            self.push(NOW + timedelta(minutes=20))  # asked again, still failing: logged once a day
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(sum(1 for m, p, _d in self.fake.calls if p == "/config/prune"), 2)
        self.assertEqual(self.fake.jobs["prune"], {})
        self.fake._denied.clear()
        self.push(NOW + timedelta(minutes=40))
        self.assertEqual(len(self.fake.jobs["prune"]), 3)

    def test_push_runs_even_when_the_observer_raises(self) -> None:
        from app.web import sync

        with mock.patch.object(observer, "observe_full", side_effect=RuntimeError("observer broken")):
            sync.conductor_tick()  # the real clock: the jobs are created whatever the engine does
        self.assertEqual(len(self.fake.jobs["prune"]), 3)

    def test_a_failing_push_does_not_stop_the_tick(self) -> None:
        from app.services.conductor import engine
        from app.web import sync

        with (
            mock.patch.object(emergency, "push", side_effect=RuntimeError("push broken")),
            mock.patch.object(engine, "tick") as tick,
        ):
            sync.conductor_tick()
        tick.assert_called_once()

    def test_unresolvable_retention_pushes_the_schedule_but_creates_and_changes_nothing(self) -> None:
        self.push()
        self.db.set_conductor_namespace(HOST, STORE, "a", {"keep-last": 99}, None)
        self.groups({"": ["vm/100"], "a": ["vm/101"], "a/b": ["vm/102"], "new": ["vm/103"]})
        self.fake.calls.clear()
        with mock.patch.object(observer, "_retention_guests", side_effect=RuntimeError("plans unreadable")):
            self.push(NOW + timedelta(days=1))
        writes = self.writes()
        self.assertEqual({d.get("schedule") for _m, _p, d in writes}, {"2026-12-08 03:00"})
        self.assertTrue(all(m == "PUT" and set(d) == {"schedule"} for m, _p, d in writes), writes)
        self.assertNotIn(emergency.job_id(STORE, "new"), self.fake.jobs["prune"])
        self.assertNotIn("keep-last", self.job("a"))

    def test_a_blocked_datastore_keeps_its_old_keep(self) -> None:
        self.push()
        self.db.set_conductor_namespace(HOST, STORE, "a", {"keep-last": 1}, None)
        real = observer._retention_guests

        def blocked(*args, **kwargs):
            found = real(*args, **kwargs)
            found.blocked.add((HOST, STORE))
            return found

        with mock.patch.object(observer, "_retention_guests", side_effect=blocked):
            self.push(NOW + timedelta(days=1))
        self.assertEqual(int(self.job("a")["keep-daily"]), 30)
        self.assertNotIn("keep-last", self.job("a"))
        self.assertEqual(self.job("a")["schedule"], "2026-12-08 03:00")

    def test_a_keep_change_is_written_and_a_dropped_option_removed(self) -> None:
        self.push()
        self.db.set_conductor_namespace(HOST, STORE, "a", {"keep-last": 3, "keep-daily": 40}, None)
        self.fake.calls.clear()
        self.push(NOW + timedelta(minutes=1))
        job = self.job("a")
        self.assertEqual({k: int(job[k]) for k in KEEP_KEYS if k in job}, {"keep-last": 3, "keep-daily": 40})
        self.assertEqual(int(job["max-depth"]), 0)
        paths = {p for _m, p, _d in self.writes()}
        self.assertEqual(paths, {f"/config/prune/{emergency.job_id(STORE, 'a')}"})  # only that job
        self.fake.calls.clear()
        self.push(NOW + timedelta(minutes=2))
        self.assertEqual(self.fake.calls, [])

    def test_a_guest_override_raises_the_keep_of_its_namespace(self) -> None:
        with self.db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 101, 'vm101',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        self.db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "a"}],
        )
        self.db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        self.db.upsert_guest_conductor(vm_id, c_retention={"keep-last": 50, "keep-daily": 7})
        self.push()
        keep = {k: int(self.job("a")[k]) for k in KEEP_KEYS if k in self.job("a")}
        self.assertEqual(keep, {"keep-last": 50, "keep-daily": 30, "keep-monthly": 6})
        root = {k: int(self.job("")[k]) for k in KEEP_KEYS if k in self.job("")}
        self.assertEqual(root, {"keep-daily": 30, "keep-monthly": 6})  # the override stays in its namespace

    def test_an_unplaceable_guest_blocks_only_the_namespaces_its_cluster_writes_into(self) -> None:
        with self.db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 101, 'vm101',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        self.db.upsert_guest_conductor(vm_id, c_backup="none")  # "no backup": its old group cannot be placed
        self.db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "a"}],
        )
        self.db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        self.groups({"": ["vm/100"], "a": ["vm/101"], "a/b": ["vm/102", "vm/101"]})
        self.push()
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])  # vm/101 lives in a: blocked
        self.assertIn(emergency.job_id(STORE, "a/b"), self.fake.jobs["prune"])  # the cluster never writes there
        (row,) = [u for u in emergency.uncovered_rows(HOST, STORE) if u[0] == "a"]
        self.assertEqual(row[1], "unplaced")
        self.assertEqual(row[2], {"guest": "vm101 (101)", "cluster": "pve-berlin"})

    def test_an_unplaced_guest_of_one_cluster_leaves_another_clusters_namespace_alone(self) -> None:
        self.db.create_cluster("pve-hamburg", "pve-hamburg", "https://pve-hamburg.example.de:8006", "secret")
        other = self.db.get_cluster_by_slug("pve-hamburg")["id"]
        self.db.upsert_pbs_connection(
            other,
            {
                "name": "pbs-frankfurt",
                "api_url": f"https://{HOST}:8007",
                "api_token_id": AUTHID,
                "api_token_secret": "s",
            },
        )
        self.db.set_conductor_namespace(HOST, STORE, "b", {"keep-daily": 30, "keep-monthly": 6}, None)
        self.groups({"": ["vm/100"], "a": ["vm/100"], "b": ["vm/100"]})
        self.guest(self.cid, 100, "a", c_backup="none")  # cluster A's vm 100: unplaced, writes into a only
        self.guest(other, 100, "b", c_retention={"keep-last": 7})  # cluster B's vm 100: placed in b
        self.push()
        self.assertIn(emergency.job_id(STORE, "b"), self.fake.jobs["prune"])
        self.assertEqual(int(self.job("b")["keep-last"]), 7)
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
        # the observer itself: B's group keeps its retention, A's group in a gets none
        hosts = {self.pid: HOST}
        clusters = {c["id"]: c for c in self.db.list_clusters()}
        settings = {s["cluster_id"]: s for s in self.db.list_conductor_clusters()}
        found = observer._retention_guests(clusters, settings, hosts, [])
        ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in self.db.list_conductor_namespaces()}
        resolved = observer._retention(
            [(HOST, STORE, "a", "vm/100"), (HOST, STORE, "b", "vm/100")], found.guests, set(), ns_rows, {}, {},
            found.unplaced,
        )  # fmt: skip
        self.assertEqual(resolved, {(HOST, STORE, "b", "vm/100"): {"keep-last": 7}})

    def test_on_a_shared_namespace_an_unplaced_guest_of_cluster_a_blocks_the_same_vmid_of_cluster_b(self) -> None:
        """Pinned as intended: both clusters write into the SAME namespace, so A's unplaceable vm 100 and B's
        vm 100 are the same group there; it cannot be told whose snapshots it holds - no retention (fail closed)."""
        self.db.create_cluster("pve-hamburg", "pve-hamburg", "https://pve-hamburg.example.de:8006", "secret")
        other = self.db.get_cluster_by_slug("pve-hamburg")["id"]
        self.db.upsert_pbs_connection(
            other, {"name": "pbs-frankfurt", "api_url": f"https://{HOST}:8007", "api_token_id": AUTHID,
                    "api_token_secret": "s"},
        )  # fmt: skip
        self.groups({"": ["vm/100"], "a": ["vm/100", "vm/101"]})
        self.guest(self.cid, 100, "a", c_backup="none")  # cluster A's vm 100: unplaced, writes into a
        self.guest(other, 100, "a", c_retention={"keep-last": 7})  # cluster B's vm 100: placed in the same a
        hosts = {self.pid: HOST}
        clusters = {c["id"]: c for c in self.db.list_clusters()}
        settings = {s["cluster_id"]: s for s in self.db.list_conductor_clusters()}
        found = observer._retention_guests(clusters, settings, hosts, [])
        self.assertIn((HOST, STORE, "a", "vm/100"), found.unplaced)
        ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in self.db.list_conductor_namespaces()}
        resolved = observer._retention(
            [(HOST, STORE, "a", "vm/100"), (HOST, STORE, "a", "vm/101")], found.guests, set(), ns_rows, {}, {},
            found.unplaced,
        )  # fmt: skip
        self.assertNotIn((HOST, STORE, "a", "vm/100"), resolved)  # B's guest gets no retention there either
        self.assertIn((HOST, STORE, "a", "vm/101"), resolved)
        self.push()
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])

    def test_a_namespace_set_to_do_not_prune_gets_no_job_and_loses_its_job(self) -> None:
        self.push()
        self.db.set_conductor_namespace(HOST, STORE, "a", None, None, no_prune=True)
        self.push(NOW + timedelta(minutes=1))
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
        self.assertIn(emergency.job_id(STORE, "a/b"), self.fake.jobs["prune"])  # the child is its own
        open_ns = {r["original"]["ns"] for r in self.db.list_takeover(HOST, STORE)}
        self.assertEqual(open_ns, {"", "a/b"})

    def test_a_mixed_retention_gets_no_job_and_loses_its_job(self) -> None:
        self._mixed({"keep-monthly": 5}, {"keep-weekly": 1})

    def test_a_retention_lost_only_after_the_unpruned_gap_gets_no_job_either(self) -> None:
        self._mixed({"keep-monthly": 8}, {"keep-daily": 1, "keep-weekly": 2})  # rev2 gap7one

    def test_a_guest_with_the_namespaces_own_retention_keeps_the_job(self) -> None:
        self._mixed({"keep-daily": 30, "keep-monthly": 6}, {"keep-daily": 30, "keep-monthly": 6}, expect_job=True)

    def _mixed(self, row: dict, guest: dict, expect_job: bool = False) -> None:
        self.push()
        self.assertIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
        with self.db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 101, 'vm101',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        self.db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "a"}],
        )
        self.db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        self.db.set_conductor_namespace(HOST, STORE, "a", row, None)
        self.db.upsert_guest_conductor(vm_id, c_retention=guest)
        self.push(NOW + timedelta(minutes=1))
        self.assertIn(emergency.job_id(STORE, ""), self.fake.jobs["prune"])
        if expect_job:
            self.assertIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
            self.assertNotIn(("a", "mixed_retention"), emergency.uncovered(HOST, STORE))
            return
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])  # removed by the normal path
        self.assertIn(("a", "mixed_retention"), emergency.uncovered(HOST, STORE))

    def test_a_namespace_without_any_retention_row_gets_a_job_with_the_default(self) -> None:
        self.groups({"new": ["vm/103"]})  # created after the takeover: no row of its own
        self.push()
        self.assertIn(emergency.job_id(STORE, "new"), self.fake.jobs["prune"])
        self.assertEqual(int(self.job("new")["keep-daily"]), 30)
        self.assertEqual(emergency.uncovered(HOST, STORE), [])

    def test_stop_skips_the_push_and_pause_and_maintenance_do_not(self) -> None:
        self.db.set_switch("global", "", "stop", None, "alice@example.com")
        self.push()
        self.assertEqual(self.fake.jobs["prune"], {})
        self.db.clear_switch("global", "")
        self.db.set_switch("global", "", "pause", NOW + timedelta(hours=1), "alice@example.com")
        self.db.set_switch("pbs", HOST, "maintenance", NOW + timedelta(hours=1), "alice@example.com")
        self.push()
        self.assertEqual(len(self.fake.jobs["prune"]), 3)

    def test_nothing_happens_for_a_datastore_that_is_not_active(self) -> None:
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        self.push()
        self.assertEqual(self.fake.calls, [])

    def test_a_job_whose_mark_was_removed_is_left_alone(self) -> None:
        self.push()
        self.job("a")["comment"] = "the operator took this one"
        self.sync_configs()
        emergency.reset()
        self.fake.calls.clear()
        self.push(NOW + timedelta(days=1))
        self.assertEqual(self.job("a")["schedule"], "2026-12-07 03:00")
        self.assertNotIn(f"/config/prune/{emergency.job_id(STORE, 'a')}", {p for _m, p, _d in self.writes()})

    # --- takeover and hand-back ---

    def test_ensure_creates_the_jobs_before_the_switch(self) -> None:
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        emergency.ensure(HOST, STORE, NOW)
        self.assertEqual(len(self.fake.jobs["prune"]), 3)

    def test_ensure_never_raises(self) -> None:
        with mock.patch.object(emergency, "_datastore", side_effect=RuntimeError("boom")):
            self.assertFalse(emergency.ensure(HOST, STORE, NOW))

    def test_hand_back_removes_only_marked_jobs(self) -> None:
        self.push()
        self.fake.add_job("prune", "s-12345678-0001", store=STORE, schedule="daily", comment="the operator's job",
                          **{"keep-last": 3})  # fmt: skip
        unmarked = emergency.job_id(STORE, "zz")
        self.fake.add_job("prune", unmarked, store=STORE, schedule="daily", comment="looks like ours, is not")
        self.job("a/b")["comment"] = "edited by a human"
        emergency.remove(HOST, STORE)
        self.assertEqual(set(self.fake.jobs["prune"]), {"s-12345678-0001", unmarked, emergency.job_id(STORE, "a/b")})
        self.assertEqual(self.db.list_takeover(HOST, STORE), [])  # all closed
        self.assertFalse(any(p.endswith(("s-12345678-0001", unmarked)) for m, p, _d in self.writes() if m == "DELETE"))

    def test_a_job_that_cannot_be_deleted_stays_remembered(self) -> None:
        self.push()
        self.fake.deny("/config/prune/", method="DELETE")
        emergency.remove(HOST, STORE)
        self.assertEqual(len(self.db.list_takeover(HOST, STORE)), 3)
        self.fake._denied.clear()
        emergency.remove(HOST, STORE)
        self.assertEqual(self.fake.jobs["prune"], {})
        self.assertEqual(self.db.list_takeover(HOST, STORE), [])

    # --- return from an emergency ---

    def emergency_run(self, started: datetime) -> None:
        self.db.upsert_pbs_tasks(
            self.pid,
            [{"upid": f"UPID:pbs-frankfurt:00000001:00000002:00000003:{int(started.timestamp()):08X}:prunejob:"
                      f"nas\\x2da:root@pam:", "kind": "prune", "store": STORE, "ns": "", "group": "",
              "started": started, "ended": started + timedelta(minutes=3), "ok": True}],
        )  # fmt: skip

    def test_an_emergency_run_is_notified_once(self) -> None:
        from app.services import notifications

        self.push()
        self.sync_configs()
        self.emergency_run(NOW + timedelta(hours=1))
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            self.push(NOW + timedelta(hours=2))
            self.push(NOW + timedelta(hours=3))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["notification_type"], "conductor_emergency_ran")
        self.assertIn(f"{HOST}/{STORE}", sent[0]["title"])
        self.assertIn("2026-11-29 13:00", sent[0]["message"])

    def test_the_push_reads_only_finished_prune_job_runs_from_the_task_history(self) -> None:
        self.push()
        self.sync_configs()
        self.emergency_run(NOW + timedelta(hours=1))
        self.db.upsert_pbs_tasks(
            self.pid,
            [{"upid": "UPID:pbs-frankfurt:00000009:0000000A:0000000B:00000000:backup:nas\\x2da\\x3avm-100:root@pam:",
              "kind": "backup", "store": STORE, "ns": "", "group": "vm/100", "started": NOW + timedelta(hours=1),
              "ended": NOW + timedelta(hours=1, minutes=5), "ok": True}],
        )  # fmt: skip
        rows = self.db.list_prune_job_runs([self.pid], NOW)
        self.assertEqual([(r["kind"], r["group"]) for r in rows], [("prune", "")])
        with mock.patch.object(self.db, "list_pbs_tasks", side_effect=AssertionError("28 days of everything")):
            self.push(NOW + timedelta(hours=2))  # notify_runs reads through the narrow query only

    def test_a_prune_job_run_with_a_foreign_job_enabled_or_before_the_takeover_is_no_emergency(self) -> None:
        from app.services import notifications

        self.push()
        self.emergency_run(NOW - timedelta(days=2))  # before active_since
        self.fake.add_job("prune", "s-12345678-0001", store=STORE, schedule="daily", comment="the operator's job",
                          **{"keep-last": 3})  # fmt: skip
        self.sync_configs()
        self.emergency_run(NOW + timedelta(hours=1))
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            self.push(NOW + timedelta(hours=2))
        self.assertEqual(sent, [])

    # --- fix round 1 -------------------------------------------------------------------------------------

    def guest(self, cid: int, vmid: int, ns: str, **policy) -> int:
        with self.db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', %s, %s,"
                " 'daily') RETURNING id",
                (cid, vmid, f"vm{vmid}"),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        self.db.replace_pve_pbs_targets(
            cid, [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": ns}]
        )
        self.db.set_conductor_cluster(cid, default_storage="pbs-a")
        if policy:
            self.db.upsert_guest_conductor(vm_id, **policy)
        return vm_id

    def test_a_guest_set_to_no_backup_after_the_job_exists_loses_the_job(self) -> None:
        vm_id = self.guest(self.cid, 101, "a")
        self.push()
        self.assertIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
        self.db.upsert_guest_conductor(vm_id, c_backup="none")  # Backup Sentinel never prunes its old group again
        self.push(NOW + timedelta(minutes=1))
        self.assertNotIn(emergency.job_id(STORE, "a"), self.fake.jobs["prune"])
        self.assertIn(emergency.job_id(STORE, ""), self.fake.jobs["prune"])
        self.assertNotIn("a", {r["original"]["ns"] for r in self.db.list_takeover(HOST, STORE)})
        self.assertIn(("a", "unplaced"), emergency.uncovered(HOST, STORE))

    def test_a_vmid_collision_is_pruned_by_the_stricter_rule(self) -> None:
        self.db.create_cluster("pve-hamburg", "pve-hamburg", "https://pve-hamburg.example.de:8006", "secret")
        other = self.db.get_cluster_by_slug("pve-hamburg")["id"]
        self.db.upsert_pbs_connection(
            other,
            {
                "name": "pbs-frankfurt",
                "api_url": f"https://{HOST}:8007",
                "api_token_id": AUTHID,
                "api_token_secret": "s",
            },
        )
        self.guest(self.cid, 101, "a", c_retention={"keep-last": 5})
        self.guest(other, 101, "a", c_retention={"keep-last": 9})  # the same group vm/101: two claims
        self.push()
        # the group is pruned (by the stricter of the two rules: keep-last 5), so the namespace has its job
        self.assertEqual(int(self.job("a")["keep-last"]), 5)
        self.assertNotIn("a", {ns for ns, _reason in emergency.uncovered(HOST, STORE)})

    def test_a_passing_db_error_keeps_the_job_pushes_the_schedule_and_leaves_the_keep(self) -> None:
        self.push()
        self.db.set_conductor_namespace(HOST, STORE, "a", {"keep-last": 1}, None)
        self.fake.calls.clear()
        with mock.patch.object(self.db, "list_conductor_namespaces", side_effect=RuntimeError("db gone")):
            self.push(NOW + timedelta(days=1))
            self.assertIn(("a", "unreadable"), emergency.uncovered(HOST, STORE))
        self.assertEqual(self.job("a")["schedule"], "2026-12-08 03:00")
        self.assertEqual(int(self.job("a")["keep-daily"]), 30)
        self.assertNotIn("keep-last", self.job("a"))
        self.assertTrue(all(set(d) == {"schedule"} for _m, _p, d in self.writes()), self.writes())

    def test_a_do_not_prune_namespace_is_listed_as_uncovered(self) -> None:
        self.groups({"new": ["vm/103"]})
        self.db.set_conductor_namespace(HOST, STORE, "new", None, None, no_prune=True)
        self.push()
        self.assertEqual(emergency.uncovered(HOST, STORE), [("new", "no_prune")])

    def test_a_partial_hand_back_keeps_the_job_pushed(self) -> None:
        self.push()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")  # handed back, but not everything:
        self.db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {"schedule": "0:30"}, NOW)  # still open
        self.groups({"later": ["vm/104"]})
        self.db.set_conductor_namespace(HOST, STORE, "later", {"keep-last": 2}, None)
        self.db.set_conductor_namespace(HOST, STORE, "a", {"keep-daily": 40}, None)
        self.push(NOW + timedelta(days=1))
        self.assertEqual({j["schedule"] for j in self.fake.jobs["prune"].values()}, {"2026-12-08 03:00"})
        self.assertEqual(int(self.job("a")["keep-daily"]), 40)  # keep follows the same rules
        self.assertNotIn(emergency.job_id(STORE, "later"), self.fake.jobs["prune"])  # nothing new is created
        emergency.remove(HOST, STORE)  # the hand-back completes
        self.fake.calls.clear()
        self.push(NOW + timedelta(days=2))
        self.assertEqual(self.fake.calls, [])

    def test_an_emergency_run_on_a_partly_handed_back_datastore_is_notified(self) -> None:
        from app.services import notifications

        self.push()
        self.sync_configs()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        self.emergency_run(NOW + timedelta(hours=1))
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            self.push(NOW + timedelta(hours=2))
        self.assertEqual([m["notification_type"] for m in sent], ["conductor_emergency_ran"])
        self.assertNotIn("7", sent[0]["message"].split("\n")[0])  # M5: no claim that Backup Sentinel was away

    def test_the_pbs_timezone_is_used_and_the_app_zone_without_it(self) -> None:
        late = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)  # Berlin 00:30 on the 30th, Tokyo 08:30
        self.fake.timezone = "Asia/Tokyo"
        self.push(late)
        self.assertEqual(self.job("a")["schedule"], "2026-12-08 03:00")
        emergency.reset()
        self.fake.jobs["prune"].clear()
        with self.db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_takeover")
            conn.commit()
        self.fake.deny("/nodes/localhost/time")
        self.push(late)
        self.assertEqual(self.job("a")["schedule"], "2026-12-07 03:00")  # Europe/Berlin, the app's zone

    def test_a_stale_job_is_flagged_and_notified_once_per_job(self) -> None:
        from app.services import notifications
        from app.services.conductor import readiness

        self.push()
        self.fake.deny("/config/prune/", method="PUT")
        later = NOW + timedelta(days=3)  # the jobs fire on 7 Dec 03:00: within 5 days
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            self.push(later)
            self.push(later + timedelta(minutes=20))
        stale = [m for m in sent if m["notification_type"] == "conductor_emergency_stale"]
        self.assertEqual(len(stale), 3)
        self.assertEqual(sorted(ns for ns, _s in emergency.stale(HOST, STORE, later)), ["", "a", "a/b"])
        self.assertEqual(emergency.stale(HOST, STORE, NOW + timedelta(hours=1)), [])
        ctx = readiness.Context(
            cluster={"id": self.cid}, mode="dry_run", nodes=(), pbs=(), pbs_storages=(), fleecing=(), routes=(),
            ds_modes={(HOST, STORE): "active"}, guests=0, problems=(), vmids=frozenset(), jobs=(),
            not_ready=frozenset(),
        )  # fmt: skip
        with mock.patch.object(emergency, "_now", return_value=later):
            rows = readiness._CHECKS["emergency"](ctx, None)
        self.assertEqual(sum(1 for r in rows if r.ok is False and not r.info), 3, rows)

    def test_the_readiness_row_names_uncovered_namespaces_as_info(self) -> None:
        from app.services.conductor import readiness

        self.groups({"new": ["vm/103"]})
        self.db.set_conductor_namespace(HOST, STORE, "new", None, None, no_prune=True)
        self.push()
        ctx = readiness.Context(
            cluster={"id": self.cid}, mode="dry_run", nodes=(), pbs=(), pbs_storages=(), fleecing=(), routes=(),
            ds_modes={(HOST, STORE): "active"}, guests=0, problems=(), vmids=frozenset(), jobs=(),
            not_ready=frozenset(),
        )  # fmt: skip
        with mock.patch.object(emergency, "_now", return_value=NOW):
            rows = readiness._CHECKS["emergency"](ctx, None)
        (row,) = [r for r in rows if r.info]
        self.assertIn("new", row.title)
        self.assertFalse(any(r.ok is False and not r.info for r in rows))

    def test_the_readiness_box_reads_the_retention_inputs_once(self) -> None:
        from app.services.conductor import readiness

        self.groups({"new": ["vm/103"]})
        self.db.set_conductor_namespace(HOST, STORE, "new", None, None, no_prune=True)
        self.push()
        ctx = readiness.Context(
            cluster={"id": self.cid}, mode="dry_run", nodes=(), pbs=(), pbs_storages=(), fleecing=(), routes=(),
            ds_modes={(HOST, STORE): "active"}, guests=0, problems=(), vmids=frozenset(), jobs=(),
            not_ready=frozenset(),
        )  # fmt: skip
        with mock.patch.object(emergency, "_now", return_value=NOW), \
                mock.patch.object(emergency, "_inputs", wraps=emergency._inputs) as read:  # fmt: skip
            rows = readiness._CHECKS["emergency"](ctx, None)
        self.assertEqual(read.call_count, 1)
        self.assertTrue(any("new" in r.title for r in rows if r.info))

    def test_a_job_moved_to_another_namespace_is_foreign_and_replaced(self) -> None:
        self.push()
        old = emergency.job_id(STORE, "a")
        self.fake.jobs["prune"][old]["ns"] = "a/b"  # edited by hand: it now prunes another namespace
        self.sync_configs()
        emergency.reset()
        self.push(NOW + timedelta(days=1))
        self.assertEqual(self.fake.jobs["prune"][old]["schedule"], "2026-12-07 03:00")  # not written
        new = self.fake.jobs["prune"][emergency.job_id(STORE, "a", 1)]
        self.assertEqual((new["ns"], new["max-depth"], new["schedule"]), ("a", 0, "2026-12-08 03:00"))
        emergency.remove(HOST, STORE)
        self.assertIn(old, self.fake.jobs["prune"])  # foreign: never deleted
        self.assertNotIn(emergency.job_id(STORE, "a", 1), self.fake.jobs["prune"])

    def test_remove_and_ensure_wait_for_the_tick_lock_and_report_a_timeout(self) -> None:
        from app.services.conductor import engine

        self.push()
        with mock.patch.object(emergency, "LOCK_WAIT", 0.3), self.db.advisory_lock(engine.CONDUCTOR_LOCK_ID) as held:
            self.assertTrue(held.acquired)
            self.assertFalse(emergency.remove(HOST, STORE))
            self.assertEqual(len(self.fake.jobs["prune"]), 3)
            self.assertFalse(emergency.ensure(HOST, STORE, NOW))
        self.assertTrue(emergency.remove(HOST, STORE))
        self.assertEqual(self.fake.jobs["prune"], {})

    def test_enabled_prune_jobs_without_a_stored_configuration_are_not_attributable(self) -> None:
        self.db.replace_scheduled_jobs(
            ("pbs", self.pid),
            [{"kind": "prune", "job_id": "p1", "store": STORE, "ns": "", "schedule": "daily", "raw": {}}],
            kinds={"prune"},
        )
        self.assertEqual(observer.enabled_prune_jobs({self.pid: HOST}), {(HOST, STORE): [None]})

    # --- fix round 2 ---------------------------------------------------------------------------------------

    def test_a_failed_removal_at_hand_back_is_retried_by_the_push(self) -> None:
        self.push()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")  # handed back, nothing else open
        self.fake.deny("/config/prune/", method="DELETE")
        self.assertFalse(emergency.remove(HOST, STORE))
        self.assertEqual(len(self.db.list_takeover(HOST, STORE)), 3)
        with self.assertLogs("app.services.conductor.emergency", level=logging.WARNING) as logs:
            self.push(NOW + timedelta(minutes=1))  # tries again, fails: held
            self.push(NOW + timedelta(minutes=2))  # held: not asked
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(len(self.fake.jobs["prune"]), 3)
        self.fake._denied.clear()
        self.push(NOW + timedelta(minutes=20))
        self.assertEqual(self.fake.jobs["prune"], {})
        self.assertEqual(self.db.list_takeover(HOST, STORE), [])
        self.fake.calls.clear()
        self.push(NOW + timedelta(minutes=21))
        self.assertEqual(self.fake.calls, [])  # nothing left: nothing is pushed or asked

    def test_a_job_deleted_by_hand_closes_its_row_and_is_not_asked_for_again(self) -> None:
        self.push()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        self.db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {"schedule": "0:30"}, NOW)  # still open
        self.fake.jobs["prune"].clear()  # deleted on the PBS by hand
        self.push(NOW + timedelta(days=1))
        self.assertEqual([r["kind"] for r in self.db.list_takeover(HOST, STORE)], ["prune_job"])
        self.assertEqual(self.fake.jobs["prune"], {})  # nothing is created on a datastore being handed back
        self.fake.calls.clear()
        self.push(NOW + timedelta(days=2))
        self.assertEqual(self.fake.calls, [])

    def test_ensure_waits_at_most_the_bound_when_a_push_holds_the_lock(self) -> None:
        import time as _t

        with mock.patch.object(emergency, "LOCK_WAIT", 0.3):
            emergency._lock.acquire()
            try:
                started = _t.monotonic()
                self.assertFalse(emergency.ensure(HOST, STORE, NOW))
                self.assertFalse(emergency.remove(HOST, STORE))
                self.assertLess(_t.monotonic() - started, 3)
            finally:
                emergency._lock.release()
        self.assertEqual(self.fake.jobs["prune"], {})

    def ctx(self, mode: str = "active"):
        from app.services.conductor import readiness

        return readiness.Context(
            cluster={"id": self.cid}, mode="dry_run", nodes=(), pbs=(), pbs_storages=(), fleecing=(), routes=(),
            ds_modes={(HOST, STORE): mode}, guests=0, problems=(), vmids=frozenset(), jobs=(),
            not_ready=frozenset(),
        )  # fmt: skip

    def test_under_a_global_stop_the_stale_row_is_an_info_row(self) -> None:
        from app.services.conductor import readiness

        self.push()
        self.db.set_switch("global", "", "stop", None, "alice@example.com")
        with mock.patch.object(emergency, "_now", return_value=NOW + timedelta(days=3)):
            rows = readiness._CHECKS["emergency"](self.ctx(), None)
        self.assertFalse(any(r.ok is False and not r.info for r in rows), rows)
        self.assertTrue(any(r.info and "stop" in (r.title + r.detail).lower() for r in rows), rows)

    def test_stale_checks_cover_a_datastore_still_being_handed_back(self) -> None:
        from app.services.conductor import readiness

        self.push()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        self.db.remember_takeover(HOST, STORE, "prune_job", "daily-prune", {"schedule": "0:30"}, NOW)
        with mock.patch.object(emergency, "_now", return_value=NOW + timedelta(days=3)):
            rows = readiness._CHECKS["emergency"](self.ctx("dry_run"), None)
        self.assertEqual(sum(1 for r in rows if r.ok is False and not r.info), 3, rows)

    # --- pre-final wave ------------------------------------------------------------------------------------

    def test_under_a_global_stop_the_removal_retry_still_runs_and_nothing_is_pushed(self) -> None:
        self.push()
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")  # handed back, nothing else open
        self.fake.deny("/config/prune/", method="DELETE")
        self.assertFalse(emergency.remove(HOST, STORE))
        self.fake._denied.clear()
        self.db.set_switch("global", "", "stop", None, "alice@example.com")
        self.push(NOW + timedelta(days=1))  # the removal is retried under the stop
        self.assertEqual(self.fake.jobs["prune"], {})
        self.assertEqual(self.db.list_takeover(HOST, STORE), [])

    def test_under_a_global_stop_an_active_datastore_is_still_not_pushed(self) -> None:
        self.push()
        self.db.set_switch("global", "", "stop", None, "alice@example.com")
        self.fake.calls.clear()
        self.push(NOW + timedelta(days=1))
        self.assertEqual(self.writes(), [])
        self.assertEqual({j["schedule"] for j in self.fake.jobs["prune"].values()}, {"2026-12-07 03:00"})

    def test_ensure_returns_false_when_a_wanted_job_could_not_be_created(self) -> None:
        self.db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        self.fake.deny("/config/prune", method="POST")
        self.assertFalse(emergency.ensure(HOST, STORE, NOW))
        self.assertEqual(self.fake.jobs["prune"], {})
        self.fake._denied.clear()
        emergency.reset()
        self.assertTrue(emergency.ensure(HOST, STORE, NOW))
        self.assertEqual(len(self.fake.jobs["prune"]), 3)
        self.assertTrue(emergency.ensure(HOST, STORE, NOW))  # nothing to do: done

    def test_ensure_returns_false_when_the_prune_jobs_cannot_be_read(self) -> None:
        self.fake.deny("/config/prune")
        self.assertFalse(emergency.ensure(HOST, STORE, NOW))

    def test_a_wanted_job_absent_on_the_pbs_is_a_missing_row_distinct_from_no_emergency_prune(self) -> None:
        from app.services.conductor import readiness

        self.groups({"": ["vm/100"], "a": ["vm/101"], "a/b": ["vm/102"], "new": ["vm/103"]})
        self.db.set_conductor_namespace(HOST, STORE, "new", None, None, no_prune=True)
        self.push()
        self.sync_configs()
        del self.fake.jobs["prune"][emergency.job_id(STORE, "a")]  # deleted on the PBS by hand
        self.sync_configs()
        emergency.reset()  # a restart: only the stored job configurations are known
        self.fake.deny("/config/prune")  # the push cannot recreate it
        self.push(NOW + timedelta(minutes=1))
        self.assertEqual(emergency.missing(HOST, STORE), ["a"])
        with mock.patch.object(emergency, "_now", return_value=NOW + timedelta(minutes=1)):
            rows = readiness._CHECKS["emergency"](self.ctx(), None)
        (miss,) = [r for r in rows if r.ok is False and not r.info]
        self.assertIn("a", miss.title)
        self.assertTrue(miss.title.startswith(("Notfall-Job fehlt", "Emergency job missing")), miss.title)
        (info,) = [r for r in rows if r.info]
        self.assertIn("new", info.title)  # not wanted: the info row, not a ✗

    def test_after_no_return_only_a_missing_job_of_the_clusters_own_namespaces_counts(self) -> None:
        from app.services.conductor import readiness

        self.groups({"": ["vm/100"], "a": ["vm/101"], "a/b": ["vm/102"], "new": ["vm/103"]})
        self.db.set_conductor_namespace(HOST, STORE, "new", None, None, no_prune=True)  # a note, never counted
        self.push()
        self.sync_configs()
        del self.fake.jobs["prune"][emergency.job_id(STORE, "a")]
        self.sync_configs()
        emergency.reset()
        self.fake.deny("/config/prune")
        self.push(NOW + timedelta(minutes=1))
        with mock.patch.object(emergency, "_now", return_value=NOW + timedelta(minutes=1)), \
                mock.patch.object(readiness, "_load", return_value=self.ctx()):  # fmt: skip
            (row,) = readiness.emergency_open(self.cid)
            self.assertTrue(row.key.endswith("/a:missing"), row.key)
            self.assertEqual(readiness.emergency_open(self.cid, {(HOST, STORE, "a")}), [row])
            self.assertEqual(readiness.emergency_open(self.cid, {(HOST, STORE, "a/b")}), [])  # another's namespace
            self.assertEqual(readiness.emergency_open(self.cid, {(HOST, "elsewhere", "")}), [row])  # none here

    def test_a_job_just_created_counts_as_present_before_the_hourly_sync(self) -> None:
        self.push()  # created; scheduled_jobs not synced yet
        self.assertEqual(emergency.missing(HOST, STORE), [])
