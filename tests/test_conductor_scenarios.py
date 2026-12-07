"""Whole nights and weeks in the simulated world (spec "Behaviour").

Each scenario runs `World.run` and checks the invariants over the whole run
plus its own point. Neutral names only.
"""

import importlib
import random
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from app.services.conductor import planner as planner_module
from app.services.conductor.model import Action
from app.services.conductor.simulator import World

SAT = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)  # Saturday 18:30 Berlin: a backup day starts
SUN_MORNING = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)  # Sunday 07:00 Berlin
FRI = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)  # Friday 18:00 Berlin: route cycle and weekend window
MON_0700 = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
MON_1830 = datetime(2026, 11, 30, 17, 30, tzinfo=UTC)
TUE_0700 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
TUE_1830 = datetime(2026, 12, 1, 17, 30, tzinfo=UTC)
WED_0700 = datetime(2026, 12, 2, 6, 0, tzinfo=UTC)
DS_A = ("pbs-a", "store-a")
DS_S = ("pbs-a", "store-slow")
DS_OFF = ("pbs-b", "store-off")
H = 3600
M = 60


# --- invariants ---


def _end(world, i):
    return i.end or world.now


def _at(world, intervals, when, pred):
    return [i for i in intervals if pred(i) and i.start <= when < _end(world, i)]


def _overlap_s(world, a, b):
    return (min(_end(world, a), _end(world, b)) - max(a.start, b.start)).total_seconds()


def assert_invariants(world, *, coverage=True, exempt=()):
    iv = world.intervals()
    step = timedelta(seconds=world.step_s)
    problems = [f"rejected by the simulated API: {r}" for r in world.rejected]

    for b in (i for i in iv if i.kind == "backup" and i.ours):
        slots = 2  # a slow datastore takes two as well (operator decision 2026-11-29)
        on_ds = _at(world, iv, b.start, lambda i, b=b: i.kind == "backup" and i.ds == b.ds)
        if len(on_ds) > slots:
            problems.append(f"{len(on_ds)} backups on {b.ds} at {b.start}")
        on_node = _at(
            world,
            iv,
            b.start,
            lambda i, b=b: (
                i is not b and i.kind == "backup" and i.node == b.node and (i.cluster_id in (None, b.cluster_id))
            ),
        )
        if on_node:
            problems.append(f"two backups on {b.node} at {b.start}")
        if b.aborted_by == "planner":
            problems.append(f"backup {b.group} aborted by the planner")

    for g in (i for i in iv if i.kind == "gc"):
        if g.aborted:
            problems.append(f"GC on {g.ds} aborted ({g.aborted_by})")
        for v in iv:
            if v.kind == "verify" and v.ds == g.ds and (v.ours or g.ours) and _overlap_s(world, g, v) > 0:
                problems.append(f"GC and verify together on {g.ds} at {max(g.start, v.start)}")
        for t, key in world.prunes:
            if (key[0], key[1]) == g.ds and g.start <= t < _end(world, g):
                problems.append(f"prune of {key} at {t} during GC")

    for s in (i for i in iv if i.kind == "sync" and i.ours):
        open_, wend = world.window(s.route_id, s.start)
        if not open_:
            problems.append(f"pull {s.group} started outside its window at {s.start}")
        elif _end(world, s) > wend + step:
            problems.append(f"pull {s.group} ran until {_end(world, s)}, window ended {wend}")
        for direction, host in (("into", s.ds[0]), ("out of", s.src[0])):
            limit = world.pulls_per_direction.get(host, 1)
            lines = _at(
                world,
                iv,
                s.start,
                lambda i, d=direction, h=host: (
                    i.kind == "sync" and ((i.ds[0] if d == "into" else (i.src or ("",))[0]) == h)
                ),
            )
            if len(lines) > limit:
                problems.append(f"{len(lines)} pulls {direction} {host} at {s.start}")

    by_group = {}
    for i in iv:
        if i.group is not None:
            by_group.setdefault((i.kind, i.group), []).append(i)
    for (kind, group), items in by_group.items():
        items.sort(key=lambda i: i.start)
        for a, b in pairwise(items):
            if b.start < _end(world, a):
                problems.append(f"two {kind} tasks for {group} at {b.start}")

    # A1: no verify STARTS while the group is written (a backup may start
    # beside a running verify of its group: the new snapshot is separate).
    for v in (i for i in iv if i.kind == "verify" and i.ours):
        for w_ in iv:
            if w_.kind in ("backup", "sync") and w_.group == v.group and w_.start <= v.start < _end(world, w_):
                problems.append(f"verify of {v.group} started at {v.start} while a {w_.kind} writes it")

    # No prune stamp for a group while one of our backups, pulls into it or verifies of it runs.
    for t, key in world.prunes:
        for i in iv:
            if i.ours and i.kind in ("backup", "sync", "verify") and i.group == key and i.start <= t < _end(world, i):
                problems.append(f"prune of {key} at {t} during our {i.kind}")

    # Beside a verify a slow datastore takes one backup writer (a verify is never aborted for a backup).
    for v in (i for i in iv if i.kind == "verify" and world.datastores[i.ds].slow):
        beside = [
            b for b in iv if b.kind == "backup" and b.ds == v.ds and _overlap_s(world, v, b) > step.total_seconds()
        ]
        for a, b in pairwise(sorted(beside, key=lambda i: i.start)):
            if b.start < _end(world, a) and b.start >= v.start and _overlap_s(world, a, b) > step.total_seconds():
                problems.append(f"two backups ({a.group}, {b.group}) beside verify {v.group} on slow {v.ds}")

    for t, a in world.log:
        if a.kind == "prune" and not a.keep:
            problems.append(f"prune of {a.group} at {t} without a retention")
        elif a.kind == "prune" and a.keep != world.retention_of((*a.ds, a.ns, a.group)):
            problems.append(f"prune of {a.group} at {t} with {a.keep}, not its retention")
        if a.kind == "start_verify" and a.ignore_verified and a.ns in world.pull_namespaces(a.ds):
            problems.append(f"verify of {a.group} on pull namespace {a.ds}/{a.ns} at {t} relies on ignore-verified")

    problems += held_starts(world)
    problems += repeated_backups(world)
    if coverage:
        problems += missing_backups(world, exempt=exempt)
    assert not problems, "\n".join(problems[:20])


def held_starts(world):
    """Starts (and prune stamps) that an operator switch or maintenance forbade."""
    out = []
    for t, a in world.log:
        if a.kind == "abort":
            continue
        if a.kind in ("start_backup", "start_sync"):
            for kind in ("pause", "stop"):
                for target in (a.cluster_id, None):
                    if world.held(kind, target, t):
                        out.append(f"{a.kind} {a.group} at {t} under {kind} of {target or 'all'}")
        else:  # datastore duties: only the global switch holds them
            for kind in ("pause", "stop"):
                if world.held(kind, None, t):
                    out.append(f"{a.kind} {a.group} on {a.ds} at {t} under global {kind}")
        for host in {a.ds[0], *([a.src[0]] if a.src else [])}:
            if world.held("pbs", host, t):
                out.append(f"{a.kind} {a.group} at {t} on {host} in maintenance")
        if a.kind == "start_backup" and world.held("node", (a.cluster_id, a.node), t):
            out.append(f"backup {a.group} started at {t} on {a.node} in maintenance")
    return out


