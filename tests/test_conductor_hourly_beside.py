"""Hourly backups (every N hours in the daytime window) beside pulls and restore tests on a slow datastore
(pure planner). An hourly backup is a backup: on a slow datastore a pull end and a queued restore test wait for
it, on a normal one they run beside it. Against starvation when backups flow all day (N = 1, many guests): a
restore test queued 12 h ago starts beside backups and pulls (never beside a verify, a GC or another restore).
Pulls keep stage 4's rule (they get the gaps between slots and after the night's backups)."""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DS_B, NOW, backup_task, cluster, ds, guest, kinds, route, state, task, vsnap

from app.services.conductor.model import RestoreWant
from app.services.conductor.planner import RESTORE_SLOW_MAX_WAIT, plan, restore_verdicts
from app.services.conductor.settings import GuestPlan

RECENT_GC = NOW - timedelta(days=1)
DAYTIME = replace(cluster(), night_end=NOW - timedelta(hours=8))  # the night is over: only hourly slots run


def hourly_guest(vmid=101, node="pve-node-1"):
    g = guest(vmid, node)
    plan_ = GuestPlan(True, "pbs-a", "hourly", None, "", None, None, hourly_every=1, hourly_nightly=True)
    return replace(g, plan=plan_, hourly_slot=NOW - timedelta(minutes=5))


def want(queued_ago=timedelta(hours=1), vmid=100):
    return RestoreWant(1, ("pbs-a", "store-a", "", f"vm/{vmid}"), 1, NOW - queued_ago, True)


def test_an_hourly_daytime_backup_is_planned_and_a_restore_test_on_the_slow_store_waits_for_it():
    st = state([hourly_guest()], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], clusters=[DAYTIME])
    st = replace(st, restore_queue=(want(),))
    backups = kinds(plan(st), "start_backup")
    assert [(a.group, a.reason) for a in backups] == [("vm/101", "due_hourly")]
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"


def test_on_a_normal_store_the_restore_test_starts_beside_the_hourly_backup():
    st = state([hourly_guest()], datastores=[ds(last_gc_end=RECENT_GC)], clusters=[DAYTIME])
    assert restore_verdicts(replace(st, restore_queue=(want(),)))[0].reason == "restore_start"


def test_a_restore_test_waiting_12_hours_on_a_slow_store_starts_beside_backups_but_never_beside_a_verify():
    busy = [backup_task(102, "pve-node-2"), backup_task(103, "pve-node-3")]  # the store's two writers, all day
    st = state([], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], clusters=[DAYTIME], tasks=busy)
    assert (
        restore_verdicts(replace(st, restore_queue=(want(RESTORE_SLOW_MAX_WAIT - timedelta(minutes=1)),)))[0].reason
        == "restore_wait_busy_slow"
    )
    assert restore_verdicts(replace(st, restore_queue=(want(RESTORE_SLOW_MAX_WAIT),)))[0].reason == "restore_start"
    with_verify = replace(st, tasks=(*st.tasks, task("verify", 104)), restore_queue=(want(RESTORE_SLOW_MAX_WAIT),))
    assert restore_verdicts(with_verify)[0].reason == "restore_wait_busy_slow"
    gc = replace(st, tasks=(*st.tasks, task("gc")), restore_queue=(want(timedelta(days=3)),))
    assert restore_verdicts(gc)[0].reason == "restore_wait_gc"  # a GC still holds it, however long it waited


def test_a_pull_from_a_slow_store_waits_for_an_hourly_backup_and_runs_in_the_gap_after_it():
    # sync rules unchanged (stage 4): a slow pull end waits for a backup or a verify; between two slots (or
    # after the night's backups) the store is free and the pull starts
    g = guest(105, "pve-node-5", offsite=DS_B, route_id=1)

    def st(tasks):
        return state(
            [g],
            datastores=[ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)],
            clusters=[DAYTIME],
            routes=(route(mode="active"),),
            snaps={g.target: (vsnap(NOW - timedelta(hours=30)),)},
            tasks=tasks,
        )

    assert kinds(plan(st([backup_task(102, "pve-node-2")])), "start_sync") == []
    assert [a.group for a in kinds(plan(st([])), "start_sync")] == ["vm/105"]


def test_the_hourly_slot_hold_does_not_reach_stage_5s_restore_or_the_report():
    # hourly_missed is a notification kind only: no decision reason, no report detail
    from app.services import conductor_report

    assert "hourly_missed" not in conductor_report.held_reasons()
    assert "hourly_missed" not in conductor_report.failed_reasons()


def test_the_report_counts_hourly_runs_as_backups_and_their_starts_as_nothing_else():
    from datetime import date

    from app.services import conductor_report

    def own(hour, ok=True):
        start = NOW.replace(hour=hour)
        return {"pbs_host": "pbs-a", "store": "store-a", "ns": "", "grp": "vm/101", "kind": "backup",
                "started_at": start, "ended_at": start + timedelta(minutes=5), "ok": ok,
                "detail": "", "snapshot_time": None}  # fmt: skip

    days = [{"day": date(2026, 11, 28), "pbs_host": "pbs-a", "store": "store-a", "kind": "start_backup",
             "reason": "due_hourly", "n": 12}]  # fmt: skip
    result = conductor_report.summarize(
        [own(h) for h in range(7, 19)], days, [], names={}, slugs_by_store={}, cluster_slugs={}, tz="UTC"
    )
    (row,) = result["datastores"][0]["rows"]
    assert (row["kind"], row["ok"], row["held"], row["failed"]) == ("backup", 12, 0, 0)
