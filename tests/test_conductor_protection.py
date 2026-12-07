"""Protection follows the source (task 10b): the offsite copy of a snapshot protected at the source is
protected too; Backup Sentinel removes only a protection it set itself (pure: planner and simulator)."""

import unittest
from dataclasses import replace
from datetime import timedelta
from zoneinfo import ZoneInfo

from conductor_factories import DS_A, DS_B, NOW, backup_task, cluster, ds, guest, kinds, state, sync_task, task, vsnap

from app.i18n import set_language
from app.services.conductor import dryrun
from app.services.conductor import timeline_view as tv
from app.services.conductor.model import Action
from app.services.conductor.planner import (
    MAX_PROTECTS_PER_DATASTORE,
    ambiguous_offsite,
    copies_of,
    plan,
    protected_without_copy,
    unknown_protections,
)
from app.services.conductor.simulator import World

T1 = NOW - timedelta(days=3)
T2 = NOW - timedelta(days=2)
SRC = (DS_A[0], DS_A[1], "", "vm/100")
COPY = (DS_B[0], DS_B[1], "", "vm/100")
DS_C = ("pbs-a", "store-c")
MOVED = (DS_C[0], DS_C[1], "", "vm/100")
RECENT_GC = NOW - timedelta(days=1)


def snap(time, protected=False, **kw):
    return replace(vsnap(time, **kw), protected=protected)


def pstate(src=(), copy=(), *, offsite=True, own=(), datastores=None, last_sync=None, **kw):
    """One guest vm/100 backing up to DS_A and copied to DS_B (both active); DS_A's snapshots `src`, DS_B's
    `copy`. Pruning is switched off (last prune now) and GC is not due, so only protection acts."""
    snaps = {}
    if src:
        snaps[SRC] = tuple(src)
    if copy:
        snaps[COPY] = tuple(copy)
    g = guest(100, offsite=DS_B if offsite else None, route_id=1 if offsite else None)
    return state(
        [g],
        datastores=datastores or [ds(DS_A, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)],
        snaps=snaps,
        last_prune={k: NOW for k in snaps},
        own_protected={k: SRC[:3] for k in own} if not isinstance(own, dict) else own,
        copies=copies_of([g]),
        last_sync=last_sync or {},
        **kw,
    )


def protections(actions):
    return [(a.kind, a.ds, a.ns, a.group, a.snapshots, a.reason) for a in actions if a.kind in ("protect", "unprotect")]


def protect(time, ds_key=DS_B, group="vm/100"):
    return ("protect", ds_key, "", group, (time,), "source_protected")


def unprotect(time, ds_key=DS_B, group="vm/100"):
    return ("unprotect", ds_key, "", group, (time,), "source_unprotected")


