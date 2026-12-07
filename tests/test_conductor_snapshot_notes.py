"""Snapshots without a comment get their guest's name (v4.20.1): the choice (pure) and the executor against the
fake PBS, with the listing read the way the hourly sync reads it (gated: TRUNCATEs tables)."""

import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from test_conductor_executor import DS, HOST, NOW, STORE, ExecutorTestCase

from app import db
from app.services import pbs
from app.services.conductor import executor, job_options, snapshot_notes
from app.services.conductor.model import Guest
from app.services.conductor.settings import GuestPlan


def row(backup_id: str, at: datetime, pbs_id: int = 1, store: str = STORE, ns: str = "") -> dict:
    return {"pbs_id": pbs_id, "store": store, "ns": ns, "backup_type": "vm", "backup_id": backup_id,
            "backup_time": int(at.timestamp())}  # fmt: skip


class WantedTests(unittest.TestCase):
    def names(self, key):
        return {"vm/100": "app-server", "vm/101": None}.get(key[3])

    def test_one_per_snapshot_whatever_registration_lists_it_newest_first(self) -> None:
        old, new = NOW - timedelta(days=2), NOW - timedelta(days=1)
        rows = [row("100", new), row("100", new, pbs_id=2), row("100", old)]
        found = snapshot_notes.wanted(rows, {1: HOST, 2: HOST}, [DS], self.names)
        self.assertEqual(
            [(f.time, f.name, f.pbs_ids) for f in found], [(new, "app-server", (1, 2)), (old, "app-server", (1,))]
        )
        self.assertEqual(found[0].key, (HOST, STORE, "", "vm/100"))

    def test_no_name_no_active_datastore_no_registration_nothing(self) -> None:
        at = NOW - timedelta(days=1)
        self.assertEqual(snapshot_notes.wanted([row("101", at)], {1: HOST}, [DS], self.names), [])  # nameless guest
        self.assertEqual(snapshot_notes.wanted([row("100", at)], {1: HOST}, [], self.names), [])
        self.assertEqual(snapshot_notes.wanted([row("100", at, store="other")], {1: HOST}, [DS], self.names), [])
        self.assertEqual(snapshot_notes.wanted([row("100", at)], {}, [DS], self.names), [])

    def test_at_most_twenty_per_datastore_and_what_was_tried_is_passed_over(self) -> None:
        rows = [row("100", NOW - timedelta(hours=h)) for h in range(1, 31)]
        found = snapshot_notes.wanted(rows, {1: HOST}, [DS], self.names)
        self.assertEqual(len(found), snapshot_notes.MAX_NOTES_PER_DATASTORE)
        tried = {f.time for f in found}
        later = snapshot_notes.wanted(rows, {1: HOST}, [DS], self.names, lambda _k, at: at in tried)
        self.assertEqual(len(later), 10)
        self.assertFalse(tried & {f.time for f in later})


class DefaultNotesTests(unittest.TestCase):
    def test_a_run_without_a_job_or_with_a_job_without_notes_carries_the_guests_name(self) -> None:
        none = job_options.for_guest(100, "pbs-a", "daily", [], {100}, None, "")
        self.assertEqual(none.notes_template, "{{guestname}}")
        bare = job_options.for_guest(
            100, "pbs-a", "daily", [{"id": "j", "storage": "pbs-a", "all": 1}], {100}, None, ""
        )
        self.assertEqual(bare.notes_template, "{{guestname}}")
        own = [{"id": "j", "storage": "pbs-a", "all": 1, "notes-template": "{{guestname}} {{node}}"}]
        self.assertEqual(job_options.for_guest(100, "pbs-a", "daily", own, {100}, None, "").notes_template,
                         "{{guestname}} {{node}}")  # fmt: skip


