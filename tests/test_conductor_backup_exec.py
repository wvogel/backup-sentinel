"""backup_exec: Backup Sentinel starts, settles and aborts the backups of a cluster in `active` (stage 3). Against the
fake PVE and the database (gated: TRUNCATEs tables); the PBS's running tasks are a list of the test's."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock
from urllib import parse

import pytest

from app.services.conductor import job_options
from app.services.conductor.job_options import VzdumpOptions

ALL = {100, 101, 102, 103}
# Layout (a) seen live: two "all + exclude" jobs to two storages; 101 is excluded from the first only.
JOB_A = {"id": "backup-5083a7d3-2c16", "storage": "pbs-a", "schedule": "19:15", "all": 1, "exclude": "101",
         "mode": "snapshot", "notes-template": "{{guestname}}", "fleecing": {"enabled": 1, "storage": "local-lvm"},
         "performance": {"max-workers": "4"}, "bwlimit": 0, "enabled": 1}  # fmt: skip
JOB_B = {"id": "854d0e5e-dacb-44d8-80b2-5a74612c9bcd", "storage": "pbs-b", "schedule": "3:00", "all": 1,
         "exclude": "100", "mode": "stop", "notes-template": "{{vmid}}", "fleecing": {"enabled": 0}, "bwlimit": 5000,
         "enabled": 1}  # fmt: skip
WEEKLY_A = {"id": "backup-weekly", "storage": "pbs-a", "schedule": "fri 18:00", "vmid": "103", "mode": "suspend"}


def test_options_come_from_the_job_that_covers_the_guest_on_its_target() -> None:
    on_a = job_options.for_guest(102, "pbs-a", "daily", [JOB_A, JOB_B], ALL, None, "")
    on_b = job_options.for_guest(102, "pbs-b", "daily", [JOB_A, JOB_B], ALL, None, "")
    assert on_a == VzdumpOptions("snapshot", "{{guestname}}", "max-workers=4", None, "1,storage=local-lvm")
    assert on_b == VzdumpOptions("stop", "{{vmid}}", None, 5000, "0")
    # a weekly guest: the weekly job of its storage before the daily one; a daily guest the other way round
    assert job_options.for_guest(103, "pbs-a", "weekly", [JOB_A, WEEKLY_A], ALL, None, "").mode == "suspend"
    assert job_options.for_guest(103, "pbs-a", "daily", [JOB_A, WEEKLY_A], ALL, None, "").mode == "snapshot"
    assert job_options.for_guest(103, "pbs-a", "hourly", [JOB_A, WEEKLY_A], ALL, None, "").mode == "snapshot"


def test_an_excluded_guest_is_not_covered_by_the_all_job() -> None:
    assert job_options.job_for(101, "pbs-a", "daily", [JOB_A, JOB_B], ALL) is None
    assert job_options.for_guest(101, "pbs-a", "daily", [JOB_A], ALL, None, "") == VzdumpOptions(fleecing="0")


def test_a_new_guest_takes_the_all_job_of_its_storage() -> None:
    vmid_job = {"id": "only-100", "storage": "pbs-a", "schedule": "21:00", "vmid": "100", "mode": "stop"}
    assert job_options.job_for(555, "pbs-a", "daily", [vmid_job, JOB_A], ALL) == JOB_A
    assert job_options.job_for(555, "pbs-c", "daily", [vmid_job, JOB_A], ALL) is None
    assert job_options.for_guest(555, "pbs-c", "daily", [], ALL, None, "local-lvm") == VzdumpOptions(
        fleecing="1,storage=local-lvm"
    )  # before a takeover: nothing carried, the fleecing chain only


def test_job_fleecing_and_performance_objects_become_parameters() -> None:
    assert job_options.performance_text({"max-workers": "4"}) == "max-workers=4"
    assert job_options.performance_text({"max-workers": 16, "pbs-entries-max": 1048576}) == (
        "max-workers=16,pbs-entries-max=1048576"
    )
    assert job_options.performance_text({"pbs-entries-max": 5}) is None
    assert job_options.fleecing_text({"enabled": 1, "storage": "local-lvm"}) == "1,storage=local-lvm"
    assert job_options.fleecing_text({"enabled": 0}) == "0"
    assert job_options.fleecing_text("1,storage=ceph") == "1,storage=ceph"
    assert job_options.fleecing_text(None) is None


def test_a_guest_fleecing_override_wins_over_the_job() -> None:
    assert job_options.for_guest(102, "pbs-a", "daily", [JOB_A], ALL, "", "").fleecing == "0"
    assert job_options.for_guest(102, "pbs-a", "daily", [JOB_A], ALL, "ceph", "").fleecing == "1,storage=ceph"
    no_fleecing = {k: v for k, v in JOB_A.items() if k != "fleecing"}
    assert job_options.for_guest(102, "pbs-a", "daily", [no_fleecing], ALL, None, "nvme").fleecing == "1,storage=nvme"


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fake_pve import FakePve

from app import db
from app.services.conductor import backup_exec, engine, executor, observer
from app.services.conductor.model import Action, Cluster, Datastore, Guest, Node, State
from app.services.conductor.observer import Observation
from app.services.conductor.settings import GuestPlan
from app.services.proxmox import PowerTasks

HOST = "pve-berlin.example.com"
PBS = "pbs-frankfurt.example.com"
STORE = "nas-x1-volume1"
NOW = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
DAY_START = datetime(2026, 11, 29, 17, 30, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


class ExecCase(unittest.TestCase):
    def setUp(self) -> None:
        backup_exec.reset()
        executor.reset()
        observer.reset()
        engine.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_tasks, conductor_switches, conductor_takeover, conductor_cluster,"
                " conductor_decisions, conductor_datastore, pbs_connections RESTART IDENTITY CASCADE"
            )
            conn.commit()
        self.cid = self.add_cluster("pve-berlin", HOST)
        db.delete_settings([k for k in db.get_settings_dict("conductor_backup.") if k.startswith("conductor_backup.")])
        db.upsert_pbs_connection(self.cid, {"name": "pbs-frankfurt", "api_url": f"https://{PBS}:8007",
                                            "api_token_id": "sentinel@pbs!conductor", "api_token_secret": "s"})  # fmt: skip
        self.mp = pytest.MonkeyPatch()
        self.addCleanup(self.mp.undo)
        self.fake = self.new_fake(HOST)
        self.fake.patch(self.mp)
        self.pbs_tasks: list[dict] = []
        self.mp.setattr(backup_exec, "may_list_all_tasks", lambda conn, **kw: True)
        self.mp.setattr(backup_exec, "fetch_running_tasks", lambda conn, **kw: [dict(t) for t in self.pbs_tasks])

    def add_cluster(self, name: str, host: str, mode: str = "active") -> int:
        db.create_cluster(name, name, f"https://{host}:8006", "secret")
        db.finalize_cluster_registration({"cluster_slug": name, "api_user": "backup-sentinel@pve", "token_id": "sentinel",
                                          "token_secret": "s", "fingerprint": ""})  # fmt: skip
        cid = db.get_cluster_by_slug(name)["id"]
        db.set_conductor_cluster(cid, mode=mode)
        return cid

    @staticmethod
    def new_fake(host: str) -> FakePve:
        fake = FakePve(host)
        fake.add_node("pve-node-1", version="9.2.18")
        fake.add_node("pve-node-2", version="9.2.18")
        for vmid, node in ((100, "pve-node-1"), (101, "pve-node-2"), (102, "pve-node-1")):
            fake.add_guest(vmid, node)
        fake.add_storage("pbs-a", "pbs", datastore=STORE, **{"prune-backups": "keep-daily=7"})
        return fake

    def guest(self, vmid: int, node: str = "pve-node-1", cid: int | None = None) -> Guest:
        cid = self.cid if cid is None else cid
        plan = GuestPlan(True, "pbs-a", "daily", None, "", None, None)
        return Guest(cid, vmid, f"vm/{vmid}", node, plan, (PBS, STORE, "", f"vm/{vmid}"), None, None, 600, 3600,
                     True, 0, False)  # fmt: skip

    def obs(self, guests=None, slow=False, mode="active") -> Observation:
        guests = guests or [self.guest(100), self.guest(101, "pve-node-2"), self.guest(102)]
        clusters = tuple({g.cluster_id for g in guests})
        state = State(
            now=NOW,
            clusters=tuple(Cluster(c, mode, DAY_START, DAY_START, None, False) for c in clusters),
            nodes=tuple(Node(c, n, True, None) for c in clusters for n in ("pve-node-1", "pve-node-2")),
            guests=tuple(guests),
            datastores=(Datastore((PBS, STORE), "off", slow, 7, 30, None, True),),
        )
        return Observation(state)

    def action(self, vmid: int, node: str = "pve-node-1", cid: int | None = None) -> Action:
        return Action(kind="start_backup", ds=(PBS, STORE), ns="", group=f"vm/{vmid}", node=node,
                      cluster_id=self.cid if cid is None else cid, reason="due_daily")  # fmt: skip

    def act(self, *actions: Action, obs: Observation | None = None, now: datetime = NOW) -> None:
        backup_exec.act(list(actions), obs or self.obs(), now)

    def posts(self, fake: FakePve | None = None) -> list[tuple]:
        return [c for c in (fake or self.fake).writes() if c[0] == "POST"]

    def decisions(self) -> list[tuple[str, str, str]]:
        return [
            (r["grp"], r["reason"], r["upid"][:5])
            for r in db.list_conductor_decisions(NOW - timedelta(days=1), "active")
        ]

    def own(self, vmid: int = 100) -> dict:
        """The guest's latest own backup."""
        return [r for r in db.list_own_backups(NOW - timedelta(days=1), self.cid) if r["vmid"] == vmid][-1]