class RuleTests(unittest.TestCase):
    def test_protected_at_the_source_and_an_unprotected_copy_is_protected(self):
        actions = plan(pstate([snap(T1, True), snap(T2)], [snap(T1), snap(T2)]))
        self.assertEqual(protections(actions), [protect(T1)])

    def test_an_already_protected_copy_gets_nothing(self):
        self.assertEqual(protections(plan(pstate([snap(T1, True)], [snap(T1, True)]))), [])

    def test_a_protection_sentinel_set_is_removed_when_the_source_is_no_longer_protected(self):
        actions = plan(pstate([snap(T1, False)], [snap(T1, True)], own=[(COPY, T1)]))
        self.assertEqual(protections(actions), [unprotect(T1)])

    def test_a_protection_a_human_set_offsite_is_never_touched(self):
        self.assertEqual(protections(plan(pstate([snap(T1, False)], [snap(T1, True)]))), [])

    def test_a_source_snapshot_that_is_gone_leaves_the_copy_protected(self):
        actions = plan(pstate([snap(T2, False)], [snap(T1, True), snap(T2)], own=[(COPY, T1)]))
        self.assertEqual(protections(actions), [])

    def test_no_copy_is_no_action(self):
        self.assertEqual(protections(plan(pstate([snap(T1, True)], [snap(T2)]))), [])

    def test_a_guest_without_offsite_gets_nothing(self):
        actions = plan(pstate([snap(T1, True)], [snap(T1)], offsite=False))
        self.assertEqual(protections(actions), [])

    def test_an_unknown_flag_is_no_action_either_way(self):
        # unknown at the source: neither protect nor unprotect
        self.assertEqual(protections(plan(pstate([snap(T1, None)], [snap(T1)]))), [])
        self.assertEqual(protections(plan(pstate([snap(T1, None)], [snap(T1, True)], own=[(COPY, T1)]))), [])
        # unknown on the copy: no action
        self.assertEqual(protections(plan(pstate([snap(T1, True)], [snap(T1, None)]))), [])

    def test_a_copy_still_being_written_is_skipped(self):
        copy = replace(snap(T1), ended=None)
        self.assertEqual(protections(plan(pstate([snap(T1, True)], [copy]))), [])

    def test_an_unreadable_source_datastore_unprotects_nothing(self):
        datastores = [ds(DS_A, known=False, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
        actions = plan(pstate([snap(T1, False)], [snap(T1, True)], own=[(COPY, T1)], datastores=datastores))
        self.assertEqual(protections(actions), [])
        actions = plan(pstate([snap(T1, True)], [snap(T1)], datastores=datastores))
        self.assertEqual(protections(actions), [])

    def test_the_offsite_datastores_switch_gates_it(self):
        for mode, expected in (("off", []), ("dry_run", [protect(T1)]), ("active", [protect(T1)])):
            datastores = [ds(DS_A, mode="off"), ds(DS_B, mode=mode, last_gc_end=RECENT_GC)]
            actions = plan(pstate([snap(T1, True)], [snap(T1)], datastores=datastores))
            self.assertEqual(protections(actions), expected, mode)

    def test_an_unknown_offsite_datastore_gets_nothing(self):
        datastores = [ds(DS_A, last_gc_end=RECENT_GC), ds(DS_B, known=False, last_gc_end=RECENT_GC)]
        self.assertEqual(protections(plan(pstate([snap(T1, True)], [snap(T1)], datastores=datastores))), [])

    def test_global_pause_stop_and_pbs_maintenance_hold_it(self):
        held = (
            {"global_pause_until": NOW + timedelta(hours=1)},
            {"global_stopped": True},
            {"pbs_maintenance": {DS_B[0]: NOW + timedelta(hours=1)}},
        )
        for kw in held:
            self.assertEqual(protections(plan(pstate([snap(T1, True)], [snap(T1)], **kw))), [], kw)
        # maintenance of the SOURCE PBS does not hold the copy's protection
        actions = plan(pstate([snap(T1, True)], [snap(T1)], pbs_maintenance={DS_A[0]: NOW + timedelta(hours=1)}))
        self.assertEqual(protections(actions), [protect(T1)])

    def test_never_blocked_by_gc_verify_sync_or_backup(self):
        tasks = [
            task("gc", ds_key=DS_B, upid="UPID:gc"),
            task("verify", 100, ds_key=DS_B, upid="UPID:v"),
            sync_task(100, upid="UPID:s"),
            backup_task(100),
        ]
        actions = plan(pstate([snap(T1, True)], [snap(T1)], tasks=tasks))
        self.assertEqual(protections(actions), [protect(T1)])

    def test_a_protect_is_never_heavy_and_never_an_abort_target(self):
        # a slow offsite datastore: a protect does not take its one heavy slot, so the due GC still starts
        datastores = [ds(DS_A, last_gc_end=RECENT_GC), ds(DS_B, slow=True, last_gc_end=NOW - timedelta(days=30))]
        actions = plan(pstate([snap(T1, True)], [snap(T1)], datastores=datastores))
        self.assertEqual(protections(actions), [protect(T1)])
        self.assertEqual([a.ds for a in kinds(actions, "start_gc")], [DS_B])
        self.assertEqual(kinds(actions, "abort"), [])

    def test_at_most_twenty_per_datastore_oldest_first(self):
        times = [NOW - timedelta(days=40) + timedelta(hours=i) for i in range(MAX_PROTECTS_PER_DATASTORE + 5)]
        actions = plan(pstate([snap(t, True) for t in times], [snap(t) for t in times]))
        self.assertEqual(MAX_PROTECTS_PER_DATASTORE, 20)
        self.assertEqual(protections(actions), [protect(t) for t in times[:20]])

    def test_two_guests_sharing_the_offsite_group_give_one_action(self):
        a = guest(100, offsite=DS_B, route_id=1)
        b = replace(guest(100, cluster_id=2, offsite=DS_B, route_id=1), node="pve-node-9")
        s = pstate([snap(T1, True)], [snap(T1)])
        actions = plan(replace(s, guests=(a, b), copies=copies_of([a, b])))
        self.assertEqual(protections(actions), [protect(T1)])

    def test_the_action_carries_no_cluster_and_its_source(self):
        (action,) = [a for a in plan(pstate([snap(T1, True)], [snap(T1)])) if a.kind == "protect"]
        self.assertEqual(action, Action(kind="protect", ds=DS_B, group="vm/100", snapshots=(T1,),
                                        reason="source_protected", src=DS_A, src_ns=""))  # fmt: skip

    def test_an_unprotect_needs_the_recorded_source(self):
        # Backup Sentinel protected the copy because of DS_A; the guest now backs up to DS_C (a local sync A -> C
        # carried the times over, unprotected): DS_C is not the source of that protection - nothing
        moved = replace(guest(100, ds=DS_C, offsite=DS_B, route_id=1))
        s = pstate([snap(T1, True)], [snap(T1, True)], own={(COPY, T1): SRC[:3]})
        s = replace(
            s,
            guests=(moved,),
            copies=copies_of([moved]),
            snaps={**s.snaps, MOVED: (snap(T1, False),)},
            datastores=(*s.datastores, ds(DS_C, last_gc_end=RECENT_GC)),
            last_prune={**s.last_prune, MOVED: NOW},
        )
        self.assertEqual(protections(plan(s)), [])
        # back to DS_A, and unprotected there: Backup Sentinel takes its protection back
        back = pstate([snap(T1, False)], [snap(T1, True)], own={(COPY, T1): SRC[:3]})
        self.assertEqual(protections(plan(back)), [unprotect(T1)])
        (action,) = [a for a in plan(back) if a.kind == "unprotect"]
        self.assertEqual((action.src, action.src_ns), (DS_A, ""))
        # a protection without provenance (an own row without its source) is never taken back
        self.assertEqual(
            protections(plan(pstate([snap(T1, False)], [snap(T1, True)], own={(COPY, T1): ("", "", "")}))), []
        )

    def test_an_offsite_group_fed_by_two_sources_is_not_managed(self):
        a = guest(100, offsite=DS_B, route_id=1)
        b = guest(100, cluster_id=2, ds=DS_C, offsite=DS_B, route_id=2)
        s = pstate([snap(T1, True)], [snap(T1)], last_sync={COPY: NOW})
        s = replace(s, guests=(a,), copies=copies_of([a, b]), snaps={**s.snaps, MOVED: (snap(T2, True),)},
                    datastores=(*s.datastores, ds(DS_C, last_gc_end=RECENT_GC)))  # fmt: skip
        self.assertEqual(ambiguous_offsite(s), [COPY])
        self.assertEqual(protections(plan(s)), [])
        self.assertEqual(protected_without_copy(s), [])

    def test_the_offsite_datastores_switch_decides_not_the_clusters(self):
        s = pstate([snap(T1, True)], [snap(T1)], clusters=[cluster(mode="off")])
        self.assertEqual(protections(plan(s)), [protect(T1)])
        datastores = [ds(DS_A, last_gc_end=RECENT_GC), ds(DS_B, mode="off")]
        s = pstate([snap(T1, True)], [snap(T1)], clusters=[cluster(mode="off")], datastores=datastores)
        self.assertEqual(protections(plan(s)), [])

    def test_a_copy_protected_after_an_own_protect_of_unknown_outcome_is_reported_and_kept(self):
        s = pstate([snap(T1, False), snap(T2, False)], [snap(T1, True), snap(T2, True)])
        s = replace(s, own_unknown=frozenset({(COPY, T1), (COPY, T2)}))
        self.assertEqual(protections(plan(s)), [])
        self.assertEqual([(c.offsite, n) for c, n in unknown_protections(s)], [(COPY, 2)])
        self.assertEqual(unknown_protections(replace(s, own_unknown=frozenset())), [])


class NoCopyTests(unittest.TestCase):
    """A protected source snapshot without an offsite copy: reported (readiness, notification), never acted on."""

    def test_one_finding_per_group_with_the_count_and_the_newest(self):
        s = pstate([snap(T1, True), snap(T2, True), snap(NOW - timedelta(hours=1), True)], [],
                   last_sync={COPY: NOW - timedelta(hours=12)})  # fmt: skip
        (found,) = protected_without_copy(s)
        self.assertEqual((found.copy.offsite, found.count, found.newest), (COPY, 2, T2))

    def test_older_than_the_last_sync_and_no_copy_is_reported(self):
        s = pstate([snap(T1, True), snap(T2)], [snap(T2)], last_sync={COPY: T2 + timedelta(hours=1)})
        self.assertEqual([(n.copy.vmid, n.count, n.newest) for n in protected_without_copy(s)], [(100, 1, T1)])
        self.assertEqual(protections(plan(s)), [])

    def test_newer_than_the_last_sync_is_not_due_yet(self):
        s = pstate([snap(T2, True)], [], last_sync={COPY: T1})
        self.assertEqual(protected_without_copy(s), [])
        self.assertEqual(protected_without_copy(pstate([snap(T2, True)], [])), [])  # never synced

    def test_with_a_copy_unknown_or_unprotected_or_without_offsite_nothing(self):
        after = {COPY: NOW}
        self.assertEqual(protected_without_copy(pstate([snap(T1, True)], [snap(T1)], last_sync=after)), [])
        self.assertEqual(protected_without_copy(pstate([snap(T1, None)], [], last_sync=after)), [])
        self.assertEqual(protected_without_copy(pstate([snap(T1, False)], [], last_sync=after)), [])
        self.assertEqual(protected_without_copy(pstate([snap(T1, True)], [], offsite=False, last_sync=after)), [])

    def test_only_where_the_offsite_datastore_is_conducted_and_both_are_readable(self):
        after = {COPY: NOW}
        for datastores in (
            [ds(DS_A), ds(DS_B, mode="off")],
            [ds(DS_A, known=False), ds(DS_B)],
            [ds(DS_A), ds(DS_B, known=False)],
        ):
            s = pstate([snap(T1, True)], [], last_sync=after, datastores=datastores)
            self.assertEqual(protected_without_copy(s), [], datastores)


class SimulatorTests(unittest.TestCase):
    """The World models the flag: a pull does not copy it, a prune keeps a protected snapshot."""

    def world(self):
        w = World(NOW)
        w.add_cluster(1, mode="active")
        w.add_node("pve-node-1")
        w.add_datastore(DS_A, mode="active", last_gc_end=RECENT_GC)
        w.add_datastore(DS_B, mode="active", last_gc_end=RECENT_GC)
        w.add_route(1, (DS_A[0], DS_A[1], ""), (DS_B[0], DS_B[1], ""))
        w.add_guest(100, "pve-node-1", DS_A, route=1, inc_s=600, full_s=3600)
        return w

    def test_a_pull_does_not_carry_the_flag_and_the_planner_protects_the_copy(self):
        w = self.world()
        w.add_snapshot(SRC, T1, T1 + timedelta(minutes=10), verified=T1 + timedelta(hours=1))
        w.set_protected(SRC, T1, True)
        w.add_snapshot(COPY, T1, T1 + timedelta(minutes=10))  # the pull's copy: unprotected
        self.assertFalse(next(s for s in w.state().snaps[COPY] if s.time == T1).protected)
        actions = [a for a in plan(w.state()) if a.kind == "protect"]
        w.apply(actions)
        self.assertTrue(next(s for s in w.state().snaps[COPY] if s.time == T1).protected)
        self.assertIn((COPY, T1), w.state().own_protected)
        self.assertEqual([a for a in plan(w.state()) if a.kind in ("protect", "unprotect")], [])
        # unprotected at the source: Backup Sentinel takes back its own protection, and nothing after that
        w.set_protected(SRC, T1, False)
        actions = [a for a in plan(w.state()) if a.kind == "unprotect"]
        self.assertEqual(len(actions), 1)
        w.apply(actions)
        self.assertFalse(next(s for s in w.state().snaps[COPY] if s.time == T1).protected)
        self.assertNotIn((COPY, T1), w.state().own_protected)
        self.assertEqual([a for a in plan(w.state()) if a.kind in ("protect", "unprotect")], [])

    def test_a_pulled_copy_arrives_unprotected(self):
        w = self.world()
        w.add_snapshot(SRC, T1, T1 + timedelta(minutes=10), verified=T1 + timedelta(hours=1))
        w.set_protected(SRC, T1, True)
        w.apply([Action(kind="start_sync", ds=DS_B, group="vm/100", cluster_id=1, route_id=1, src=DS_A)])
        w.advance(3600)
        (copy,) = w.state().snaps[COPY]
        self.assertEqual(copy.time, T1)
        self.assertFalse(copy.protected)

    def test_a_prune_keeps_protected_snapshots_and_they_take_no_slot(self):
        w = self.world()
        for t in (T1, T2, NOW - timedelta(days=1)):
            w.add_snapshot(SRC, t, t + timedelta(minutes=10))
        w.set_protected(SRC, T1, True)
        w.apply([Action(kind="prune", ds=DS_A, group="vm/100", keep={"keep-last": 1})])
        self.assertEqual([s.time for s in w.state().snaps[SRC]], [T1, NOW - timedelta(days=1)])

    def test_a_week_with_a_protected_source_snapshot(self):
        w = self.world()
        w.seed(days=3)
        oldest = w.snaps[SRC][0].time  # seed copies the oldest snapshot offsite
        w.set_protected(SRC, oldest, True)
        log = w.run(NOW + timedelta(hours=6))
        protects = [a for _t, a in log if a.kind == "protect"]
        self.assertEqual([(a.ds, a.snapshots) for a in protects], [(DS_B, (oldest,))])
        self.assertEqual([a for _t, a in log if a.kind == "unprotect"], [])
        self.assertTrue(next(s for s in w.state().snaps[COPY] if s.time == oldest).protected)
        self.assertEqual(w.rejected, [])


class DryRunTests(unittest.TestCase):
    """A datastore in dry run records "would protect" once: the virtual effect sets the copy's flag."""

    def row(self, i, kind, when, **kw):
        return {
            "id": i, "decided_at": NOW, "cluster_id": None, "pbs_host": DS_B[0], "store": DS_B[1], "ns": "",
            "grp": "vm/100", "node": "", "kind": kind, "reason": "", "virtual_start": NOW, "virtual_end": NOW,
            "mode": "dry_run", "upid": "", "route_id": None, "aborted_at": None, "ended": True,
            "src_host": DS_A[0], "src_store": DS_A[1], "src_ns": "", "snapshot_time": when,
        } | kw  # fmt: skip

    def test_a_virtual_protect_protects_the_copy_and_makes_it_sentinels(self):
        datastores = [ds(DS_A, mode="off"), ds(DS_B, mode="dry_run", last_gc_end=RECENT_GC)]
        s = pstate([snap(T1, True)], [snap(T1)], datastores=datastores)
        (action,) = [a for a in plan(s) if a.kind == "protect"]
        row = dryrun.decision_row(action, NOW, dryrun.expected_seconds(action, s, None))
        self.assertEqual(
            (row["kind"], row["snapshot_time"], row["virtual_end"], row["ended"]), ("protect", T1, NOW, True)
        )
        self.assertEqual((row["src_host"], row["src_store"], row["src_ns"]), (DS_A[0], DS_A[1], ""))
        later = replace(s, now=NOW + timedelta(minutes=1))
        virtual = dryrun.overlay(later, [self.row(1, "protect", T1)])
        self.assertTrue(virtual.snaps[COPY][0].protected)
        self.assertIn((COPY, T1), virtual.own_protected)
        self.assertEqual(virtual.tasks, ())  # an instant decision occupies nothing
        self.assertEqual(protections(plan(virtual)), [])
        # unprotected at the source later: the dry run would take its virtual protection back
        source_off = replace(later, snaps={SRC: (snap(T1, False),), COPY: (snap(T1),)})
        virtual = dryrun.overlay(source_off, [self.row(1, "protect", T1)])
        self.assertEqual(protections(plan(virtual)), [unprotect(T1)])
        virtual = dryrun.overlay(source_off, [self.row(1, "protect", T1), self.row(2, "unprotect", T1)])
        self.assertFalse(virtual.snaps[COPY][0].protected)
        self.assertEqual(dict(virtual.own_protected), {})

    def test_the_latest_virtual_protect_counts_however_old(self):
        old = self.row(1, "protect", T1, decided_at=NOW - timedelta(days=30), virtual_start=NOW - timedelta(days=30),
                       virtual_end=NOW - timedelta(days=30))  # fmt: skip
        virtual = dryrun.overlay(pstate([snap(T1, True)], [snap(T1)]), [old])
        self.assertTrue(virtual.snaps[COPY][0].protected)
        self.assertEqual(protections(plan(virtual)), [])

    def test_a_virtual_protect_of_a_copy_that_is_gone_lays_nothing_over(self):
        virtual = dryrun.overlay(pstate([snap(T2, True)], [snap(T2)]), [self.row(1, "protect", T1)])
        self.assertEqual(dict(virtual.own_protected), {})


class TimelineTests(unittest.TestCase):
    """A protect / unprotect is instantaneous (a tick, like a prune), with its own label and reason."""

    def setUp(self):
        set_language("de")

    def test_protect_and_unprotect_rows_and_ticks(self):
        lane = f"ds:{DS_B[0]}/{DS_B[1]}"
        decisions = []
        for i, (kind, reason) in enumerate((("protect", "source_protected"), ("unprotect", "source_unprotected"))):
            decisions.append({
                "id": i, "kind": kind, "group": "vm/100", "guest": "vm100", "start": NOW, "end": NOW,
                "reason": reason, "aborted": False, "abort_reason": "", "aborted_at": None, "decided_at": NOW,
                "host": DS_B[0], "store": DS_B[1], "ns": "", "node": "", "src_host": "", "src_store": "",
                "lanes": [lane], "snapshot_time": T1,
            })  # fmt: skip
        data = {
            "now": NOW, "since": NOW - tv.BACK, "until": NOW + tv.AHEAD,
            "lanes": [{"id": lane, "kind": "datastore", "label": lane, "host": DS_B[0], "store": DS_B[1]}],
            "real": [], "virtual": [{**d, "lane": lane} for d in decisions], "decisions": decisions,
        }  # fmt: skip
        view = tv.build(data, tv.Info(cluster_id=1, cluster_mode="dry_run"), {}, ZoneInfo("Europe/Berlin"))
        rows = {r["kind"]: r for r in view["decisions"]}
        self.assertEqual((rows["protect"]["what"], rows["protect"]["reason"]),
                         ("Schutz setzen", "An der Quelle geschützt."))  # fmt: skip
        self.assertEqual((rows["unprotect"]["what"], rows["unprotect"]["reason"]),
                         ("Schutz aufheben", "An der Quelle nicht mehr geschützt."))  # fmt: skip
        self.assertEqual(rows["protect"]["note"], "Snapshot 25.11. 21:00")
        bars = [b for ln in view["lanes"] for r in ln["rows"] for b in r["bars"]]
        self.assertEqual(len(bars), 2)
        self.assertTrue(all(b["tick"] and b["w"] == "0" and "is-tick" in b["cls"] for b in bars))
        self.assertEqual({item["kind"] for item in view["legend"]} >= {"protect", "unprotect"}, True)
        self.assertEqual(tv.running_counts(decisions, NOW), dict.fromkeys(tv.COUNTED, 0))


if __name__ == "__main__":
    unittest.main()
