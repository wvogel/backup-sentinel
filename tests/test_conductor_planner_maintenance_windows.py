"""The planner and a cluster's maintenance windows (pure): no backup (hourly ones included) and no pull of the
cluster's guests starts while a window holds; what runs is not aborted; datastore duties go on; another cluster is
not held. The simulator's nights respect an upcoming window: nothing is planned inside it, and afterwards due
guests start while the night window is open - else in the next night."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from conductor_factories import DS_A, DS_B, NOW, backup_task, cluster, ds, guest, kinds, route, snap, state, vsnap

from app.services.conductor import maintenance, planner
from app.services.conductor.maintenance import Span
from app.services.conductor.planner import plan
from app.services.conductor.simulator import World

H, M = 3600, 60
SAT = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)  # Saturday 18:30 Berlin: a backup day starts


def window(start: datetime, end: datetime, reason: str = "firmware") -> tuple[Span, ...]:
    return (Span(start, end, (reason,)),)


class Gate(unittest.TestCase):
    def test_no_backup_starts_in_a_window_and_another_cluster_is_not_held(self) -> None:
        held = replace(cluster(1), maintenance=window(NOW - timedelta(hours=1), NOW + timedelta(hours=1)))
        st = state([guest(101), guest(201, "pve-node-9", cluster_id=2)], clusters=(held, cluster(2)))
        self.assertEqual([a.cluster_id for a in kinds(plan(st), "start_backup")], [2])
        self.assertIsNotNone(planner.in_maintenance(held, NOW))

    def test_before_and_after_the_window_the_cluster_starts_again(self) -> None:
        for start, end in ((NOW + timedelta(minutes=1), NOW + timedelta(hours=1)),  # upcoming
                           (NOW - timedelta(hours=2), NOW)):  # over (the end is exclusive)  # fmt: skip
            c = replace(cluster(1), maintenance=window(start, end))
            self.assertEqual([a.group for a in kinds(plan(state([guest(101)], clusters=(c,))), "start_backup")],
                             ["vm/101"])  # fmt: skip

    def test_hourly_guests_are_held_too(self) -> None:
        g = replace(guest(101, cadence="hourly"), hourly_slot=NOW - timedelta(minutes=30))
        g = replace(g, plan=replace(g.plan, hourly_nightly=False))
        free = state([g], clusters=(replace(cluster(1), night_end=NOW - timedelta(hours=1)),))
        self.assertEqual([a.reason for a in kinds(plan(free), "start_backup")], ["due_hourly"])
        c = replace(
            cluster(1),
            night_end=NOW - timedelta(hours=1),
            maintenance=window(NOW - timedelta(hours=1), NOW + timedelta(hours=1)),
        )
        self.assertEqual(kinds(plan(state([g], clusters=(c,))), "start_backup"), [])

    def test_no_pull_of_its_guests_starts_on_an_active_or_dry_run_route(self) -> None:
        for mode in ("active", "dry_run"):
            g = guest(101, offsite=DS_B, route_id=1)
            snaps = {g.target: (vsnap(NOW - timedelta(hours=5)),)}
            base = dict(datastores=(ds(DS_A), ds(DS_B)), routes=(route(mode=mode),), snaps=snaps)
            self.assertTrue(
                kinds(plan(state([replace(g, plan=replace(g.plan, backup=False))], **base)), "start_sync"), mode
            )
            c = replace(cluster(1), maintenance=window(NOW - timedelta(hours=1), NOW + timedelta(hours=1)))
            st = state([replace(g, plan=replace(g.plan, backup=False))], clusters=(c,), **base)
            self.assertEqual(kinds(plan(st), "start_sync"), [], mode)

    def test_nothing_is_aborted_and_datastore_duties_go_on(self) -> None:
        c = replace(cluster(1), maintenance=window(NOW - timedelta(hours=1), NOW + timedelta(hours=1)))
        g = guest(101)
        st = state(
            [g, guest(102)],
            clusters=(c,),
            tasks=(backup_task(102),),  # a backup still running when the window began
            snaps={g.target: (snap(NOW - timedelta(days=1)),)},
        )
        actions = plan(st)
        self.assertEqual(kinds(actions, "abort"), [])
        self.assertEqual(kinds(actions, "start_backup"), [])
        self.assertTrue(kinds(actions, "start_verify"), "verify is not gated by a cluster's maintenance")


class Simulated(unittest.TestCase):
    """Whole nights in the simulator: the window gates by `state.now`, so the future is planned around it."""

    def world(self, night_end: str | None = "07:00") -> World:
        w = World(SAT)
        c = w.add_cluster(1)
        c.night_end = night_end
        w.add_node("pve-node-1")
        w.add_datastore(DS_A, last_gc_end=SAT - timedelta(days=1))
        for vmid in (101, 102, 103):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.seed()
        return w

    def starts(self, log):
        return [(t, a) for t, a in log if a.kind == "start_backup"]

    def test_nothing_is_planned_inside_an_upcoming_window_and_due_guests_start_after_it(self) -> None:
        w = self.world()
        start, end = SAT + timedelta(minutes=40), SAT + timedelta(hours=4)  # 19:10-22:30 Berlin
        w.clusters[1].maintenance = [(start, end, "switch swap")]
        log = w.run(SAT + timedelta(hours=12), step_s=60)
        times = [t for t, _a in self.starts(log)]
        self.assertTrue(times, "the night's backups happen")
        self.assertEqual([t for t in times if start <= t < end], [], "nothing starts inside the window")
        before = [t for t in times if t < start]
        after = [t for t in times if t >= end]
        self.assertTrue(after, "the guests still due start once the window is over (the night is open)")
        self.assertEqual(len(before) + len(after), 3)
        self.assertEqual(min(after), end, "right when it ends")

    def test_a_window_past_the_night_end_moves_the_backups_to_the_next_night(self) -> None:
        w = self.world()
        # Saturday 18:00 to Sunday 08:00 Berlin: the whole night window (18:30-07:00) is maintenance
        start, end = SAT - timedelta(minutes=30), SAT + timedelta(hours=13, minutes=30)
        w.clusters[1].maintenance = [(start, end, "datacenter move")]
        log = w.run(SAT + timedelta(days=1, hours=6), step_s=120)
        times = [t for t, _a in self.starts(log)]
        self.assertEqual([t for t in times if t < SAT + timedelta(days=1)], [], "nothing in the day after the window")
        self.assertEqual(len(times), 3)
        self.assertTrue(all(t >= SAT + timedelta(days=1) for t in times), "the next night's window")

    def test_a_running_backup_finishes_inside_the_window(self) -> None:
        w = self.world()
        for vmid in (101, 102, 103):
            w.guest(vmid).inc_s = 3 * H  # long: the first one still runs when the window begins
        start = SAT + timedelta(minutes=30)
        w.clusters[1].maintenance = [(start, start + timedelta(hours=2), "patch")]
        w.run(SAT + timedelta(hours=10), step_s=60)
        first = sorted((i for i in w.intervals() if i.kind == "backup"), key=lambda i: i.start)[0]
        self.assertLess(first.start, start)
        self.assertGreater(first.end, start)
        self.assertFalse(first.aborted, "maintenance aborts nothing")


class Helpers(unittest.TestCase):
    def test_merged_spans_reach_the_cluster_of_the_simulator(self) -> None:
        w = World(SAT)
        w.add_cluster(1)
        w.clusters[1].maintenance = [
            (SAT, SAT + timedelta(hours=1), "a"),
            (SAT + timedelta(minutes=30), SAT + timedelta(hours=2), "b"),
        ]
        (c,) = w.state().clusters
        self.assertEqual(
            [(s.start, s.end, s.reasons) for s in c.maintenance], [(SAT, SAT + timedelta(hours=2), ("a", "b"))]
        )
        self.assertEqual(maintenance.active(c.maintenance, SAT + timedelta(minutes=90)).reason, "a; b")


if __name__ == "__main__":
    unittest.main()