class StartAndSettle(ExecCase):
    def test_a_planned_backup_is_started_recorded_and_settled(self) -> None:
        self.act(self.action(100))
        ((_m, path, params),) = self.posts()
        assert path == "/nodes/pve-node-1/vzdump"
        assert (params["vmid"], params["storage"], params["remove"]) == ("100", "pbs-a", "0")
        assert "notification-mode" not in params  # PVE 9.2 refuses `none` for vzdump (seen live)
        row = self.own()
        assert row["upid"].startswith("UPID:pve-node-1:") and row["ended_at"] is None and row["detail"] == ""
        assert self.decisions() == [("vm/100", "due_daily", "UPID:")]
        self.act(now=NOW + timedelta(minutes=1))  # still running: nothing changes
        assert self.own()["ended_at"] is None
        self.fake.finish(row["upid"])
        self.act(now=NOW + timedelta(minutes=2))
        row = self.own()
        assert (row["ok"], row["detail"]) == (True, "") and row["ended_at"] is not None

    def test_an_ended_backup_keeps_what_its_log_says_it_transferred(self) -> None:
        # lines as the task log API gives them; the amount stands just before the end of a long log
        log = [f"INFO: {i}% (1.0 GiB of 100.0 GiB) in 1m" for i in range(200)] + [
            "INFO: backup was done incrementally, reused 108.25 GiB (90%)",
            "INFO: transferred 12.5 GiB in 300 seconds (42.7 MiB/s)",
            "INFO: Finished Backup of VM 100 (00:05:05)",
            "INFO: Backup job finished successfully",
            "TASK OK",
        ]
        self.act(self.action(100))
        assert self.own()["backup_bytes"] is None  # while it runs
        self.fake.finish(self.own()["upid"], log=log)
        self.act(now=NOW + timedelta(minutes=1))
        assert (self.own()["ok"], self.own()["backup_bytes"]) == (True, int(12.5 * 1024**3))
        shown = db.list_own_tasks_for_stores([(PBS, STORE)], NOW - timedelta(days=1))[-1]  # as the timeline reads it
        assert shown["backup_bytes"] == int(12.5 * 1024**3)

    def test_a_log_without_an_amount_or_a_failed_backup_keeps_none(self) -> None:
        self.act(self.action(100), self.action(101, "pve-node-2"))
        self.fake.finish(self.own(100)["upid"], log=["INFO: Finished Backup of VM 100 (00:00:05)", "TASK OK"])
        self.fake.finish(
            self.own(101)["upid"], "job errors", log=["INFO: transferred 1.0 GiB in 3 seconds (341.3 MiB/s)"]
        )
        self.act(now=NOW + timedelta(minutes=1))
        assert (self.own(100)["ok"], self.own(100)["backup_bytes"]) == (True, None)
        assert (self.own(101)["ok"], self.own(101)["backup_bytes"]) == (False, None)

    def test_an_unreadable_log_still_settles_the_backup(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"])
        with mock.patch.object(backup_exec.pve_tasks, "task_log_tail", side_effect=RuntimeError("gone")):
            self.act(now=NOW + timedelta(minutes=1))
        assert (self.own()["ok"], self.own()["backup_bytes"]) == (True, None)

    def test_warnings_is_a_success_with_a_note(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"], "WARNINGS: 2")
        self.act(now=NOW + timedelta(minutes=1))
        assert (self.own()["ok"], self.own()["detail"]) == (True, "warnings: 2")

    def test_job_errors_is_a_failed_attempt(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"], "job errors")
        self.act(now=NOW + timedelta(minutes=1))
        assert (self.own()["ok"], self.own()["detail"]) == (False, "job errors")
        assert observer._own_failures([self.own()], [], {self.cid: DAY_START}) == {(self.cid, 100): 1}

    def test_the_own_row_exists_before_the_post(self) -> None:
        seen = []

        def look(method, path, params):
            if method == "POST":
                seen.append([(r["vmid"], r["detail"], r["upid"]) for r in db.open_own_backups(self.cid)])

        self.fake.before.append(look)
        self.act(self.action(100))
        assert seen == [[(100, "starting", "")]]

    def test_crash_between_post_and_record_starts_nothing_twice(self) -> None:
        self.fake.request(
            "POST", "/api2/json/nodes/pve-node-1/vzdump", {"vmid": "100", "storage": "pbs-a", "remove": "0"}
        )
        self.fake.calls.clear()
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "node_busy", "")]
        assert db.open_own_backups() == []

    def test_never_two_backups_of_one_guest(self) -> None:
        self.act(self.action(100))
        self.fake.calls.clear()
        self.fake.tasks.clear()  # the node list shows nothing (e.g. unreadable for a moment): the own row still holds
        self.act(self.action(100), now=NOW + timedelta(minutes=1))
        assert self.posts() == []
        assert ("vm/100", "own_open", "") in self.decisions()
        with self.assertRaises(db.OwnBackupOpen):  # the database's guard
            db.record_own_backup(cluster_id=self.cid, node="pve-node-1", vmid=100, pbs_host=PBS, store=STORE, ns="",
                                 grp="vm/100", started_at=NOW)  # fmt: skip

    def test_guest_moved_is_held_not_counted(self) -> None:
        self.fake.move_guest(100, "pve-node-2")
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "guest_moved", "")]
        assert db.list_own_backups(NOW - timedelta(days=1)) == []

    def test_a_locked_template_or_gone_guest_is_held(self) -> None:
        self.fake.guests[100]["lock"] = "migrate"
        self.fake.guests[102]["template"] = True
        self.fake.add_guest(103, "pve-node-2")
        del self.fake.guests[101]
        self.act(self.action(100), self.action(101, "pve-node-2"), self.action(102))
        assert self.posts() == []
        assert sorted(self.decisions()) == [("vm/100", "guest_locked", ""), ("vm/101", "guest_gone", ""),
                                            ("vm/102", "template", "")]  # fmt: skip

    def test_an_ok_answer_closes_the_row_as_not_started(self) -> None:
        # Between the live read and the POST the guest moved: PVE answers "OK" and starts nothing (source).
        def move(method, path, params):
            if method == "POST":
                self.fake.move_guest(100, "pve-node-2")

        self.fake.before.append(move)
        self.act(self.action(100))
        row = self.own()
        assert (row["ok"], row["detail"]) == (False, "not_started: OK") and row["ended_at"] is not None
        assert observer._own_failures([row], [], {self.cid: DAY_START}) == {}  # no attempt

    def test_a_lock_timeout_is_node_busy_not_an_attempt(self) -> None:
        def foreign(method, path, params):  # a foreign vzdump takes the node lock between check and start
            if method == "POST" and not self.fake.running("pve-node-1"):
                self.fake.start_foreign_vzdump("pve-node-1", None)

        self.fake.before.append(foreign)
        self.act(self.action(100))
        upid = self.own()["upid"]
        self.fake.finish(upid)  # ends with the lock timeout, whatever the test says
        self.act(self.action(100), now=NOW + timedelta(minutes=1))
        row = self.own()
        assert row["ok"] is False and row["detail"].startswith("node_busy: can't acquire lock")
        assert observer._own_failures([row], [], {self.cid: DAY_START}) == {}
        self.act(self.action(100), now=NOW + timedelta(minutes=2))
        assert len(self.posts()) == 1  # the foreign vzdump still runs: node busy, no retry storm
        assert ("vm/100", "node_busy", "") in self.decisions()

    def test_slot_full_on_the_live_pbs_read(self) -> None:
        writer = {"kind": "backup", "store": STORE, "ns": "", "group": "vm/900", "upid": "UPID:x"}
        self.pbs_tasks = [writer, {**writer, "group": "vm/901", "upid": "UPID:y"}]  # both slots taken
        self.act(self.action(100), self.action(101, "pve-node-2"), obs=self.obs(slow=True))
        assert self.posts() == [] and {r for _g, r, _u in self.decisions()} == {"slot_full"}
        self.pbs_tasks = [writer]  # one slot free (a slow datastore takes two as well)
        self.act(
            self.action(100), self.action(101, "pve-node-2"), obs=self.obs(slow=True), now=NOW + timedelta(minutes=1)
        )
        assert len(self.posts()) == 1  # the last free slot: one start, also within one tick

    def test_beside_a_verify_a_slow_datastore_takes_one_writer_on_the_live_read(self) -> None:
        writer = {"kind": "backup", "store": STORE, "ns": "", "group": "vm/900", "upid": "UPID:x"}
        verify = {"kind": "verify", "store": STORE, "ns": "", "group": "vm/800", "upid": "UPID:v"}
        self.pbs_tasks = [writer, verify]  # a verify runs: the one writer beside it is there
        self.act(self.action(100), obs=self.obs(slow=True))
        assert self.posts() == [] and {r for _g, r, _u in self.decisions()} == {"slot_full"}
        self.pbs_tasks = [verify]
        self.act(
            self.action(100), self.action(101, "pve-node-2"), obs=self.obs(slow=True), now=NOW + timedelta(minutes=1)
        )
        assert len(self.posts()) == 1  # one start beside the verify, not two

    def test_running_pulls_take_no_backup_slot_also_on_a_slow_datastore(self) -> None:
        # stage 4: Backup Sentinel's own pulls (and foreign syncs) out of and into the datastore never hold a backup
        pull = {"kind": "sync", "store": STORE, "ns": "", "group": "vm/900", "upid": "UPID:pull-a"}
        self.pbs_tasks = [pull, {**pull, "group": "vm/901", "upid": "UPID:pull-b"}]
        self.act(self.action(100), self.action(101, "pve-node-2"), obs=self.obs(slow=True))
        assert len(self.posts()) == 2  # two backup writers, the pulls beside them

    def test_an_unreadable_pbs_is_recheck_failed(self) -> None:
        self.mp.setattr(backup_exec, "fetch_running_tasks", mock.Mock(side_effect=observer.APIError("down")))
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "recheck_failed", "")]

    def test_one_start_per_node_per_tick(self) -> None:
        self.act(self.action(100), self.action(102), self.action(101, "pve-node-2"))
        assert sorted(p[2]["vmid"] for p in self.posts()) == ["100", "101"]
        assert ("vm/102", "guard_one_start", "") in self.decisions()

    def test_switches_are_read_again_before_the_post(self) -> None:
        db.set_switch("cluster", str(self.cid), "stop", None, "alice@example.com")
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "held_by_switch", "")]
        db.set_switch("cluster", str(self.cid), "pause", NOW + timedelta(hours=1), "alice@example.com")
        db.set_switch("global", "", "pause", NOW - timedelta(hours=1), "alice@example.com")  # expired
        self.act(self.action(102), now=NOW + timedelta(minutes=1))
        db.clear_switch("cluster", str(self.cid))
        db.set_switch("node", f"{self.cid}/pve-node-2", "maintenance", None, "alice@example.com")
        self.act(self.action(101, "pve-node-2"), now=NOW + timedelta(minutes=2))
        db.set_switch("pbs", PBS, "maintenance", None, "alice@example.com")
        db.clear_switch("node", f"{self.cid}/pve-node-2")
        self.act(self.action(101, "pve-node-2"), now=NOW + timedelta(minutes=3))
        assert self.posts() == [] and all(r == "held_by_switch" for _g, r, _u in self.decisions())

    def test_a_handed_back_cluster_gets_nothing(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "switched_off", "")]

    def test_a_403_holds_the_cluster_for_an_hour_and_others_go_on(self) -> None:
        other = self.add_cluster("pve-hamburg", "pve-hamburg.example.com")
        fake2 = self.new_fake("pve-hamburg.example.com")
        fake2.patch(self.mp)
        self.fake.deny("/nodes/pve-node-1/vzdump", "POST")
        guests = [self.guest(100), self.guest(100, cid=other)]
        with mock.patch.object(backup_exec.readiness, "reset") as reset:
            self.act(self.action(100), self.action(100, cid=other), obs=self.obs(guests))
        reset.assert_called_once()
        assert self.own()["ok"] is False
        assert self.own()["detail"] == "not_started: refused by PVE, HTTP 403: Permission check failed"
        assert len(self.posts(fake2)) == 1  # the other cluster goes on
        self.fake.calls.clear()
        self.act(self.action(102), obs=self.obs([*guests, self.guest(102)]), now=NOW + timedelta(minutes=30))
        assert self.posts() == [] and ("vm/102", "permission_hold", "") in self.decisions()
        self.act(self.action(102), obs=self.obs([*guests, self.guest(102)]), now=NOW + timedelta(minutes=61))
        assert len(self.posts()) == 1  # the hour is over (PVE refuses again: the fake still denies)

    def test_outcome_unknown_is_adopted_or_closed_after_two_ticks(self) -> None:
        self.fake.fail_next["POST"] = observer.APIError("PVE API request failed for POST: timed out")
        self.act(self.action(100))
        row = self.own()
        assert (row["upid"], row["detail"], row["ended_at"]) == ("", "outcome unknown", None)
        assert self.decisions() == [("vm/100", "outcome_unknown", "")]
        # PVE did start it after all: the vzdump of the guest by this token shows up and is adopted
        upid = self.fake._new_task("pve-node-1", 100, self.fake.token_user)
        self.act(now=NOW + timedelta(minutes=1))
        assert self.own()["upid"] == upid
        # a second one that never shows up: closed as not started after two ticks, no attempt
        self.fake.finish(upid)
        self.fake.fail_next["POST"] = observer.APIError("timed out")
        self.act(self.action(102), now=NOW + timedelta(minutes=2))
        self.act(now=NOW + timedelta(minutes=3))
        assert self.own(102)["ended_at"] is None
        self.act(now=NOW + timedelta(minutes=4))
        row = self.own(102)
        assert (row["ok"], row["detail"]) == (False, "not_started: outcome unknown")

    def test_a_status_unreadable_for_a_day_is_lost(self) -> None:
        self.act(self.action(100))
        upid = self.own()["upid"]
        del self.fake.tasks[upid]
        self.act(now=NOW + timedelta(minutes=1))
        assert self.own()["ended_at"] is None
        self.act(now=NOW + timedelta(hours=25))
        assert self.own()["ok"] is None and self.own()["detail"].startswith("lost:")

    def test_the_lost_timer_survives_restarts(self) -> None:
        """L5: measured from the row's start, not from memory - every deploy used to start the 24 h again."""
        self.act(self.action(100))
        del self.fake.tasks[self.own()["upid"]]
        for hours in (1, 10, 20):  # a restart before each tick: the memo is gone
            backup_exec.reset()
            self.act(now=NOW + timedelta(hours=hours))
            assert self.own()["ended_at"] is None
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append(k))
        backup_exec.reset()
        self.act(now=NOW + timedelta(hours=24, minutes=1))
        assert self.own()["ok"] is None and self.own()["detail"].startswith("lost:")
        assert sent == ["backup_unknown"]

    def test_a_start_without_upid_on_an_unreadable_node_is_lost_after_two_hours(self) -> None:
        self.fake.fail_next["POST"] = observer.APIError("PVE API request failed for POST: timed out")
        self.act(self.action(100))
        self.mp.setattr(backup_exec.pve_tasks, "node_tasks", mock.Mock(side_effect=observer.APIError("timed out")))
        backup_exec.reset()
        self.act(now=NOW + timedelta(minutes=30))
        assert self.own()["ended_at"] is None  # waits while the node cannot be read
        backup_exec.reset()
        self.act(now=NOW + timedelta(hours=2, minutes=1))
        assert self.own()["ok"] is None and self.own()["detail"].startswith("lost:")


