"""The restore queue asks the conductor's gate early with a run's source alone and again as its LAST check (stage 5). The gate only ever holds a run
back; without any conductor switch the queue behaves exactly as before. `restore_worker.execute` is always
patched: no test here starts a real restore."""

import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_restore_loop as loop
from conductor_factories import ds, state, task

from app import db, db_restore
from app.services import restore_orchestrator as orch
from app.services import restore_worker
from app.services.conductor import engine, observer, restore_gate

HOST_A = "pbs-a.example.com"
DS_1 = (HOST_A, "ds1")


def setUpModule() -> None:
    db.init_db()


class _TwoStoreServer(loop._DrainServer):
    """vm 100 reads pbs-a/ds1/prod, vm 101 pbs-b/ds2."""

    def list_pbs_storages(self):
        return [
            {"storage": "local-pbs", "server": "pbs-a", "datastore": "ds1", "namespace": "prod", "fingerprint": ""},
            {"storage": "other-pbs", "server": "pbs-b", "datastore": "ds2", "namespace": "", "fingerprint": ""},
        ]


class DrainGateTest(unittest.TestCase):
    def setUp(self):
        restore_gate.reset()
        engine.reset()
        self.addCleanup(restore_gate.reset)
        self.addCleanup(engine.reset)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE conductor_datastore, conductor_cluster, conductor_decisions, restore_runs RESTART IDENTITY CASCADE"
            )
            conn.commit()
        loop.DrainSkipTest.setUp(self)  # cluster "prod", vms 100 + 101 auto-restore, backups on pbs-a/ds1/prod
        for name, host in (("pbs-a", HOST_A), ("pbs-b", "pbs-b.example.com")):
            db.upsert_pbs_connection(
                self.cid,
                {"name": name, "api_url": f"https://{host}:8007", "api_token_id": "a@pbs!t", "api_token_secret": "s"},
            )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE backup_events SET locations = %s WHERE vm_id = %s", (["pbs:pbs-b/ds2"], self.ids[101]))
            conn.commit()
        dns = mock.patch.object(restore_gate, "_dns", return_value=set())
        dns.start()
        self.addCleanup(dns.stop)
        self.ran: list[int] = []

    def fake_execute(self, run_id, plan, srv, **kw):
        self.ran.append(run_id)
        db_restore.record_run_result(run_id, plan.vm_id, "passed", duration_seconds=0)
        return "passed"

    def drain(self, server):
        with mock.patch.object(restore_worker, "execute", side_effect=self.fake_execute):
            orch.drain(loop.CONFIG, server)

    def tick_gc_on_ds1(self):
        now = datetime.now(UTC)
        st = state([], datastores=[ds(DS_1, last_gc_end=now - timedelta(days=1))], tasks=[task("gc", ds_key=DS_1)])
        engine._set_last((observer.Observation(replace(st, now=now)), []))

    def test_held_run_stays_queued_and_the_next_one_from_another_datastore_runs(self):
        db.set_conductor_datastore(*DS_1, mode="active")
        self.tick_gc_on_ds1()
        server = _TwoStoreServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        held = db_restore.create_run(self.ids[100])
        other = db_restore.create_run(self.ids[101])
        self.drain(server)
        self.assertEqual(self.ran, [other])
        self.assertEqual(db_restore.get_run(held)["status"], "queued")
        self.drain(server)  # asked again: still held while the GC runs
        self.assertEqual(self.ran, [other])

    def test_a_held_run_costs_no_question_about_its_backups(self):
        """Fresh after an app start (nothing remembered): the held run is passed over from its source
        datastore alone; only the run that can start is asked for its snapshots."""
        db.set_conductor_datastore(*DS_1, mode="active")
        self.tick_gc_on_ds1()
        server = _TwoStoreServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        asked: list[tuple[str, int]] = []
        listed = server.list_snapshots

        def list_snapshots(storage, vmid):
            asked.append((storage, vmid))
            return listed(storage, vmid)

        server.list_snapshots = list_snapshots
        held = db_restore.create_run(self.ids[100])
        other = db_restore.create_run(self.ids[101])
        self.drain(server)
        self.assertEqual(self.ran, [other])
        self.assertEqual(asked, [("other-pbs", 101)])
        self.assertEqual(restore_gate.queue_note(held)["reason"], "restore_wait_gc")

    def test_a_busy_datastore_is_judged_once_per_pass(self):
        """Two tests read the datastore a GC holds: the second takes the first one's answer over."""
        db.set_conductor_datastore(*DS_1, mode="active")
        self.tick_gc_on_ds1()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE backup_events SET locations = %s WHERE vm_id = %s", (["pbs:pbs-a/ds1/prod"], self.ids[101])
            )
            conn.commit()
        server = _TwoStoreServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        first = db_restore.create_run(self.ids[100])
        second = db_restore.create_run(self.ids[101])
        with mock.patch.object(restore_gate, "_reason", wraps=restore_gate._reason) as judged:
            self.drain(server)
        self.assertEqual(self.ran, [])
        self.assertEqual(judged.call_count, 1)
        for run_id in (first, second):
            self.assertEqual(restore_gate.queue_note(run_id)["reason"], "restore_wait_gc")

    def test_the_host_describes_itself_once_per_pass(self):
        """Two tests wait for room: the host's storages and its free resources are read once, not per test."""
        server = _TwoStoreServer(avail=100, size_by_vmid={100: 200, 101: 300})
        calls: dict[str, int] = {}
        for name in ("list_pbs_storages", "free_resources"):
            real = getattr(server, name)

            def counted(*a, _name=name, _real=real, **kw):
                calls[_name] = calls.get(_name, 0) + 1
                return _real(*a, **kw)

            setattr(server, name, counted)
        db_restore.create_run(self.ids[100])
        db_restore.create_run(self.ids[101])
        self.drain(server)
        self.assertEqual(self.ran, [])
        self.assertEqual(calls, {"list_pbs_storages": 1, "free_resources": 1})

    def test_without_any_conductor_switch_drain_is_unchanged(self):
        # As DrainSkipTest.test_too_big_run_is_skipped_small_one_runs, with the gate in place.
        server = _TwoStoreServer(avail=100, size_by_vmid={100: 200, 101: 50})
        big = db_restore.create_run(self.ids[100])
        small = db_restore.create_run(self.ids[101])
        with mock.patch.object(engine, "last", side_effect=AssertionError("the gate must not read the tick")):
            self.drain(server)
        self.assertEqual(db_restore.get_run(big)["status"], "queued")
        self.assertEqual(self.ran, [small])

    def test_an_active_cluster_alone_gates_nothing(self):
        # stage 3: Backup Sentinel runs the cluster's backups, its source datastore stays off - the queue is as before
        db.set_conductor_cluster(self.cid, mode="active")
        self.tick_gc_on_ds1()
        server = _TwoStoreServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        first = db_restore.create_run(self.ids[100])
        self.drain(server)
        self.assertEqual(self.ran, [first])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM conductor_decisions")
            self.assertEqual(cur.fetchone()["n"], 0)  # nothing recorded either

    def test_the_gate_is_asked_last(self):
        db.set_conductor_datastore(*DS_1, mode="active")
        server = _TwoStoreServer(avail=100, size_by_vmid={100: 200, 101: 50})
        big = db_restore.create_run(self.ids[100])  # does not fit the disk: skipped before the gate
        with mock.patch.object(restore_gate, "check", side_effect=AssertionError("asked for a run that cannot run")):
            self.drain(server)
        self.assertEqual(db_restore.get_run(big)["status"], "queued")
        self.assertEqual(self.ran, [])

    def test_hand_back_releases_a_held_run_at_the_next_pass(self):
        db.set_conductor_datastore(*DS_1, mode="active")
        self.tick_gc_on_ds1()
        server = loop._DrainServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        run = db_restore.create_run(self.ids[100])
        self.drain(server)
        self.assertEqual(self.ran, [])
        db.set_conductor_datastore(*DS_1, mode="dry_run")  # handed back; the last tick still says active
        self.drain(server)
        self.assertEqual(self.ran, [run])

    def test_gate_never_adds_a_start(self):
        # The gate lets everything through: exactly the runs the old checks allow run (the big one stays).
        server = _TwoStoreServer(avail=100, size_by_vmid={100: 200, 101: 50})
        big = db_restore.create_run(self.ids[100])
        small = db_restore.create_run(self.ids[101])
        free = restore_gate.GateAnswer(hold=False, reason="", mode="off", group=None)
        with mock.patch.object(restore_gate, "check", return_value=free) as gate:
            self.drain(server)
        self.assertEqual(self.ran, [small])
        self.assertEqual(db_restore.get_run(big)["status"], "queued")
        # asked early with the source alone (both runs) and once more with the real plan of the one that fits
        asked = [(c.args[0]["id"], hasattr(c.args[1], "snapshot_id")) for c in gate.call_args_list]
        self.assertEqual([i for i, real in asked if real], [small])
        self.assertEqual({i for i, real in asked if not real}, {big, small})

    def test_the_queue_pause_still_wins(self):
        db.set_conductor_datastore(*DS_1, mode="active")
        server = loop._DrainServer(avail=10**6, size_by_vmid={100: 10, 101: 10})
        db_restore.create_run(self.ids[100])
        with mock.patch.object(orch.restore_config, "queue_paused", return_value=True):
            with mock.patch.object(restore_gate, "check", side_effect=AssertionError("paused")):
                self.drain(server)
        self.assertEqual(self.ran, [])