def repeated_backups(world):
    """A daily guest is backed up at most once per backup day, a weekly one at
    most once per backup week (successful backups, counted by their end)."""
    out = []
    for g in world.guests.values():
        begin = world.week_start if g.cadence == "weekly" else world.day_start
        ends = [
            i.end
            for i in world.history
            if i.kind == "backup" and i.group == g.target and not i.failed and not i.aborted
        ]
        seen = {}
        for e in ends:
            day = begin(g.cluster_id, e)
            seen[day] = seen.get(day, 0) + 1
        out += [
            f"vm/{g.vmid} backed up {n} times in the backup {g.cadence} period {d}" for d, n in seen.items() if n > 1
        ]
    return out


def backup_days(world, cluster_id, start, until, weekly=False):
    """The backup days (or weeks) that began at/after `start` and ended by `until`."""
    begin = world.week_start if weekly else world.day_start
    span = timedelta(days=7, hours=1) if weekly else timedelta(hours=25)
    d = begin(cluster_id, start)
    if d < start:
        d = begin(cluster_id, d + span)
    out = []
    while True:
        nxt = begin(cluster_id, d + span)
        if nxt > until:
            return out
        out.append((d, nxt))
        d = nxt


def missing_backups(world, *, exempt=()):
    out = []
    for g in world.guests.values():
        if not g.backup or g.vmid in exempt:
            continue
        snaps = world.snaps.get(g.target, ())
        for d, nxt in backup_days(world, g.cluster_id, world.run_started, world.now, g.cadence == "weekly"):
            if not any(s.ended is not None and d <= s.ended < nxt for s in snaps):
                out.append(f"vm/{g.vmid} has no backup that ended in the backup day {d}")
    return out


def starts(log, kind="start_backup", group=None):
    return [(t, a) for t, a in log if a.kind == kind and (group is None or a.group == group)]


def intervals(world, kind, group=None, ours=None):
    return sorted(
        (
            i
            for i in world.intervals()
            if i.kind == kind
            and (group is None or (i.group and i.group[3] == group))
            and (ours is None or i.ours == ours)
        ),
        key=lambda i: i.start,
    )


def world_at(now, nodes=("pve-node-1",), *, last_gc_days=1, **ds_kw):
    w = World(now)
    w.add_cluster(1)
    for n in nodes:
        w.add_node(n)
    w.add_datastore(DS_A, last_gc_end=now - timedelta(days=last_gc_days), **ds_kw)
    return w