class StopAndPause(ExecCase):
    def test_stop_aborts_own_running_backups_once_and_never_a_foreign_one(self) -> None:
        self.act(self.action(100))
        own = self.own()["upid"]
        foreign = self.fake.start_foreign_vzdump("pve-node-2", 101)
        db.set_switch("cluster", str(self.cid), "stop", None, "alice@example.com")
        self.act(now=NOW + timedelta(minutes=1))
        deletes = [c for c in self.fake.writes() if c[0] == "DELETE"]
        assert [parse.unquote(c[1]) for c in deletes] == [f"/nodes/pve-node-1/tasks/{own}"]
        assert self.fake.tasks[own]["status"] == "interrupted by signal" and "endtime" not in self.fake.tasks[foreign]
        self.act(now=NOW + timedelta(minutes=2))  # once: the row is settled now, nothing sent again
        assert len([c for c in self.fake.writes() if c[0] == "DELETE"]) == 1
        row = self.own()
        assert row["ok"] is None and row["detail"] == "aborted on stop: interrupted by signal"
        assert ("vm/100", "cluster_stop", "UPID:") in self.decisions()

    def test_the_global_stop_aborts_too(self) -> None:
        self.act(self.action(100))
        db.set_switch("global", "", "stop", None, "alice@example.com")
        self.act(now=NOW + timedelta(minutes=1))
        assert [c[0] for c in self.fake.writes()] == ["POST", "DELETE"]

    def test_pause_aborts_nothing(self) -> None:
        self.act(self.action(100))
        db.set_switch("cluster", str(self.cid), "pause", NOW + timedelta(hours=2), "alice@example.com")
        db.set_switch("global", "", "pause", None, "alice@example.com")
        self.act(now=NOW + timedelta(minutes=1))
        assert [c[0] for c in self.fake.writes()] == ["POST"]