class _DisabledStoreServer(_TwoStoreServer):
    """The restore host's storage for pbs-a is disabled: PVE refuses to list it (HTTP 500)."""

    def list_snapshots(self, storage, vmid):
        if storage == "local-pbs":
            raise RuntimeError(
                "PVE-Restore API returned HTTP 500 for /nodes/r/storage/local-pbs/content: "
                '{"message":"storage \'local-pbs\' is disabled\n","data":null}'
            )
        return super().list_snapshots(storage, vmid)


class DrainUnreadableSourceTest(DrainGateTest):
    """A run whose source cannot be read waits with its reason; the runs behind it start (v4.22.1: the
    error ended the whole pass, every 45 s, and the page said nothing)."""

    def test_disabled_storage_holds_only_its_own_run_and_names_the_reason(self):
        blocked = db_restore.create_run(self.ids[100])
        other = db_restore.create_run(self.ids[101])
        self.drain(_DisabledStoreServer(10**12, {100: 10, 101: 10}))
        self.assertEqual(self.ran, [other])
        self.assertEqual(db_restore.get_run(blocked)["status"], "queued")
        self.assertEqual(orch.queue_wait(blocked), ("storage_disabled", "local-pbs"))
        self.assertIsNone(orch.queue_wait(other))
        # the storage is enabled again: the next pass starts it and forgets the reason
        self.drain(_TwoStoreServer(10**12, {100: 10, 101: 10}))
        self.assertEqual(self.ran, [other, blocked])
        self.assertIsNone(orch.queue_wait(blocked))

    def test_any_other_read_error_waits_too_with_the_error_shortened(self):
        self.assertEqual(
            orch._source_wait(RuntimeError("timed out\n  after 30 s")), ("source_error", "timed out after 30 s")
        )
        self.assertEqual(len(orch._source_wait(RuntimeError("x" * 900))[1]), 200)

    def test_every_wait_reason_has_its_words_in_both_languages(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        for lang in ("de", "en"):
            words = json.loads((root / "app" / "i18n" / f"{lang}.json").read_text())
            for reason in ("storage_disabled", "source_error", "no_mgmt_ip", "disk", "ram", "perf_test"):
                self.assertIn(f"restore.wait.{reason}", words)
