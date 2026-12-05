"""Guests gone from PVE (v3.43.11): one rule from what the PVE sync stores, not planned, not counted as due,
listed apart on the Run tab; and the night's open and failed guests by name (gated: database tests truncate)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, ClusterPageCase
from test_cluster_tabs import panel

from app import db
from app.services.conductor import observer, timeline_view

HOST = "pbs-a.example.de"
NODES = [{"name": "node-a", "status": "online"}, {"name": "node-b", "status": "online"}]


def setUpModule() -> None:
    db.init_db()


class GoneGuestTest(ClusterPageCase):
    """Cluster `a`: guests 100-103 on node-a (100 daily, 101 weekly, 102 no backup), nodes node-a/node-b online."""

    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()
        observer.reset()
        self.now = datetime.now(UTC)

    # --- helpers ---

    def sql(self, query: str, *params) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(query, params)
            conn.commit()

    def missing(self, *vmids: int) -> None:
        self.sql(
            "UPDATE vms SET missing_since = %s WHERE cluster_id = %s AND vmid = ANY(%s)",
            self.now - timedelta(days=20), self.cid, list(vmids),
        )  # fmt: skip

    def gone(self) -> set[int]:
        return {g["vmid"] for g in db.list_cluster_guests(self.cid) if g["gone"]}

    def backup_event(self, vmid: int, at: datetime, *, size: int = 5 * 1024**3, location: str = "pbs:pbs-a/store-a"):
        self.sql(
            "INSERT INTO backup_events (vm_id, started_at, finished_at, size_bytes, status, source, storages, locations)"
            " VALUES (%s, %s, %s, %s, 'ok', 'pbs', %s, %s)",
            self.ids[vmid], at, at + timedelta(minutes=5), size, ["pbs-a"], [location],
        )  # fmt: skip

    def active(self) -> dict:
        db.set_conductor_cluster(self.cid, mode="active")
        db.set_conductor_datastore(HOST, "store-a", mode="active")  # (the box shows while something is on)
        return db.get_conductor_cluster(self.cid)

    def box(self) -> str:
        response = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN)
        self.assertEqual(response.status_code, 200)
        return response.text

    # --- the rule ---

    def test_gone_is_missing_at_the_last_pve_sync(self) -> None:
        self.assertEqual(self.gone(), set())
        self.missing(100)
        self.assertEqual(self.gone(), {100})

    def test_a_guest_on_an_offline_node_is_never_gone(self) -> None:
        self.missing(100)
        self.sql("UPDATE nodes SET status = 'offline' WHERE cluster_id = %s AND name = 'node-a'", self.cid)
        self.assertEqual(self.gone(), set())
        self.sql("UPDATE nodes SET status = 'unknown' WHERE cluster_id = %s AND name = 'node-a'", self.cid)
        self.assertEqual(self.gone(), set())
        # its node no longer in the cluster at all: the guest went with it
        self.sql("DELETE FROM nodes WHERE cluster_id = %s AND name = 'node-a'", self.cid)
        self.assertEqual(self.gone(), {100})

    def test_a_sync_that_listed_no_guest_makes_none_gone(self) -> None:
        self.missing(100, 101, 102, 103)
        self.assertEqual(self.gone(), set())

    def test_it_is_a_normal_guest_again_when_it_reappears(self) -> None:
        self.missing(100)
        vms = [
            {"node_name": "node-a", "vmid": v, "name": f"vm{v}", "backup_kind": "daily", "last_backup_at": None}
            for v in (100, 101, 102, 103)
        ]
        nodes = [{"name": "node-a", "status": "online"}, {"name": "node-b", "status": "online"}]
        db.sync_cluster_inventory(self.cid, nodes, [v for v in vms if v["vmid"] != 100])
        self.assertEqual(self.gone(), {100})
        db.sync_cluster_inventory(self.cid, nodes, vms)  # same vmid listed again
        self.assertEqual(self.gone(), set())

    # --- L4: a guest that goes missing is announced; an incomplete inventory is not taken for gone ---

    def inventory(self, vmids) -> list[dict]:
        return [{"node_name": "node-a", "vmid": v, "name": f"vm{v}", "backup_kind": "daily", "last_backup_at": None}
                for v in vmids]  # fmt: skip

    def add_guests(self, vmids) -> None:
        for v in vmids:
            self.sql("INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', %s, %s,"
                     " 'daily')", self.cid, v, f"vm{v}")  # fmt: skip

    def test_a_guest_that_goes_missing_is_announced_once(self) -> None:
        from app.services import notifications
        from app.web import sync

        sent = []
        with mock.patch.object(notifications, "send_gotify", lambda **kw: sent.append(kw["notification_type"])), \
                mock.patch.object(notifications, "_should_send", side_effect=lambda key, ttl=0, _seen=set():
                                  key not in _seen and not _seen.add(key)):  # fmt: skip
            change = db.sync_cluster_inventory(self.cid, NODES, self.inventory((101, 102, 103)))
            self.assertEqual(change.unconfirmed, ())
            self.assertEqual(change.confirmed, (self.ids[100],))
            sync._announce_missing({"name": "a"}, change)
            sync._announce_missing({"name": "a"}, change)  # the same absence: once
            again = db.sync_cluster_inventory(self.cid, NODES, self.inventory((101, 102, 103)))
            self.assertEqual(again.confirmed, ())  # missing already: nothing new
        self.assertEqual(sent, ["guest_gone"])
        self.assertEqual(self.gone(), {100})

    def test_many_missing_at_once_are_not_gone_until_the_next_sync_confirms_it(self) -> None:
        """More than 3 AND more than 20 % in one sync (a narrowed token ACL, a pool the token cannot see)."""
        from app.services import notifications
        from app.web import sync

        self.add_guests(range(104, 116))  # 16 guests
        everyone = [*range(100, 116)]
        db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone))
        partial = [v for v in everyone if v not in (100, 101, 103, 104, 105)]  # 5 of 16 missing
        sent = []
        with mock.patch.object(notifications, "send_gotify", lambda **kw: sent.append(kw["notification_type"])), \
                mock.patch.object(notifications, "_should_send", return_value=True):  # fmt: skip
            change = db.sync_cluster_inventory(self.cid, NODES, self.inventory(partial))
            sync._announce_missing({"name": "a"}, change)
            self.assertEqual(len(change.unconfirmed), 5)
            self.assertEqual(self.gone(), set())  # planner, summary, emergency and monitoring keep them
            self.assertEqual(sent, ["inventory_incomplete"])
            sent.clear()
            confirm = db.sync_cluster_inventory(self.cid, NODES, self.inventory(partial))
            sync._announce_missing({"name": "a"}, confirm)
        self.assertEqual(self.gone(), {100, 101, 103, 104, 105})
        self.assertEqual(sent, ["guest_gone"] * 5)

    def test_a_few_missing_in_a_big_cluster_are_gone_at_once(self) -> None:
        self.add_guests(range(104, 130))
        everyone = [*range(100, 130)]
        db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone))
        change = db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone[5:]))  # 5 of 30: < 20 %
        self.assertEqual((len(change.confirmed), change.unconfirmed), (5, ()))
        self.assertEqual(self.gone(), set(everyone[:5]))

    def test_an_unconfirmed_guest_that_reappears_is_normal_again(self) -> None:
        self.add_guests(range(104, 112))
        everyone = [*range(100, 112)]
        db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone))
        db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone[4:]))  # 4 of 12 > 20 %, > 3
        db.sync_cluster_inventory(self.cid, NODES, self.inventory(everyone))
        self.assertEqual(self.gone(), set())
        rows = {g["vmid"]: g for g in db.list_cluster_guests(self.cid)}
        self.assertTrue(all(r["missing_since"] is None for r in rows.values()))

    def test_the_monitoring_follows_the_same_rule(self) -> None:
        self.backup_event(100, self.now - timedelta(days=21))
        self.missing(100)
        row = next(r for r in db.vm_governance_rows(self.cid) if r["vmid"] == 100)
        self.assertTrue(row["vm_gone"])
        self.assertEqual(row["backup_severity"], "ok")  # no "backup too old"
        self.sql("UPDATE nodes SET status = 'offline' WHERE cluster_id = %s AND name = 'node-a'", self.cid)
        row = next(r for r in db.vm_governance_rows(self.cid) if r["vmid"] == 100)
        self.assertFalse(row["vm_gone"])  # its node is offline: not gone, its old backup is a problem
        self.assertEqual(row["backup_severity"], "critical")

    # --- the conductor ---

    def test_the_observer_marks_it_and_the_planner_does_not_plan_it(self) -> None:
        from app.services.conductor import planner
        from app.services.conductor.model import State

        settings = {**self.active(), "start_time": "00:00", "night_end": None, "weekly_day": 0}
        read = observer._ClusterRead({}, {"node-a", "node-b"}, None)
        cluster_row = next(c for c in db.list_clusters() if c["id"] == self.cid)

        def planned() -> tuple[dict, set[int]]:
            with mock.patch.object(observer, "_read_cluster", return_value=read):
                part = observer._observe_cluster(cluster_row, settings, timeline_view.ZoneInfo("UTC"), self.now, {}, {})
            state = State(now=self.now, clusters=(part.cluster,), nodes=tuple(part.nodes), guests=tuple(part.guests))
            return {g.vmid: g for g in part.guests}, {
                g.vmid for g in planner._backup_candidates(planner._Ctx.build(state))
            }

        guests, candidates = planned()
        self.assertFalse(guests[100].gone)
        self.assertIn(100, candidates)
        self.missing(100)
        guests, candidates = planned()
        self.assertTrue(guests[100].gone)
        self.assertFalse(guests[103].gone)
        self.assertNotIn(100, candidates)
        self.assertIn(100, guests)  # still observed: its groups keep their retention

    def test_the_night_does_not_count_it(self) -> None:
        settings = self.active()
        before = timeline_view.load_night(self.cid, settings, self.now)
        self.missing(100)
        after = timeline_view.load_night(self.cid, settings, self.now)
        self.assertEqual(after["due"], before["due"] - 1)
        self.assertEqual(after["open"], before["open"] - 1)
        detail = timeline_view.load_night_detail(self.cid, settings, self.now)
        self.assertNotIn(100, {g["vmid"] for g in detail["open"]})
        self.assertNotIn("gone", detail)  # L8: the box of its own reads it (`gone_box`), not every poll
        self.assertEqual([g["vmid"] for g in timeline_view.gone_box(self.cid)], [100])

    def test_an_ok_backup_by_anyone_since_the_night_began_counts_as_backed_up(self) -> None:
        """L8: an emergency job, a PVE job or a manual run - `backup_events` (database only)."""
        settings = self.active()
        night = timeline_view.load_night_detail(self.cid, settings, self.now)
        self.assertIn(100, {g["vmid"] for g in night["open"]})
        self.backup_event(100, min(night["day_start"] + timedelta(minutes=1), self.now))
        after = timeline_view.load_night_detail(self.cid, settings, self.now)
        self.assertNotIn(100, {g["vmid"] for g in after["open"]})
        self.assertEqual(after["counts"]["done"], night["counts"]["done"] + 1)
        self.backup_event(103, night["day_start"] - timedelta(hours=1))  # before the night: not tonight's
        self.assertIn(103, {g["vmid"] for g in timeline_view.load_night_detail(self.cid, settings, self.now)["open"]})

    # --- L9: readiness, the takeover and the proposal leave a gone guest out ---

    def test_readiness_takeover_and_proposal_ignore_a_gone_guest(self) -> None:
        from app.services.conductor import cluster_takeover, proposal_store, readiness_backup

        self.assertIn(103, [v for v, _n in readiness_backup.undecided(self.cid)])  # two jobs, two storages
        self.missing(103)
        self.assertNotIn(103, [v for v, _n in readiness_backup.undecided(self.cid)])
        vm_rows, plans, _places = cluster_takeover._plans(self.cid)
        self.assertNotIn(103, {r["vmid"] for r in vm_rows} | set(plans))
        before = db.list_guest_conductor(self.cid).get(103)
        proposal_store.apply(self.cid)
        self.assertEqual(db.list_guest_conductor(self.cid).get(103), before)

    # --- the Run tab ---

    def test_the_open_and_failed_guests_are_named_with_their_reason(self) -> None:
        settings = self.active()
        # 23:00 local of the last evening: inside a backup night whatever the time of day the test runs at
        local = self.now.astimezone(ZoneInfo("Europe/Berlin")).replace(hour=23, minute=0, second=0, microsecond=0)
        at = (local if local <= self.now else local - timedelta(days=1)).astimezone(UTC)
        night = timeline_view.load_night_detail(self.cid, settings, at)
        if timeline_view.load_night_detail(self.cid, settings, self.now)["day_start"] != night["day_start"]:
            at = self.now  # the evening before 23:00: a new backup day has begun, the box shows this one
            night = timeline_view.load_night_detail(self.cid, settings, at)
        start = max(night["day_start"], at - timedelta(minutes=5))
        # vm100: held by the executor (node busy); vm103: its own backup failed
        db.insert_conductor_decisions(
            [
                {
                    "decided_at": start, "cluster_id": self.cid, "pbs_host": HOST, "store": "store-a", "ns": "",
                    "grp": "vm/100", "node": "node-a", "kind": "start_backup", "reason": "node_busy",
                    "virtual_start": start, "virtual_end": start, "mode": "active", "upid": "", "route_id": None,
                    "aborted_at": None, "ended": True, "src_host": "", "src_store": "", "src_ns": "",
                }
            ]
        )  # fmt: skip
        task = db.record_own_backup(cluster_id=self.cid, node="node-a", vmid=103, pbs_host=HOST, store="store-a",
                                    ns="", grp="vm/103", upid="UPID:node-a:f", started_at=start)  # fmt: skip
        db.finish_own_task(task, ended_at=start + timedelta(minutes=3), ok=False, detail="job errors: disk full")
        night = timeline_view.load_night_detail(self.cid, settings, at)
        opened = {g["vmid"]: g["reason"] for g in night["open"]}
        failed = {g["vmid"]: g["reason"] for g in night["failed"]}
        self.assertIn("A vzdump already runs on the node", opened[100])
        self.assertIn("disk full", failed[103])
        box = self.box()
        self.assertIn("Open: vm100 (100) – A vzdump already runs on the node", box)
        self.assertIn("Failed: vm103 (103) – ", box)
        self.assertIn("disk full", box)

    def test_an_open_guest_on_an_offline_node_says_so(self) -> None:
        settings = self.active()
        self.sql("UPDATE nodes SET status = 'offline' WHERE cluster_id = %s AND name = 'node-a'", self.cid)
        night = timeline_view.load_night_detail(self.cid, settings, self.now)
        opened = {g["vmid"]: g["reason"] for g in night["open"]}
        self.assertIn(100, opened)
        self.assertIn("offline", opened[100])

    def test_no_cap_on_the_open_guests(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            for vmid in range(200, 260):
                cur.execute(
                    "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-b', %s, %s, 'daily')",
                    (self.cid, vmid, f"guest-{vmid}"),
                )
            conn.commit()
        self.active()
        box = self.box()
        for vmid in range(200, 260):
            self.assertIn(f"guest-{vmid} ({vmid})", box)

    def test_the_gone_guests_have_their_own_fieldset(self) -> None:
        last = self.now - timedelta(days=21)
        self.backup_event(100, last - timedelta(days=1))
        self.backup_event(100, last)
        self.missing(100)
        self.active()
        run = panel(self.page(ADMIN), "run-ops")
        self.assertIn('<fieldset class="dash-section rt-gone" id="gone-guests">', run)
        self.assertIn("<legend>No longer in PVE</legend>", run)
        part = run[run.index('id="gone-guests"') :]
        part = part[: part.index("</fieldset>")]
        self.assertIn("vm100 (100)", part)
        self.assertIn(
            last.astimezone(timeline_view.ZoneInfo(timeline_view.DEFAULT_TIMEZONE)).strftime("%d.%m.%Y"), part
        )
        self.assertIn("pbs-a | store-a", part)
        self.assertIn("2 snapshots", part)
        self.assertIn("never deletes them", part)
        self.assertIn("remove the backup group in PBS by hand", part)
        self.assertIn("prune no longer shrinks", part)
        box = self.box()
        self.assertNotIn("No longer in PVE", box)  # its own box on the tab "Bereitschaft", not inside the timeline
        night_line = box[box.index('class="rt-night"') :]
        self.assertNotIn("vm100 (100)", night_line[: night_line.index("</p>")])

    def test_one_snapshot_is_singular(self) -> None:
        """L3: "1 snapshot", "N snapshots" (de: "1 Snapshot" / "N Snapshots")."""
        from app.i18n import set_language

        self.backup_event(100, self.now - timedelta(days=21))
        self.missing(100)
        (gone,) = timeline_view.load_gone(db.list_cluster_guests(self.cid))
        self.assertIn("pbs-a | store-a: 1 snapshot", " ".join(gone["where"]))
        set_language("de")
        self.addCleanup(set_language, "en")
        (gone,) = timeline_view.load_gone(db.list_cluster_guests(self.cid))
        self.assertIn("pbs-a | store-a: 1 Snapshot", " ".join(gone["where"]))

    def test_each_tab_shows_the_most_important_boxes_first(self) -> None:
        """Active cluster. Ablauf: the switches, the timeline; Einstellungen: the settings; Betrieb: active
        operation, readiness, PVE prunes itself, gone guests, the emergency jobs."""
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )  # PVE prunes by itself: its box
        self.backup_event(100, self.now - timedelta(days=21))
        self.missing(100)
        self.active()
        html = self.page(ADMIN)
        for key, order in (
            ("run", ['class="sw-row', 'id="dryrun"']),
            ("run-settings", ['id="conductor"']),
            ("run-ops", ['id="cluster-active"', "jobs-box", 'id="pve-prune"', 'id="gone-guests"', 'id="readiness"']),
        ):
            tab = panel(html, key)
            positions = [tab.index(marker) for marker in order]
            self.assertEqual(positions, sorted(positions), key)
        tabs = [html.index(f'id="panel-{key}"') for key in ("run", "run-settings", "run-ops")]
        self.assertEqual(tabs, sorted(tabs))
        self.assertNotIn('id="panel-run-readiness"', html)  # active: no tabs of their own
        self.assertNotIn('id="panel-run-jobs"', html)


if __name__ == "__main__":
    unittest.main()