class Scenarios(unittest.TestCase):
    def test_ordinary_night_three_nodes(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2", "pve-node-3"))
        w.add_datastore(DS_S, slow=True, last_gc_end=SAT - timedelta(days=1))
        sizes = {
            ("pve-node-1", DS_A): [(101, 20), (102, 40), (103, 120)],
            ("pve-node-1", DS_S): [(104, 30)],
            ("pve-node-2", DS_A): [(201, 10), (202, 60), (203, 180)],
            ("pve-node-2", DS_S): [(204, 45)],
            ("pve-node-3", DS_A): [(301, 15), (302, 90)],
            ("pve-node-3", DS_S): [(303, 25), (304, 240)],
        }
        for (n, ds), guests in sizes.items():
            for vmid, minutes in guests:
                w.add_guest(vmid, n, ds, inc_s=minutes * M, full_s=minutes * M * 5)
        w.seed()
        w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        backups = intervals(w, "backup")
        self.assertEqual(len(backups), 12)
        self.assertTrue(all(b.end <= SUN_MORNING for b in backups), "all done before morning")
        # Globally sorted per datastore: a bigger guest never took a slot while
        # a smaller due guest of the same datastore had an idle node.
        for b in backups:
            for a in backups:
                if a.ds != b.ds or a.start <= b.start:
                    continue
                ga, gb = w.guest(int(a.group[3][3:])), w.guest(int(b.group[3][3:]))
                if ga.inc_s >= gb.inc_s:
                    continue
                node_busy = [i for i in backups if i is not b and i.node == ga.node and i.start <= b.start < i.end]
                self.assertTrue(node_busy, f"{b.group} started before smaller {a.group} whose node was idle")

    def test_one_guest_takes_26_hours(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        for vmid in (101, 102, 103, 104):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.add_guest(900, "pve-node-2", DS_A, inc_s=26 * H, full_s=30 * H)
        w.seed()
        w.run(SAT + timedelta(days=4), step_s=300)
        assert_invariants(w, exempt={900})

        long = intervals(w, "backup", "vm/900")
        self.assertEqual(len(long), 2)
        for prev, nxt in pairwise(long):
            counted_day = w.day_start(1, prev.end)
            self.assertGreaterEqual(nxt.start, w.day_start(1, counted_day + timedelta(hours=25)), "not back-to-back")
        for vmid in (101, 102, 103, 104):
            self.assertEqual(len(intervals(w, "backup", f"vm/{vmid}")), 4)

    def test_node_goes_offline_midnight_and_guest_migrates(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2", "pve-node-3"))
        for vmid in range(101, 106):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=90 * M, full_s=5 * H)
        for vmid in range(201, 206):
            w.add_guest(vmid, "pve-node-2", DS_A, inc_s=90 * M, full_s=5 * H)
        w.add_guest(301, "pve-node-3", DS_A, inc_s=2 * H, full_s=6 * H)
        w.add_guest(302, "pve-node-3", DS_A, inc_s=3 * H, full_s=8 * H)
        w.add_guest(303, "pve-node-3", DS_A, inc_s=4 * H, full_s=9 * H)
        w.seed()
        midnight = datetime(2026, 11, 28, 23, 0, tzinfo=UTC)  # 00:00 Berlin
        w.at(midnight, lambda w: w.migrate(302, "pve-node-1"))
        w.at(midnight, lambda w: w.node_offline("pve-node-3"))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w, exempt={301, 303})

        moved = intervals(w, "backup", "vm/302")
        self.assertEqual([(i.node, (i.end - i.start).total_seconds()) for i in moved], [("pve-node-1", 3 * H)])
        self.assertEqual(intervals(w, "backup", "vm/301") + intervals(w, "backup", "vm/303"), [])
        self.assertEqual([a for t, a in log if a.node == "pve-node-3"], [])

    def test_restart_every_cycle_gives_same_log(self):
        def build():
            w = world_at(SAT, ("pve-node-1", "pve-node-2", "pve-node-3"), last_gc_days=8)
            w.add_datastore(DS_OFF, last_gc_end=SAT)
            w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
            for vmid, node, inc in ((101, "pve-node-1", 20), (102, "pve-node-1", 50), (201, "pve-node-2", 30)):
                w.add_guest(vmid, node, DS_A, inc_s=inc * M, full_s=4 * H, route=1, sync_s=2 * H)
            w.add_guest(202, "pve-node-2", DS_A, inc_s=2 * H, full_s=5 * H, jitter=0.3)
            w.add_guest(301, "pve-node-3", DS_A, inc_s=5 * M, full_s=H)  # fails, retried minutes later
            w.seed()
            w.fail_next("backup", 102)
            w.fail_next("backup", 301)
            w.fail_next("sync", 201)
            w.at(SAT + timedelta(hours=1), lambda w: w.restart_guest(202))
            w.at(
                SAT + timedelta(hours=2),
                lambda w: w.foreign_task("backup", DS_A, H, vmid=900, node="pve-node-9", cluster_id=2),
            )
            return w

        until = SAT + timedelta(days=1)
        plain = build()
        log = plain.run(until, step_s=300)
        self.assertGreater(len(log), 15)
        for every in (1, 7):
            with self.subTest(restart_every=every):
                reloads = []

                def reload():
                    reloads.append(1)
                    return importlib.reload(planner_module).plan  # a fresh process: module state is gone

                restarted = build()
                self.assertEqual(restarted.run(until, step_s=300, restart_every=every, on_restart=reload), log)
                self.assertEqual(plain.history, restarted.history)
                self.assertEqual(len(reloads), -(-288 // every))
                assert_invariants(restarted)

    def test_weekend_sync_runs_out_of_window_and_resumes_monday_night(self):
        w = world_at(FRI, ("pve-node-1", "pve-node-2"))
        w.add_datastore(DS_OFF, last_gc_end=FRI, keep=4)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        for i, vmid in enumerate((101, 102, 103, 201, 202)):
            node = "pve-node-1" if vmid < 200 else "pve-node-2"
            w.add_guest(vmid, node, DS_A, inc_s=(20 + i) * M, full_s=3 * H, route=1, sync_s=10 * H)
        # Its estimate (from the last pull) is too low: it runs out of the weekend.
        w.add_guest(203, "pve-node-2", DS_A, inc_s=30 * M, full_s=3 * H, route=1, sync_s=12 * H, est_sync_s=630 * M)
        # Never gets the line on the weekend; Monday night only 30 min are left after vm/203.
        w.add_guest(204, "pve-node-2", DS_A, inc_s=30 * M, full_s=3 * H, route=1, sync_s=11 * H)
        w.seed()
        log = w.run(WED_0700 + timedelta(minutes=30), step_s=300)
        assert_invariants(w)

        aborts = [(t, a.group, a.reason) for t, a in log if a.kind == "abort"]
        self.assertEqual(aborts, [(MON_0700, "vm/203", "window_end")])
        pulls = intervals(w, "sync", ours=True)
        for morning, evening in ((MON_0700, MON_1830), (TUE_0700, TUE_1830)):
            day = [s for s in pulls if s.start < evening and s.end > morning]
            self.assertTrue(all(s.end <= morning for s in day), "nothing syncs during the working day")
        resumed = [s for s in intervals(w, "sync", "vm/203") if not s.aborted]
        self.assertEqual(len(resumed), 1)
        self.assertGreaterEqual(resumed[0].start, MON_1830)
        self.assertLessEqual(resumed[0].end, TUE_0700)
        overflow = intervals(w, "sync", "vm/204")
        self.assertEqual(len(overflow), 1, "a pull that will not fit the rest of the night is not started")
        self.assertGreaterEqual(overflow[0].start, TUE_1830)
        for g in w.guests.values():
            self.assertGreaterEqual(w.last_sync[g.offsite], FRI, f"vm/{g.vmid} has its copy for the cycle")
            self.assertTrue(w.snaps[g.offsite], f"vm/{g.vmid} copy exists")

    def test_emergency_job_tasks_appear(self):
        w = world_at(SAT - timedelta(minutes=30), ("pve-node-1", "pve-node-2", "pve-node-3"))
        for vmid, node, minutes in (
            (101, "pve-node-1", 30),
            (102, "pve-node-1", 30),
            (103, "pve-node-1", 180),
            (201, "pve-node-2", 30),
            (202, "pve-node-2", 30),
            (203, "pve-node-2", 180),
            (301, "pve-node-3", 30),
            (302, "pve-node-3", 180),
        ):
            w.add_guest(vmid, node, DS_A, inc_s=minutes * M, full_s=6 * H)
        w.seed()
        # Before the backup day begins, an emergency job seen only on the PBS starts vm/103.
        w.foreign_task("backup", DS_A, 8 * H, vmid=103)
        t30 = SAT + timedelta(minutes=30)

        def emergency(w):
            # The cluster's emergency job backs up vm/302; another cluster's job writes too.
            w.foreign_task("backup", DS_A, 3 * H, vmid=302, node="pve-node-3", cluster_id=1)
            w.foreign_task("backup", DS_A, 2 * H, vmid=900, node="pve-node-9", cluster_id=2)

        w.at(t30, emergency)
        # vm/203's emergency backup, seen only on the PBS (no node: PVE not observed).
        w.at(SAT + timedelta(minutes=160), lambda w: w.foreign_task("backup", DS_A, 2 * H, vmid=203))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        self.assertEqual(starts(log, group="vm/302"), [], "the emergency job's snapshot counts")
        self.assertEqual(starts(log, group="vm/203"), [], "no second backup beside a running one")
        self.assertEqual(starts(log, group="vm/103"), [], "not even when it began the day before")
        self.assertFalse([t for t, a in starts(log) if t30 <= t < t30 + 2 * timedelta(hours=1)], "slots occupied")
        node3 = [i for i in intervals(w, "backup", ours=True) if i.node == "pve-node-3"]
        self.assertTrue(node3 and all(i.start >= t30 + timedelta(hours=3) for i in node3), "node busy")
        self.assertTrue(all(i.end <= SUN_MORNING for i in intervals(w, "backup")))

    def test_pbs_maintenance_two_hours_then_continue(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2", "pve-node-3"))
        w.add_datastore(DS_OFF, last_gc_end=SAT)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        for n, node in enumerate(("pve-node-1", "pve-node-2", "pve-node-3")):
            for k in range(3):
                route = 1 if n < 2 and k < 2 else None  # four pulls of 40 minutes queue on the line
                w.add_guest(101 + n * 100 + k, node, DS_A, inc_s=H, full_s=4 * H, route=route, sync_s=40 * M)
        w.seed()
        begin = SAT + timedelta(minutes=90)
        w.at(begin, lambda w: w.pbs_maintenance_on("pbs-a", hours=2))
        w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        on_pbs = [i for i in w.intervals() if i.ds[0] == "pbs-a" or (i.src and i.src[0] == "pbs-a")]
        during = [i for i in on_pbs if begin <= i.start < begin + timedelta(hours=2)]
        self.assertEqual(during, [], "nothing new starts on that PBS")
        running = [i for i in on_pbs if i.start < begin < i.end]
        self.assertTrue(running and not any(i.aborted for i in running), "running tasks finish")
        self.assertTrue([i for i in on_pbs if i.kind == "backup" and i.start >= begin + timedelta(hours=2)])
        self.assertTrue(all(i.end <= SUN_MORNING for i in intervals(w, "backup")))

    def test_slow_store_one_slot_week(self):
        w = World(FRI)
        w.add_cluster(1)
        w.add_node("pve-node-1")
        w.add_node("pve-node-2")
        w.add_datastore(
            DS_S, slow=True, gc_s=6 * H, verify_snap_s=90 * M, last_gc_end=FRI - timedelta(days=6, hours=12)
        )
        w.add_datastore(DS_OFF, last_gc_end=FRI, keep=4)
        w.add_route(1, (*DS_S, ""), (*DS_OFF, ""))
        w.add_guest(101, "pve-node-1", DS_S, inc_s=H, full_s=4 * H, route=1, sync_s=2 * H)
        w.add_guest(102, "pve-node-1", DS_S, inc_s=2 * H, full_s=6 * H, route=1, sync_s=3 * H)
        w.add_guest(201, "pve-node-2", DS_S, inc_s=90 * M, full_s=5 * H, route=1, sync_s=2 * H)
        w.add_guest(202, "pve-node-2", DS_S, inc_s=3 * H, full_s=8 * H)
        w.add_guest(203, "pve-node-2", DS_S, inc_s=2 * H, full_s=7 * H, cadence="weekly")
        w.seed()
        end = FRI + timedelta(days=7, hours=1)
        w.run(end, step_s=300)
        assert_invariants(w)

        gcs = intervals(w, "gc")
        self.assertTrue(gcs and gcs[0].end is not None, "GC ran")
        for g in gcs:
            heavy = [i for i in w.intervals() if i != g and i.ds == g.ds and i.start <= g.start < _end(w, i)]
            heavy = [i for i in heavy if i.kind in ("backup", "sync", "verify", "gc")]
            self.assertEqual(heavy, [], "GC started only while nothing heavy ran")
        old = [
            s
            for s in (x for k, v in w.snaps.items() if k[:2] == DS_S for x in v)
            if s.ended is not None and s.ended < end - timedelta(days=2)
        ]
        self.assertTrue(old and all(s.verified is not None for s in old), "verify keeps up")
        yielded = [v for v in intervals(w, "verify") if v.aborted_by == "planner"]
        self.assertEqual(yielded, [], "a verify is never aborted for a backup")
        weekly = [i for i in intervals(w, "backup", "vm/203") if not i.aborted and not i.failed]
        self.assertEqual(len([i for i in weekly if i.end < FRI + timedelta(days=7, minutes=30)]), 1, "once a week")
        cycle_end = FRI + timedelta(days=7)
        for g in w.guests.values():
            if g.offsite is None:
                continue
            copies = [i for i in intervals(w, "sync", g.group) if not i.aborted and not i.failed]
            self.assertTrue(
                [i for i in copies if i.end is not None and FRI <= i.end < cycle_end], f"vm/{g.vmid} weekly copy"
            )

    def test_verify_every_five_days_two_weeks(self):
        """The cadence on a slow datastore: no verify is aborted, every group is verified at least every six
        days, far fewer verifies than backups, and beside a verify one backup writer at a time."""
        w = World(FRI)
        w.add_cluster(1)
        w.add_node("pve-node-1")
        w.add_node("pve-node-2")
        w.add_datastore(DS_S, slow=True, gc_s=2 * H, verify_snap_s=4 * H, last_gc_end=FRI, verify_every_days=5)
        w.add_guest(101, "pve-node-1", DS_S, inc_s=H, full_s=4 * H)
        w.add_guest(102, "pve-node-1", DS_S, inc_s=H, full_s=4 * H)
        w.add_guest(201, "pve-node-2", DS_S, inc_s=H, full_s=4 * H)
        w.seed()
        end = FRI + timedelta(days=14, hours=1)
        w.run(end, step_s=300)
        assert_invariants(w, coverage=False)
        verifies = [v for v in intervals(w, "verify") if v.ours]
        self.assertEqual([v for v in verifies if v.aborted], [], "no verify is aborted")
        backups = [b for b in intervals(w, "backup") if not b.aborted and not b.failed]
        self.assertLess(len(verifies), len(backups) / 2, "far fewer verifies than backups")
        for g in w.guests.values():
            done = sorted(v.end for v in verifies if v.group[3] == g.group and v.end is not None)
            self.assertGreaterEqual(len(done), 2, f"{g.group} verified at least twice in two weeks")
            gaps = [b - a for a, b in pairwise(done)]
            self.assertTrue(all(timedelta(days=4) <= gap <= timedelta(days=7) for gap in gaps), (g.group, gaps))

    def test_failed_backup_retries_once_then_needs_attention(self):
        w = world_at(SAT)
        for vmid in (100, 101, 102):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.seed()
        w.fail_next("backup", 100, times=2)
        log = w.run(SAT + timedelta(days=2), step_s=60)
        assert_invariants(w, coverage=False)

        day2 = SAT + timedelta(days=1)
        first_day = [(t, a.reason) for t, a in starts(log, group="vm/100") if t < day2]
        self.assertEqual([r for _, r in first_day], ["due_daily", "retry"])
        others = [t for t, a in starts(log) if a.group != "vm/100" and t < day2]
        self.assertGreater(first_day[1][0], max(others), "retry at the end of the node's queue")
        self.assertEqual(w.failures[(1, 100)], (SAT, 2))
        second_day = [i for i in intervals(w, "backup", "vm/100") if i.start >= day2]
        self.assertEqual([(i.failed, i.aborted) for i in second_day], [(False, False)], "new day, new attempt")
        problems = missing_backups(w)
        self.assertEqual(problems, [f"vm/100 has no backup that ended in the backup day {SAT}"])

    def test_failing_pull_does_not_block_the_line(self):
        w = world_at(FRI)
        w.add_datastore(DS_OFF, last_gc_end=FRI)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        w.add_guest(101, "pve-node-1", DS_A, inc_s=10 * M, full_s=H, route=1, sync_s=H)
        w.add_guest(102, "pve-node-1", DS_A, inc_s=10 * M, full_s=H, route=1, sync_s=2 * H)
        w.seed()
        w.fail_next("sync", 101)
        w.run(FRI + timedelta(hours=6), step_s=60)
        assert_invariants(w)

        s101, s102 = intervals(w, "sync", "vm/101"), intervals(w, "sync", "vm/102")
        self.assertEqual([i.failed for i in s101], [True, False])
        held_until = s101[0].end + timedelta(hours=1)
        self.assertEqual(len(s102), 1)
        self.assertLess(s102[0].start, held_until, "the next pull takes the line")
        self.assertGreaterEqual(s101[1].start, held_until, "the failed pull waits out its back-off")
        self.assertTrue(all(w.last_sync[g.offsite] >= FRI for g in w.guests.values()))

    def test_stopped_cluster_starts_nothing_and_continue_resumes(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        for vmid in (101, 102, 103):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=H, full_s=3 * H)
        for vmid in (201, 202):
            w.add_guest(vmid, "pve-node-2", DS_A, inc_s=90 * M, full_s=3 * H)
        # Another cluster shares the datastore and is not stopped.
        w.add_cluster(2)
        w.add_node("pve-node-9", cluster_id=2)
        for vmid, minutes in ((901, 30), (902, 45), (903, 50)):
            w.add_guest(vmid, "pve-node-9", DS_A, cluster_id=2, inc_s=minutes * M, full_s=3 * H)
        w.seed()
        stop, go = SAT + timedelta(minutes=70), SAT + timedelta(hours=3)
        w.at(stop, lambda w: w.stop(1))
        w.at(go, lambda w: w.continue_(1))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        held = [a for t, a in log if stop <= t < go and a.kind in ("start_backup", "start_sync")]
        self.assertEqual([a for a in held if a.cluster_id == 1], [], "a stopped cluster starts nothing")
        self.assertTrue([a for a in held if a.cluster_id == 2], "the other cluster goes on")
        duties = [a for t, a in log if stop <= t < go and a.kind in ("start_verify", "prune")]
        self.assertTrue(duties, "datastore duties are not held by a cluster's switch")
        by_stop = [i for i in intervals(w, "backup") if i.aborted_by == "stop"]
        self.assertTrue(by_stop, "stop aborts what Backup Sentinel started")
        for i in by_stop:
            again = [a for t, a in starts(log, group=i.group[3]) if t >= go]
            self.assertEqual([a.reason for a in again], ["due_daily"], "a stop is no failure")
        self.assertTrue(all(i.end <= SUN_MORNING for i in intervals(w, "backup")))

    def test_never_idle_fast_store_still_verifies_and_gc_gets_its_gap(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"), last_gc_days=8, verify_snap_s=10 * M, gc_s=6 * H)
        for n, node in enumerate(("pve-node-1", "pve-node-2")):
            for k in range(10):
                w.add_guest(101 + 100 * n + k, node, DS_A, inc_s=2 * H, full_s=6 * H)
        w.seed()
        w.run(SAT + timedelta(days=1, hours=6), step_s=120)
        assert_invariants(w)

        backups = intervals(w, "backup")
        busy_until = max(i.end for i in backups if i.start < SAT + timedelta(hours=21))
        verifies = intervals(w, "verify")
        self.assertTrue([v for v in verifies if v.start < busy_until and v.end <= busy_until], "verify progresses")
        gcs = intervals(w, "gc")
        self.assertEqual(len(gcs), 1)
        self.assertGreaterEqual(gcs[0].start, busy_until, "GC waits for its gap")
        self.assertLess(gcs[0].start, busy_until + timedelta(hours=1), "and takes it")
        gc = gcs[0]
        self.assertIsNotNone(gc.end)
        alongside = [i for i in backups if gc.start < i.start < gc.end]
        self.assertTrue(alongside, "the next night's backups start alongside the GC")
        done_during = {i.group for i in alongside if i.end < gc.end}
        self.assertTrue(done_during)
        pruned = {key for t, key in w.prunes if t >= gc.end}
        self.assertTrue(done_during <= pruned, "their prunes waited for the GC")
        # A group whose next backup is pending waits for it (at most planner.VERIFY_WAIT_MAX): one verify then
        # takes both snapshots.
        waiting = {k for k, why in planner_module.verify_waits(w.state()).items() if why == "backup"}
        old = [
            s
            for k, v in w.snaps.items()
            if k not in waiting
            for s in v
            if s.ended is not None and s.ended < w.now - timedelta(hours=4)
        ]
        self.assertTrue(all(s.verified is not None for s in old), "verify catches up")
        self.assertLessEqual(len(waiting), 2, "only the night's last guests wait for their next backup")

    def test_offsite_copies_get_their_own_verify(self):
        w = world_at(FRI)
        w.add_datastore(DS_OFF, last_gc_end=FRI)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        for vmid, minutes in ((101, 60), (102, 90), (103, 120)):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=20 * M, full_s=2 * H, route=1, sync_s=minutes * M)
        w.seed()
        off = {vmid: w.guest(vmid).offsite for vmid in (101, 102, 103)}
        # An operator's own verify job on the offsite PBS checks vm/101's copy as it arrives.
        w.at(FRI + timedelta(hours=1), lambda w: w.verify_externally(off[101]))
        seen = []

        def look(w):  # vm/102's pull just ended: its copy is the group's newest snapshot
            stored = max(w.snaps[off[102]], key=lambda s: s.time)
            observed = max(w.snapshots(off[102]), key=lambda s: s.time)
            seen.append((stored.verified_on, stored.verified is not None, observed.verified))

        w.at(FRI + timedelta(hours=2, minutes=30), look)
        w.run(FRI + timedelta(days=3), step_s=60)
        assert_invariants(w)

        self.assertEqual(seen, [("pbs-a", True, None)], "the copied mark is there but does not count")
        for vmid, key in off.items():
            pull = next(i for i in intervals(w, "sync", f"vm/{vmid}") if not i.aborted)
            local = [v for v in intervals(w, "verify", f"vm/{vmid}") if v.ds == DS_OFF]
            if vmid == 101:
                self.assertEqual(local, [], "verified on the offsite PBS already: no second verify")
            else:
                self.assertTrue(local and local[0].start >= pull.end, "verified on the offsite PBS itself")
            copy = max(w.snaps[key], key=lambda s: s.time)
            self.assertGreaterEqual(copy.time, FRI - timedelta(days=1), "this cycle's copy")
            self.assertEqual(copy.verified_on, "pbs-b")
            self.assertIsNotNone(next(s for s in w.snapshots(key) if s.time == copy.time).verified)

    def test_no_verify_of_a_group_being_written(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        w.add_datastore(DS_OFF, last_gc_end=SAT)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        w.add_guest(101, "pve-node-1", DS_A, inc_s=H, full_s=3 * H)
        w.add_guest(201, "pve-node-2", DS_A, inc_s=10 * M, full_s=H, route=1, sync_s=2 * H)
        w.seed()
        unverify = [w.guest(101).target, w.guest(201).offsite]  # old snapshots still to verify
        for key in unverify:
            w.snaps[key] = [replace(s, verified=None, verified_on=None) for s in w.snaps[key]]
        w.run(SAT + timedelta(hours=6), step_s=60)
        assert_invariants(w)  # includes: no verify of a group while a backup or pull writes it

        writes = {"vm/101": intervals(w, "backup", "vm/101")[0], "vm/201": intervals(w, "sync", "vm/201")[0]}
        for key in unverify:
            verify = [v for v in intervals(w, "verify", key[3]) if v.ds == key[:2]]
            self.assertTrue(verify and verify[0].start >= writes[key[3]].end, f"{key} verified after the write")

    def test_stale_unfinished_snapshot_does_not_count_as_done(self):
        start = SAT + timedelta(minutes=10)
        w = world_at(start)
        w.add_guest(101, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.seed()
        # A backup died after it began (before this run): PBS still lists its unfinished snapshot.
        target = w.guest(101).target
        w.add_snapshot(target, SAT + timedelta(minutes=2), None)
        w.last_prune[target] = SAT  # before the unfinished snapshot
        self.assertIsNone(max(w.snapshots(target), key=lambda s: s.time).ended)
        w.node_maintenance("pve-node-1", hours=1)  # so the backup waits and prune could act alone
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)
        self.assertEqual([t for t, a in starts(log)], [start + timedelta(hours=1)], "due again")
        backup = intervals(w, "backup", "vm/101")[0]
        self.assertFalse(
            [t for t, k in w.prunes if k == target and t < backup.end], "the unfinished one prunes nothing"
        )
        self.assertTrue([t for t, k in w.prunes if k == target and t >= backup.end], "the finished one does")

    def test_pull_needs_a_verified_encrypted_source(self):
        w = world_at(FRI)
        w.add_datastore(DS_OFF, last_gc_end=FRI)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        w.add_guest(101, "pve-node-1", DS_A, inc_s=20 * M, full_s=2 * H, route=1, encrypted=False)
        w.add_guest(102, "pve-node-1", DS_A, inc_s=20 * M, full_s=2 * H, route=1, sync_s=H)
        w.seed()
        target = w.guest(102).target
        w.snaps[target] = [replace(s, verified=None, verified_on=None) for s in w.snaps[target]]
        log = w.run(FRI + timedelta(hours=12), step_s=60)
        assert_invariants(w)

        self.assertEqual(starts(log, "start_sync", "vm/101"), [], "unencrypted: never pulled")
        verifies = [v for v in intervals(w, "verify", "vm/102") if v.ds == DS_A and not v.aborted]
        pulls = intervals(w, "sync", "vm/102")
        self.assertEqual(len(pulls), 1)
        self.assertGreaterEqual(pulls[0].start, verifies[0].end, "pulled once a snapshot is verified")

    def test_failing_verify_lets_the_next_group_verify(self):
        w = world_at(SAT)
        for vmid in (100, 101, 102):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=H, full_s=H, backup=False)
            for k in range(3):
                start = SAT - timedelta(days=10 - vmid % 100, hours=k)
                w.add_snapshot(w.guest(vmid).target, start, start + timedelta(minutes=30))
                w.last_prune[w.guest(vmid).target] = SAT
        w.fail_next("verify", 100)
        w.run(SAT + timedelta(hours=3), step_s=60)
        assert_invariants(w)

        order = [(v.group[3], v.failed) for v in intervals(w, "verify")]
        self.assertEqual(order, [("vm/100", True), ("vm/101", False), ("vm/102", False), ("vm/100", False)])
        failed, nxt, *_, retry = intervals(w, "verify")
        self.assertLess(nxt.start, failed.end + timedelta(hours=1), "the next group goes during the back-off")
        self.assertGreaterEqual(retry.start, failed.end + timedelta(hours=1))
        self.assertTrue(all(s.verified for v in w.snaps.values() for s in v))

    def test_node_dies_during_a_backup_and_comes_back(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        w.add_guest(101, "pve-node-1", DS_A, inc_s=2 * H, full_s=4 * H)
        w.add_guest(102, "pve-node-1", DS_A, inc_s=30 * M, full_s=H)
        w.add_guest(103, "pve-node-1", DS_A, inc_s=5 * H, full_s=6 * H)
        w.add_guest(201, "pve-node-2", DS_A, inc_s=30 * M, full_s=H)
        w.seed()
        dies, back = SAT + timedelta(hours=1), SAT + timedelta(hours=3)
        seen = []
        w.at(dies, lambda w: w.node_offline("pve-node-1"))
        w.at(dies, lambda w: seen.append(w.snapshots(w.guest(101).target)))
        # HA recovers vm/103 on node-2: restarted there, its bitmap is gone.
        w.at(dies + timedelta(minutes=30), lambda w: (w.restart_guest(103), w.migrate(103, "pve-node-2")))
        w.at(back, lambda w: w.node_online("pve-node-1"))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        dead = [i for i in intervals(w, "backup", "vm/101") if i.aborted_by == "node_offline"]
        self.assertEqual(len(dead), 1)
        self.assertTrue(all(s.ended is not None for s in seen[0]), "no unfinished snapshot left")
        self.assertFalse([s for s in w.snaps[w.guest(101).target] if dead[0].start <= s.time < back])
        again = [i for i in intervals(w, "backup", "vm/101") if not i.aborted]
        self.assertEqual([(i.node, i.end - i.start) for i in again], [("pve-node-1", timedelta(hours=4))])
        self.assertGreaterEqual(again[0].start, back, "after node_online, a full read (bitmap lost)")
        moved = intervals(w, "backup", "vm/103")
        self.assertEqual([(i.node, i.end - i.start) for i in moved], [("pve-node-2", timedelta(hours=6))])
        self.assertFalse([a for t, a in log if a.node == "pve-node-1" and dies <= t < back])

    def test_global_stop_starts_nothing_until_continue(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        w.add_datastore(("pbs-c", "store-c"), last_gc_end=SAT - timedelta(days=8), gc_s=6 * H)  # GC at once
        for vmid, node in ((101, "pve-node-1"), (102, "pve-node-1"), (201, "pve-node-2"), (202, "pve-node-2")):
            w.add_guest(vmid, node, DS_A, inc_s=H, full_s=3 * H)
        w.seed()
        stop, go = SAT + timedelta(minutes=90), SAT + timedelta(hours=4)
        w.at(stop, lambda w: w.stop())
        w.at(go, lambda w: w.continue_())
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        self.assertEqual([a for t, a in log if stop <= t < go], [], "nothing at all starts")
        self.assertTrue([i for i in intervals(w, "backup") if i.aborted_by == "stop"])
        gc = intervals(w, "gc")
        self.assertTrue(gc and gc[0].start < stop < gc[0].end and not gc[0].aborted, "the GC runs on")
        self.assertTrue([t for t, a in starts(log) if t >= go], "continue resumes")
        self.assertTrue(all(i.end <= SUN_MORNING for i in intervals(w, "backup")))

    def test_node_maintenance_starts_nothing_on_that_node(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        for vmid in (101, 102, 103):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        for vmid in (201, 202, 203):
            w.add_guest(vmid, "pve-node-2", DS_A, inc_s=H, full_s=3 * H)
        w.seed()
        begin = SAT + timedelta(minutes=30)
        w.at(begin, lambda w: w.node_maintenance("pve-node-2", hours=2))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        on_node2 = [t for t, a in starts(log) if a.node == "pve-node-2"]
        self.assertFalse([t for t in on_node2 if begin <= t < begin + timedelta(hours=2)])
        running = [i for i in intervals(w, "backup") if i.node == "pve-node-2" and i.start < begin < i.end]
        self.assertTrue(running and not running[0].aborted, "the running backup finishes")
        self.assertTrue(
            [t for t, a in starts(log) if a.node == "pve-node-1" and begin <= t < begin + timedelta(hours=1)]
        )
        self.assertTrue([t for t in on_node2 if t >= begin + timedelta(hours=2)], "it ends by itself")

    def test_paused_cluster_resumes_after_pause_expires(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        for vmid, node in ((101, "pve-node-1"), (102, "pve-node-1"), (201, "pve-node-2"), (202, "pve-node-2")):
            w.add_guest(vmid, node, DS_A, inc_s=H, full_s=3 * H)
        w.seed()
        begin = SAT + timedelta(minutes=30)
        w.at(begin, lambda w: w.pause(2, cluster_id=1))
        log = w.run(SAT + timedelta(days=1), step_s=60)
        assert_invariants(w)

        self.assertFalse([t for t, a in starts(log) if begin <= t < begin + timedelta(hours=2)])
        running = [i for i in intervals(w, "backup") if i.start < begin < i.end]
        self.assertTrue(running and not any(i.aborted for i in running), "a pause lets running tasks finish")
        self.assertEqual(min(t for t, a in starts(log) if t >= begin), begin + timedelta(hours=2))

    def test_backup_day_follows_local_start_across_dst(self):
        berlin = ZoneInfo("Europe/Berlin")
        sat = datetime(2026, 10, 24, 16, 30, tzinfo=UTC)  # 18:30 CEST; clocks go back on Sunday 25 October
        w = world_at(sat, ("pve-node-1",))
        for vmid in (101, 102):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.seed()
        log = w.run(sat + timedelta(days=2, hours=2), step_s=300)
        assert_invariants(w)

        days = backup_days(w, 1, sat, w.now)
        self.assertEqual(
            [(d.astimezone(berlin).strftime("%a %H:%M"), n - d) for d, n in days][:2],
            [
                ("Sat 18:30", timedelta(hours=25)),
                ("Sun 18:30", timedelta(hours=24)),
            ],
        )
        first = sorted({d: min(t for t, a in starts(log) if d <= t < n) for d, n in days}.values())
        self.assertEqual([t.astimezone(berlin).strftime("%H:%M") for t in first], ["18:30", "18:30"])

    def test_backup_may_start_while_its_group_is_verified(self):
        w = world_at(SAT - timedelta(minutes=45), verify_snap_s=20 * M)
        w.add_guest(101, "pve-node-1", DS_A, inc_s=30 * M, full_s=2 * H)
        w.seed(days=4)
        target = w.guest(101).target
        w.snaps[target] = [replace(s, verified=None, verified_on=None) for s in w.snaps[target]]
        # Its last verify took a minute (one snapshot): it would end long before the backup, so it does not wait
        # for it - and runs 80 minutes.
        w.verify_est[target] = 60
        w.run(SAT + timedelta(hours=5, minutes=30), step_s=60)
        assert_invariants(w)

        verify, backup = intervals(w, "verify", "vm/101")[0], intervals(w, "backup", "vm/101")[0]
        self.assertLess(verify.start, backup.start)
        self.assertLess(backup.start, verify.end, "the backup started beside its group's running verify")
        self.assertFalse(verify.aborted, "fast datastore: the verify goes on")

    def test_paused_cluster_starts_no_pulls_another_cluster_does(self):
        w = world_at(FRI)
        w.add_cluster(2)
        w.add_node("pve-node-9", cluster_id=2)
        w.add_datastore(DS_OFF, last_gc_end=FRI)
        w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
        w.add_route(2, (*DS_A, "c2"), (*DS_OFF, "c2"))
        for vmid in (101, 102):
            w.add_guest(vmid, "pve-node-1", DS_A, inc_s=20 * M, full_s=H, route=1, sync_s=H)
        for vmid in (901, 902):
            w.add_guest(vmid, "pve-node-9", DS_A, cluster_id=2, ns="c2", inc_s=20 * M, full_s=H, route=2, sync_s=H)
        w.seed()
        w.pause(3, cluster_id=1)
        log = w.run(FRI + timedelta(hours=8), step_s=60)
        assert_invariants(w)

        until = FRI + timedelta(hours=3)
        pulls = starts(log, "start_sync")
        self.assertFalse([a for t, a in pulls if a.cluster_id == 1 and t < until], "the paused cluster pulls nothing")
        self.assertEqual(sorted(a.group for t, a in pulls if a.cluster_id == 2 and t < until), ["vm/901", "vm/902"])
        self.assertEqual(sorted(a.group for t, a in pulls if a.cluster_id == 1 and t >= until), ["vm/101", "vm/102"])


class FailuresAndRetention(unittest.TestCase):
    def test_a_failed_snapshot_is_verified_again_after_seven_days_and_starves_nothing(self):
        w = world_at(SAT, ("pve-node-1", "pve-node-2"))
        w.add_guest(101, "pve-node-1", DS_A, inc_s=20 * M, full_s=H)
        w.add_guest(102, "pve-node-2", DS_A, inc_s=20 * M, full_s=H)
        w.seed()
        key = w.guest(101).target
        bad = w.snaps[key][0]
        w.snaps[key][0] = replace(bad, verified=None, verified_on=None)
        w.corrupt(key, bad.time)  # its next verification fails, the one after succeeds
        w.run(SAT + timedelta(days=9), step_s=5 * M)
        assert_invariants(w)

        attempts = [(at, ok) for at, k, t, ok in w.verify_attempts if k == key and t == bad.time]
        self.assertEqual([ok for _, ok in attempts], [False, True], "failed once, verified once more")
        self.assertGreaterEqual(attempts[1][0] - attempts[0][0], timedelta(days=7), "not before seven days")
        for vmid in (101, 102):
            target = w.guest(vmid).target
            fresh = [s for s in w.snaps[target] if s.time != bad.time and s.ended < w.now - timedelta(hours=6)]
            self.assertTrue(fresh and all(s.verified for s in fresh), f"vm/{vmid}'s backups kept being verified")
        self.assertTrue(intervals(w, "sync") == [] and starts(w.log), "backups ran every day")

    def test_a_group_without_retention_is_never_pruned(self):
        w = world_at(SAT)
        w.add_guest(101, "pve-node-1", DS_A, inc_s=20 * M, full_s=H)
        w.add_guest(102, "pve-node-1", DS_A, inc_s=20 * M, full_s=H)
        w.seed()
        w.no_retention.add(w.guest(101).target)
        w.run(SAT + timedelta(days=2), step_s=5 * M)
        assert_invariants(w)
        pruned = {k for _, k in w.prunes}
        self.assertNotIn(w.guest(101).target, pruned)
        self.assertIn(w.guest(102).target, pruned)


class SimulatedVerifyFilter(unittest.TestCase):
    """The World plays PBS's verify filter, so the scenarios can tell a verify that does nothing."""

    def world(self):
        w = world_at(SAT)
        w.add_guest(101, "pve-node-1", DS_A, inc_s=H, full_s=H, backup=False)
        key = w.guest(101).target
        self.fresh, self.old, self.copied = SAT - timedelta(days=3), SAT - timedelta(days=40), SAT - timedelta(days=2)
        w.add_snapshot(key, self.fresh, self.fresh + timedelta(minutes=10), verified=SAT - timedelta(days=1))
        w.add_snapshot(key, self.old, self.old + timedelta(minutes=10), verified=SAT - timedelta(days=35))
        # A pulled copy's mark, set on another PBS: a stored verification all the same.
        w.add_snapshot(key, self.copied, self.copied + timedelta(minutes=10), verified=SAT, verified_on="pbs-x")
        return w, key

    def scope(self, w, **kw):
        w.apply([Action(kind="start_verify", ds=DS_A, ns="", group="vm/101", **kw)])
        return set(w.tasks[-1].verify_scope)

    def test_outdated_after_is_pbs_rule(self):
        for age, verified in ((timedelta(days=30), False), (timedelta(days=30, hours=23), False),
                              (timedelta(days=31), True)):  # fmt: skip
            w, key = self.world()
            w.snaps[key] = [replace(s, verified=SAT - age) if s.time == self.old else s for s in w.snaps[key]]
            self.assertEqual(self.old in self.scope(w, ignore_verified=True, outdated_after_days=30), verified, age)

    def test_a_failed_state_counts_as_verified_under_the_filter(self):
        w, key = self.world()
        w.snaps[key] = [replace(s, verified=None, verified_on=None, failed_at=SAT - timedelta(days=8))
                        if s.time == self.old else s for s in w.snaps[key]]  # fmt: skip
        self.assertEqual(self.scope(w, ignore_verified=True, outdated_after_days=30), set())
        w, key = self.world()
        w.snaps[key] = [replace(s, verified=None, verified_on=None, failed_at=SAT - timedelta(days=8))
                        if s.time == self.old else s for s in w.snaps[key]]  # fmt: skip
        self.assertEqual(self.scope(w, ignore_verified=False, snapshots=(self.old,)), {self.old})

    def test_ignore_verified_skips_any_stored_verification_inside_the_age(self):
        w, _ = self.world()
        self.assertEqual(self.scope(w, ignore_verified=True, outdated_after_days=30), {self.old})
        w, _ = self.world()
        self.assertEqual(self.scope(w, ignore_verified=True), set(), "without outdated-after nothing at all")

    def test_without_ignore_verified_the_group_or_the_named_snapshot_is_verified(self):
        w, _ = self.world()
        self.assertEqual(self.scope(w, ignore_verified=False), {self.fresh, self.old, self.copied})
        w, _ = self.world()
        self.assertEqual(self.scope(w, ignore_verified=False, snapshots=(self.copied,)), {self.copied})
        w, _ = self.world()
        self.assertEqual(self.scope(w, ignore_verified=True, snapshots=(self.copied,)), set(), "named, still skipped")

    def test_a_prune_without_retention_is_refused(self):
        w, key = self.world()
        w.apply([Action(kind="prune", ds=DS_A, ns="", group="vm/101")])
        self.assertEqual([why for _, _, why in w.rejected], ["prune without a retention"])
        self.assertEqual(len(w.snaps[key]), 3)


def random_world(seed):
    """A small random world with random events, for the invariants only."""
    r = random.Random(seed)
    w = World(FRI + timedelta(hours=r.randint(0, 72)))
    w.add_cluster(1)
    nodes = [f"pve-node-{i}" for i in range(1, r.randint(3, 5))]
    for n in nodes:
        w.add_node(n)
    stores = [DS_A, DS_S, ("pbs-c", "store-c")]
    for key in [*stores, DS_OFF]:
        w.add_datastore(
            key,
            slow=key == DS_S,
            last_gc_end=w.now - timedelta(days=r.uniform(0, 9)),
            gc_s=r.randint(1, 8) * H,
            verify_snap_s=r.randint(5, 60) * M,
            keep=r.randint(3, 8),
        )
    w.add_route(1, (*DS_A, ""), (*DS_OFF, ""))
    w.add_route(2, (*DS_S, ""), (*DS_OFF, "ns2"))
    w.pulls_per_direction = {"pbs-a": r.randint(1, 2), "pbs-b": r.randint(1, 2)}
    for v in range(r.randint(4, 12)):
        store = r.randrange(3)
        inc = r.randint(5, 300) * M
        sync = r.randint(10, 900) * M
        off = r.uniform(0.5, 1.5)  # estimates from history are off by up to 50 %
        w.add_guest(
            100 + v,
            r.choice(nodes),
            stores[store],
            inc_s=inc,
            full_s=inc * 3,
            route={0: 1, 1: 2}.get(store) if r.random() < 0.6 else None,
            sync_s=sync,
            est_inc_s=round(inc * off),
            est_full_s=round(inc * 3 * off),
            est_sync_s=r.choice([round(sync * r.uniform(0.5, 1.5)), 0]),
            cadence=r.choice(["daily", "daily", "daily", "weekly"]),
            encrypted=r.random() < 0.9,
            jitter=0.3,
        )
    w.seed()
    t0 = w.now
    for _ in range(r.randint(0, 6)):
        at, vmid, node = t0 + timedelta(minutes=r.randint(0, 3 * 1440)), 100 + r.randrange(4), r.choice(nodes)
        event = r.randrange(11)
        if event == 0:
            w.at(at, lambda w, n=node: w.node_offline(n))
        elif event == 1:
            w.at(at, lambda w, n=node: w.node_online(n))
        elif event == 2:
            host = r.choice(["pbs-a", "pbs-b"])
            w.at(at, lambda w, h=host: w.pbs_maintenance_on(h, 2))
            if r.random() < 0.5:  # ended early by the operator
                w.at(at + timedelta(hours=1), lambda w, h=host: w.pbs_maintenance_off(h))
        elif event == 3:
            w.fail_next(r.choice(["backup", "sync", "verify"]), vmid, r.randint(1, 2))
        elif event == 4:
            w.at(at, lambda w: w.stop(1))
            w.at(at + timedelta(hours=2), lambda w: w.continue_(1))
        elif event == 5:
            w.at(at, lambda w, c=r.choice([None, 1]): w.pause(1.5, cluster_id=c))
        elif event == 6:
            w.at(at, lambda w, n=node, v=vmid: w.migrate(v, n))
        elif event == 7:
            w.at(at, lambda w, v=vmid: w.restart_guest(v))
        elif event == 8:
            w.at(at, lambda w: w.stop())
            w.at(at + timedelta(hours=1), lambda w: w.continue_())
        elif event == 9:
            w.at(at, lambda w, n=node: w.node_maintenance(n, 3))
        else:  # a restore test reads from the datastore for a while
            w.at(at, lambda w, d=r.choice(stores): w.foreign_task("restore", d, 2 * H))
    return w, t0


class RandomWorlds(unittest.TestCase):
    def test_random_worlds_keep_the_invariants(self):
        for seed in range(25):
            with self.subTest(seed=seed):
                w, t0 = random_world(seed)
                w.run(t0 + timedelta(days=3), step_s=300)
                self.assertTrue(w.history)
                assert_invariants(w, coverage=False)