class ExecutorTests(ExecutorTestCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'pve1', 100, %s, 'daily')",
                (self.cid, "app-server"),
            )
            conn.commit()
        self.conn = next(c for c in db.list_pbs_connections(self.cid) if c["id"] == self.conn_id)

    def guest(self) -> Guest:
        plan = GuestPlan(True, "pbs-a", "daily", 1, "", None, None)
        return Guest(cluster_id=self.cid, vmid=100, group="vm/100", node="pve1", plan=plan,
                     target=(*DS, "", "vm/100"), offsite=None, route_id=None, est_incremental_s=0, est_full_s=0,
                     bitmap_intact=True, attempts=0, needs_attention=False)  # fmt: skip

    def listing(self) -> None:
        """The hourly sync's listing of the datastore, as the app reads and stores it."""
        listed: dict = {}
        pbs.fetch_pbs_backups(dict(self.conn), set(), datastore=STORE, listing=listed)
        db.replace_pbs_snapshots(self.conn_id, listed)
        self.fake.calls.clear()

    def tick(self, mode: str = "active", stopped: bool = False) -> None:
        obs = self.obs(mode=mode, stopped=stopped)
        obs = replace(obs, state=replace(obs.state, guests=(self.guest(),)))
        self.act([], obs)

    def comment(self, at: datetime) -> str:
        return next(s for s in self.fake.datastores[STORE]["snapshots"] if s["backup-time"] == int(at.timestamp())).get(
            "comment", ""
        )

    def unnamed(self) -> list:
        return [r["backup_time"] for r in db.list_unnamed_snapshots([self.conn_id])]

    def test_a_snapshot_without_a_comment_is_named_once_and_a_named_one_is_left_alone(self) -> None:
        bare, named = NOW - timedelta(days=1), NOW - timedelta(days=2)
        self.fake.add_snapshot(STORE, "vm", "100", bare)
        self.fake.add_snapshot(STORE, "vm", "100", named, comment="old name")
        self.fake.add_snapshot(STORE, "vm", "555", bare)  # no guest's group
        self.listing()
        self.tick()
        self.assertEqual((self.comment(bare), self.comment(named)), ("app-server", "old name"))
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.unnamed(), [int(bare.timestamp())])  # only the group that is nobody's
        self.fake.calls.clear()
        self.tick()  # the stored listing knows the name: nothing is asked again
        self.assertEqual(self.fake.calls, [])
        self.listing()  # and the next real listing shows it
        self.assertEqual(self.unnamed(), [int(bare.timestamp())])

    def test_a_comment_written_since_the_listing_is_never_replaced(self) -> None:
        at = NOW - timedelta(days=1)
        self.fake.add_snapshot(STORE, "vm", "100", at)
        self.listing()
        self.fake.datastores[STORE]["snapshots"][0]["comment"] = "keep until 2030"
        self.tick()
        self.assertEqual((self.comment(at), self.writes()), ("keep until 2030", []))
        self.assertEqual(self.unnamed(), [])  # the listing learnt it

    def test_nothing_in_dry_run_under_a_stop_or_after_a_hand_back(self) -> None:
        at = NOW - timedelta(days=1)
        self.fake.add_snapshot(STORE, "vm", "100", at)
        self.listing()
        self.tick(mode="dry_run")
        self.tick(stopped=True)
        db.set_conductor_datastore(*DS, mode="dry_run")  # handed back after the observation
        self.tick()
        self.assertEqual((self.comment(at), self.fake.calls), ("", []))

    def test_a_snapshot_gone_since_the_listing_is_not_asked_every_minute(self) -> None:
        gone, there = NOW - timedelta(days=1), NOW - timedelta(days=2)
        self.fake.add_snapshot(STORE, "vm", "100", gone)
        self.fake.add_snapshot(STORE, "vm", "100", there)
        self.listing()
        self.fake.datastores[STORE]["snapshots"].pop(0)  # pruned since the listing
        self.tick()
        self.assertEqual(self.comment(there), "app-server")
        self.fake.calls.clear()
        self.tick()
        self.assertEqual(self.fake.calls, [])  # the gone one waits for a fresh listing
        self.assertIn(((*DS, "", "vm/100"), gone), executor._note_tried)


if __name__ == "__main__":
    unittest.main()