class Wiring(ExecCase):
    def test_executor_settle_leaves_backup_rows_alone(self) -> None:
        self.act(self.action(100))
        with mock.patch.object(executor, "fetch_task_status") as pbs_status:
            executor.settle(self.obs(), NOW + timedelta(minutes=1), db.list_pbs_connections())
        pbs_status.assert_not_called()
        assert self.own()["ended_at"] is None

    def test_executor_hands_backups_to_backup_exec(self) -> None:
        with mock.patch.object(backup_exec, "act") as backup:
            executor.act([self.action(100)], self.obs(), NOW)
        ((actions, _obs, _now), _kw) = backup.call_args
        assert [a.group for a in actions] == ["vm/100"]
        assert db.list_conductor_decisions(NOW - timedelta(days=1), "active") == []  # no "unsupported" row

    def test_virtual_backups_never_reach_backup_exec(self) -> None:
        # cluster active, its target datastore in dry run: the real plan's backups go through, nothing virtual
        state = self.obs().state
        virtual = Action(kind="abort", ds=(PBS, STORE), group="vm/100", upid="virtual:1")
        verify = Action(kind="start_verify", ds=(PBS, STORE), group="vm/100")
        chosen = engine.active_actions([self.action(100), virtual, verify], state)
        assert chosen == [self.action(100)]
        off = engine.real_state(self.obs(mode="dry_run").state)
        assert engine.active_actions([self.action(100)], off) == []


class EndToEnd(ExecCase):
    """Three ticks of the real engine (observer with its fetchers patched to the fake) on an active cluster with two
    nodes and one slow datastore."""

    def setUp(self) -> None:
        super().setUp()
        db.sync_cluster_inventory(self.cid, [{"name": "pve-node-1", "status": "online"},
                                             {"name": "pve-node-2", "status": "online"}],
                                  [{"node_name": n, "vmid": v, "name": f"g{v}", "backup_kind": "daily",
                                    "last_backup_at": None}
                                   for v, n in ((100, "pve-node-2"), (101, "pve-node-1"), (102, "pve-node-1"))])  # fmt: skip
        self.fake.move_guest(100, "pve-node-2")
        self.fake.move_guest(101, "pve-node-1")
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": PBS, "fingerprint": "",
                                               "datastore": STORE, "namespace": "", "pbs_id": pbs_id}])  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="active", default_storage="pbs-a")
        db.set_conductor_datastore(PBS, STORE, slow=True)
        # A foreign backup writer holds one of the datastore's two slots throughout: one backup at a time is left.
        self.pbs_tasks = [{"upid": "UPID:pbs:foreign", "kind": "backup", "store": STORE, "ns": "", "group": "vm/900",
                           "started": NOW - timedelta(hours=1), "remote": "", "remote_store": ""}]  # fmt: skip
        for vmid, seconds in ((100, 900), (101, 300), (102, 600)):  # 101 is the shortest, then 102, then 100
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("INSERT INTO backup_events (vm_id, started_at, finished_at, duration_seconds, status,"
                            " full_backup, source) SELECT id, %s, %s, %s, 'ok', TRUE, 'pve' FROM vms"
                            " WHERE cluster_id = %s AND vmid = %s",
                            (NOW - timedelta(days=3), NOW - timedelta(days=3), seconds, self.cid, vmid))  # fmt: skip
                conn.commit()
        for name in ("fetch_datastore_maintenance", "fetch_gc_status"):
            self.mp.setattr(observer, name, mock.Mock(return_value={} if "maintenance" in name else None))
        self.mp.setattr(observer, "fetch_running_tasks", lambda conn, **kw: [dict(t) for t in self.pbs_tasks])
        self.mp.setattr(observer, "may_list_all_tasks", lambda conn, **kw: True)
        self.mp.setattr(observer, "fetch_group_snapshots", lambda *a, **kw: [])
        self.mp.setattr(observer, "running_backups", self.running)
        self.mp.setattr(observer, "fetch_guest_power_tasks", lambda *a, **kw: PowerTasks({}, NOW - timedelta(days=30)))

    def running(self, cluster: dict, nodes: list[str]):
        out = {}
        for upid in self.fake.running():
            task = self.fake.tasks[upid]
            if task["node"] in nodes and task["id"]:
                out[int(task["id"])] = {"node": task["node"], "upid": upid,
                                        "started_at": datetime.fromtimestamp(task["starttime"], UTC)}  # fmt: skip
        return out, set()

    def tick(self, minutes: int) -> list[str]:
        before = len(self.posts())
        self.fake.now = NOW + timedelta(minutes=minutes)
        engine.tick(NOW + timedelta(minutes=minutes), act=executor.act)
        return [p[2]["vmid"] for p in self.posts()[before:]]

    def test_a_guest_migrated_since_the_inventory_sync_is_planned_on_its_new_node_the_next_tick(self) -> None:
        # Before v4.20.13 the plan kept the old node until the hourly inventory sync: the guest was held every
        # tick ("moved") and, first in its old node's queue, kept the node's other guests waiting behind it.
        def node_of(vmid: int) -> str:
            return {g["vmid"]: g["node_name"] for g in db.list_cluster_guests(self.cid)}[vmid]

        self.fake.move_guest(101, "pve-node-2")  # PVE has it there; the database still says pve-node-1
        assert self.tick(0) == []  # 101 is the first of all: held as moved, nothing started on the wrong node
        assert node_of(101) == "pve-node-2"  # ... and its new node is stored at once
        assert self.tick(1) == ["101"]
        assert "/nodes/pve-node-2/" in self.posts()[-1][1]
        db.set_guest_nodes(self.cid, {102: "no-such-node"})  # a node the cluster does not have is not taken
        assert node_of(102) == "pve-node-1"

    def test_shortest_first_one_at_a_time_retry_last_and_a_second_failure_left_alone(self) -> None:
        # 101 (300 s) and 102 (600 s) on pve-node-1, 100 (900 s) on pve-node-2; the datastore takes one backup.
        assert self.tick(0) == ["101"]  # the shortest
        assert self.tick(1) == []  # it runs: the slow datastore's slot is taken
        self.fake.finish(self.own(101)["upid"], "job errors")  # 101 fails once
        assert self.tick(2) == []  # planned before its result was known: not started again in the tick that settles it
        assert self.tick(3) == ["102"]  # the retry goes to the end of its node's queue: 102 is fresh there
        self.fake.finish(self.own(102)["upid"])
        assert self.tick(4) == []  # settled in this tick
        assert self.tick(5) == ["100"]  # 102 counts as backed up; 101's retry waits 30 min after its failure (A8)
        self.fake.finish(self.own(100)["upid"])
        assert self.tick(6) == [] and self.tick(20) == []
        assert self.tick(32) == ["101"]  # the gap is over: the retry
        self.fake.finish(self.own(101)["upid"], "job errors")  # a second failure
        assert self.tick(33) == [] and self.tick(70) == []  # 101 is left alone for the day
        assert [p[2]["vmid"] for p in self.posts()] == ["101", "102", "100", "101"]  # nothing twice beyond the retry
        state = engine.last()[0].state
        assert {g.vmid: (g.attempts, g.needs_attention) for g in state.guests} == {
            100: (0, False),
            101: (2, True),
            102: (0, False),
        }


class FailureReason(ExecCase):
    def test_a_max_backup_limit_failure_names_the_cause_and_the_fix(self) -> None:
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, d)))
        self.act(self.action(100))
        line = (
            "ERROR: Backup of VM 100 failed - There is a max backup limit of 7 enforced by the target storage or"
            " the vzdump parameters. Either increase the limit or delete old backups."
        )
        self.fake.finish(self.own()["upid"], "job errors", log=[line])
        self.act(now=NOW + timedelta(minutes=1))
        assert self.own()["detail"].startswith("job errors: There is a max backup limit of 7")
        ((kind, detail),) = sent
        assert kind == "backup_failed" and "max backup limit" in detail and "keep-all=1" in detail


class NightWindow(EndToEnd):
    """A4: no new backup starts outside the cluster's night window (start_time 18:30 until night_end 07:00)."""

    def at(self, local_hhmm: str, day: int = 29) -> datetime:
        from zoneinfo import ZoneInfo

        h, m = (int(x) for x in local_hhmm.split(":"))
        return datetime(2026, 11, day, h, m, tzinfo=ZoneInfo("Europe/Berlin")).astimezone(UTC)

    def tick_at(self, when: datetime) -> list[str]:
        before = len(self.posts())
        self.fake.now = when
        engine.tick(when, act=executor.act)
        return [p[2]["vmid"] for p in self.posts()[before:]]

    def test_activated_at_17_45_nothing_starts_before_18_30(self) -> None:
        assert self.tick_at(self.at("17:45")) == []
        assert self.tick_at(self.at("18:29")) == []
        assert self.tick_at(self.at("18:31")) == ["101"]

    def test_activated_in_the_day_reports_no_miss_of_the_night_before(self) -> None:
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, s)))
        db.set_conductor_cluster(self.cid, active_since=self.at("17:45"))
        assert self.tick_at(self.at("17:45")) == []
        assert [k for k, _s in sent if k == "backup_missed"] == []

    def test_nothing_starts_in_the_day_and_a_guest_still_due_is_reported(self) -> None:
        db.set_conductor_cluster(self.cid, active_since=self.at("12:00", day=28))
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, s)))
        assert self.tick_at(self.at("07:05", day=30)) == []
        assert ("backup_missed", "pve-berlin/101") in sent

    def test_a_guest_made_due_by_a_change_in_the_day_is_no_miss_of_the_night(self) -> None:
        """The night is judged once, at its end: a guest without a backup then, given one in the afternoon, was
        not due when the night ended."""
        db.set_conductor_cluster(self.cid, active_since=self.at("12:00", day=28))
        vm_id = {g["vmid"]: g["id"] for g in db.list_cluster_guests(self.cid)}[100]
        db.upsert_guest_conductor(vm_id, c_backup="none")
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, s)))
        assert self.tick_at(self.at("07:05", day=30)) == []
        missed = [s for k, s in sent if k == "backup_missed"]
        assert "pve-berlin/100" not in missed
        db.upsert_guest_conductor(vm_id, c_backup="default")
        assert self.tick_at(self.at("16:10", day=30)) == []
        assert [s for k, s in sent if k == "backup_missed"] == missed  # nothing new: the night was judged at 07:05

    def test_an_hourly_guest_starts_in_its_daytime_window_and_daily_ones_wait(self) -> None:
        """D1: the hourly run is the exception to the night window (planner and the executor's own check); its
        daytime run is no "backup missed" of the night and the daily guests still wait."""
        db.set_conductor_cluster(self.cid, active_since=self.at("12:00", day=28))
        vm_id = {g["vmid"]: g["id"] for g in db.list_cluster_guests(self.cid)}[101]
        db.upsert_guest_conductor(vm_id, c_cadence="hourly", c_hourly_every=2, c_hourly_nightly=False)
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, s)))
        assert self.tick_at(self.at("07:01", day=30)) == ["101"]  # the 07:00 slot; 100 and 102 wait for the night
        assert ("backup_missed", "pve-berlin/101") not in sent
        self.fake.finish(self.own(101)["upid"])
        assert self.tick_at(self.at("07:02", day=30)) == []  # settles it
        assert self.tick_at(self.at("08:30", day=30)) == []  # done for the 07:00 slot
        assert self.tick_at(self.at("09:00", day=30)) == ["101"]  # the 09:00 slot

    def test_the_executor_checks_the_window_itself(self) -> None:
        backup_exec.act([self.action(101)], self.obs(), self.at("12:00"))
        assert self.posts() == [] and self.decisions()[-1][1] == "outside_night"

    def test_the_planner_holds_outside_the_window(self) -> None:
        from dataclasses import replace

        from app.services.conductor.planner import plan

        state = self.obs().state
        cluster = replace(state.clusters[0], night_end=NOW - timedelta(minutes=1))
        assert [a for a in plan(replace(state, clusters=(cluster,))) if a.kind == "start_backup"] == []
        cluster = replace(cluster, night_end=NOW + timedelta(hours=8))
        assert [a for a in plan(replace(state, clusters=(cluster,))) if a.kind == "start_backup"]

    def test_a_backup_running_at_night_end_is_never_aborted_and_not_started_again(self) -> None:
        assert self.tick_at(self.at("18:31")) == ["101"]
        for when in (self.at("07:05", day=30), self.at("12:00", day=30), self.at("18:31", day=30)):
            assert "101" not in self.tick_at(when)
        assert [c for c in self.fake.writes() if c[0] == "DELETE"] == []  # never aborted for the window
        assert self.own(101)["ended_at"] is None  # still running, still Backup Sentinel's
        assert "101" not in [p[2]["vmid"] for p in self.posts()[1:]]  # not started again while it runs


class Refusals(ExecCase):
    def error(self, status: int, body: str) -> observer.APIError:
        exc = observer.APIError(f"PVE API returned HTTP {status} for POST /api2/json/nodes/pve-node-1/vzdump: {body}")
        exc.status = status
        return exc

    def test_a_4xx_holds_the_cluster_is_no_attempt_and_names_the_parameter(self) -> None:
        sent = []
        self.mp.setattr(backup_exec.notifications, "notify_conductor", lambda k, s, d="", **p: sent.append((k, p)))
        body = '{"errors": {"fleecing": "invalid format"}, "message": "Parameter verification failed."}'
        self.fake.fail_next["POST"] = self.error(400, body)
        self.act(self.action(100))
        row = self.own()
        assert (
            row["detail"]
            == "not_started: refused by PVE, HTTP 400: Parameter verification failed.; fleecing: invalid format"
        )
        assert observer._own_failures([row], [], {self.cid: DAY_START}) == {}  # not the guest's attempt
        assert [k for k, _p in sent] == ["backup_refused"] and "fleecing" in sent[0][1]["reason"]
        assert "fleecing: invalid format" in backup_exec.held(self.cid, NOW)
        self.fake.calls.clear()
        self.act(self.action(102), now=NOW + timedelta(minutes=5))
        assert self.posts() == [] and ("vm/102", "permission_hold", "") in self.decisions()
        # the held row names the refused start's own task: the Run tab shows PVE's refusal with it
        held_row = next(r for r in db.list_conductor_decisions(NOW - timedelta(days=1), "active")
                        if r["grp"] == "vm/102")  # fmt: skip
        assert held_row["task_id"] == row["id"]

    def test_a_5xx_or_proxy_error_is_an_unknown_outcome(self) -> None:
        for status in (500, 596):
            backup_exec.reset()
            self.fake.fail_next["POST"] = self.error(status, "proxy error")
            vmid = 100 if status == 500 else 102
            self.act(self.action(vmid))
            row = self.own(vmid)
            assert (row["ended_at"], row["detail"]) == (None, "outcome unknown")


class TargetDiffers(ExecCase):
    """A6: no taken-over job wrote the guest to its target, one wrote it elsewhere: held until confirmed."""

    def setUp(self) -> None:
        super().setUp()
        db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-b",
                                     {"id": "backup-b", "storage": "pbs-b", "vmid": "100", "schedule": "21:00"}, NOW)  # fmt: skip

    def test_a_target_switch_is_held_until_confirmed(self) -> None:
        self.act(self.action(100))
        assert self.posts() == [] and self.decisions() == [("vm/100", "target_differs_from_job", "")]
        assert backup_exec.target_held(self.cid) == {100: ("pbs-a", ["pbs-b"])}
        backup_exec.confirm_target(self.cid, 100, "pbs-a")
        assert backup_exec.target_held(self.cid) == {}
        self.act(self.action(100), now=NOW + timedelta(minutes=1))
        assert len(self.posts()) == 1

    def test_a_guest_its_job_wrote_to_the_target_is_not_held(self) -> None:
        db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-a",
                                     {"id": "backup-a", "storage": "pbs-a", "all": 1, "schedule": "21:00"}, NOW)  # fmt: skip
        self.act(self.action(100))
        assert len(self.posts()) == 1


class LockInTheLog(ExecCase):
    def test_a_lock_timeout_only_the_log_names_is_node_busy(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"], "unexpected status",
                         log=["INFO: trying to get global lock - waiting...", "ERROR: can't acquire lock '/var/run/vzdump.lock' - got timeout"])  # fmt: skip
        self.act(now=NOW + timedelta(minutes=1))
        row = self.own()
        assert row["ok"] is False and row["detail"].startswith("node_busy: unexpected status")
        assert observer._own_failures([row], [], {self.cid: DAY_START}) == {}


class LockedTooLong(ExecCase):
    def test_a_guest_locked_for_more_than_two_hours_at_night_is_reported(self) -> None:
        sent = []
        self.mp.setattr(
            backup_exec.notifications, "notify_conductor", lambda k, s, d="", guest="", **p: sent.append((k, s, p))
        )
        self.fake.guests[100]["lock"] = "backup"
        for minutes in (0, 60, 119):
            self.act(self.action(100), now=NOW + timedelta(minutes=minutes))
        assert sent == []
        self.act(self.action(100), now=NOW + timedelta(minutes=121))
        assert sent == [("backup_guest_locked", "pve-berlin/100", {"lock": "backup"})]
        self.fake.guests[100]["lock"] = None
        self.act(self.action(100), now=NOW + timedelta(minutes=122))
        assert len(self.posts()) == 1 and (self.cid, 100) not in backup_exec._locked_since


class GuestRefused(Refusals):
    def test_after_a_4xx_hold_the_guest_is_left_for_the_night_and_another_4xx_holds_again(self) -> None:
        self.fake.fail_next["POST"] = self.error(400, '{"message": "bad fleecing"}')
        self.act(self.action(100))
        assert 100 in backup_exec.refused_guests(self.cid, NOW)
        later = NOW + timedelta(minutes=61)  # the cluster hold is over
        self.act(self.action(100), now=later)
        assert ("vm/100", "guest_refused", "") in self.decisions() and len(self.posts()) == 1  # not tried again
        self.fake.fail_next["POST"] = self.error(400, '{"message": "bad too"}')
        self.act(self.action(102), now=later + timedelta(minutes=1))  # a different guest: systematic
        assert backup_exec.held(self.cid, later + timedelta(minutes=2))
