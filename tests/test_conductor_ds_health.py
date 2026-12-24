"""A datastore's verify coverage and an overdue garbage collection (`ds_health`), and their chips in the Run
tab. Pure."""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DS_A, DS_B, NOW, ds, snap, state, task

from app.services.conductor import ds_health
from app.services.conductor import timeline_view as tv

DAY = timedelta(days=1)


def group(vmid, ns="", key=DS_A):
    return (*key, ns, f"vm/{vmid}")


def test_a_group_is_covered_when_the_planner_would_not_verify_it_now() -> None:
    d = ds(verify_every_days=5)
    snaps = {
        # verified yesterday, a new snapshot since: its turn has not come - covered
        group(1): (snap(NOW - 2 * DAY, verified=NOW - DAY), snap(NOW - timedelta(hours=3))),
        # never verified, written three hours ago: open, not late
        group(2): (snap(NOW - timedelta(hours=3)),),
        # last verified 9 days ago, snapshots since: its turn came with the cadence 4 days ago - late
        group(3): (snap(NOW - 10 * DAY, verified=NOW - 9 * DAY), snap(NOW - 8 * DAY), snap(NOW - DAY)),
        # everything verified
        group(4): (snap(NOW - DAY, verified=NOW - timedelta(hours=2)),),
        # a snapshot still being written counts for nothing
        group(5): (replace(snap(NOW), ended=None),),
        # another datastore
        group(6, key=DS_B): (snap(NOW - DAY),),
    }
    cover = ds_health.verify_cover(state([], datastores=[d], snaps=snaps), d)
    assert (cover["all"], cover["ok"], cover["pct"], cover["level"]) == (4, 2, 50, "warn")
    assert [(r["group"], r["status"]) for r in cover["open"]] == [("vm/3", "late"), ("vm/2", "open")]
    # when its turn came (half a day before the full five days, as the planner counts), not when the snapshot
    # was written - and never a time still ahead
    assert cover["open"][0]["since"] == NOW - 4 * DAY - timedelta(hours=12)
    just = {group(8): (snap(NOW - 6 * DAY, verified=NOW - 5 * DAY + timedelta(hours=6)), snap(NOW - DAY))}
    (row,) = ds_health.verify_cover(state([], datastores=[d], snaps=just), d)["open"]
    assert (row["status"], row["since"]) == ("open", NOW - timedelta(hours=6))


def test_a_failed_verification_is_not_covered_and_the_share_is_truncated() -> None:
    d = ds()
    failed = replace(snap(NOW - DAY), verify_failed_at=NOW - timedelta(hours=5))
    snaps = {group(i): (snap(NOW - DAY, verified=NOW - timedelta(hours=1)),) for i in range(1, 7)}
    snaps[group(7)] = (failed,)  # failed five hours ago: the planner waits a week, but it is not verified
    cover = ds_health.verify_cover(state([], datastores=[d], snaps=snaps), d)
    assert (cover["all"], cover["ok"], cover["pct"], cover["level"]) == (7, 6, 85, "critical")  # 85.7: not 86
    assert cover["open"] == [{"ns": "", "group": "vm/7", "since": NOW - timedelta(hours=5), "status": "failed"}]


def test_the_open_groups_stand_in_the_order_they_are_verified() -> None:
    d = ds()
    hours = {1: 30, 2: 3, 3: 12, 4: 12, 5: 1}  # each group's open snapshot is that old
    snaps = {group(i): (snap(NOW - timedelta(hours=h)),) for i, h in hours.items()}
    est = {group(1): 600, group(2): 7200, group(5): 60}  # 3 and 4: no verify on record, an hour assumed
    s = state([], datastores=[d], snaps=snaps, verify_est_s=est)
    order = [r["group"] for r in ds_health.verify_cover(s, d)["open"]]
    # the planner's order: the longest first, a tie by the group - not the one open the longest (vm/1)
    assert order == ["vm/2", "vm/3", "vm/4", "vm/1", "vm/5"]
    # the group being verified right now leads
    s = state([], datastores=[d], snaps=snaps, verify_est_s=est, tasks=[task("verify", 5)])
    assert [r["group"] for r in ds_health.verify_cover(s, d)["open"]][:2] == ["vm/5", "vm/2"]
    assert set(ds_health.verify_cover(s, d)["open"][0]) == {"ns", "group", "since", "status"}


def test_only_the_clusters_namespaces_count_on_a_shared_datastore() -> None:
    d = ds()
    snaps = {group(1, "ours"): (snap(NOW - DAY, verified=NOW),), group(1, "theirs"): (snap(NOW - 9 * DAY),)}
    s = state([], datastores=[d], snaps=snaps)
    assert ds_health.verify_cover(s, d, {(*DS_A, "ours")})["pct"] == 100
    assert ds_health.verify_cover(s, d)["pct"] == 50
    assert ds_health.verify_cover(s, d, {(*DS_A, "empty")}) is None  # no group: nothing to say


def test_a_gc_is_said_only_when_its_last_success_is_two_intervals_old() -> None:
    def gc(days, **kw):
        d = ds(gc_interval_days=7, last_gc_end=NOW - timedelta(days=days))
        return ds_health.gc_state(state([], datastores=[d], **kw), d)

    assert gc(13) is None  # due since six days: the planner's business
    assert (gc(14)["level"], gc(14)["intervals"]) == ("warn", 2)
    assert gc(21)["level"] == "critical"
    assert gc(30, tasks=(task("gc"),)) is None  # one runs now
    never = ds(last_gc_end=None)
    assert ds_health.gc_state(state([], datastores=[never]), never) is None  # nothing to measure from
    held = gc(15, not_before={("gc", (*DS_A, "", "")): NOW + timedelta(hours=6)})
    assert held["retry"] == NOW + timedelta(hours=6)
    assert gc(15, not_before={("gc", (*DS_A, "", "")): NOW - timedelta(hours=6)})["retry"] is None


def test_the_gc_times_say_the_last_end_and_the_earliest_next_start() -> None:
    def times(days, mode="active", **kw):
        d = ds(gc_interval_days=7, last_gc_end=NOW - timedelta(days=days), mode=mode)
        return ds_health.gc_times(state([], datastores=[d], **kw), d)

    soon = times(5)
    assert soon["last"] == NOW - timedelta(days=5)
    assert (soon["next"], soon["due"]) == (NOW + timedelta(days=2), False)
    assert (times(8)["next"], times(8)["due"], times(8)["hold"]) == (None, True, None)  # waits for an idle moment
    back_off = times(8, not_before={("gc", (*DS_A, "", "")): NOW + timedelta(hours=6)})
    assert (back_off["next"], back_off["due"]) == (NOW + timedelta(hours=6), False)  # a failed one comes later
    running = times(8, tasks=(task("gc"),))
    assert (running["running"], running["next"], running["due"]) == (True, None, False)
    foreign = times(8, mode="dry_run")  # the PBS's own schedule starts it: only the last end is said
    assert (foreign["last"], foreign["next"], foreign["due"]) == (NOW - timedelta(days=8), None, False)
    never = ds(last_gc_end=None, mode="active")
    assert ds_health.gc_times(state([], datastores=[never]), never)["due"] is True


def test_the_chips_name_the_share_the_open_groups_with_their_guests_and_the_overdue_gc() -> None:
    from zoneinfo import ZoneInfo

    from app.i18n import set_language

    set_language("de")
    d = ds(verify_every_days=5, gc_interval_days=7, last_gc_end=NOW - 22 * DAY)
    snaps = {
        group(1): (snap(NOW - DAY, verified=NOW - timedelta(hours=2)),),
        group(3): (snap(NOW - 10 * DAY, verified=NOW - 9 * DAY), snap(NOW - 8 * DAY)),
    }
    health = ds_health.of_state(state([], datastores=[d], snaps=snaps), {(*DS_A, "")})[DS_A]
    data = {"guest_name": lambda place, grp: {"vm/3": "app-server"}.get(grp)}
    verify, gc = tv._health_chips(health, data, DS_A, "active", ZoneInfo("Europe/Berlin"), NOW)
    assert (verify["text"], verify["cls"]) == ("Verify 50 %", "")  # yellow: a late group
    assert verify["tip"].splitlines() == [
        "Verify ‖  ‖ 1 von 2 Gruppen aktuell",
        "app-server vm/3 · überfällig seit 24.11. 09:00",
    ]
    assert (gc["text"], gc["cls"]) == ("⚠ GC", "is-critical")
    assert gc["tip"].splitlines() == [
        "GC ‖  ‖ ",
        "Letzter erfolgreicher GC: 06.11. 21:00 (vor 22 Tagen, Intervall 7 Tage)",
        "Backup Sentinel startet ihn, sobald der Datastore frei ist.",
    ]
    # all verified, GC in time: the share alone, plain
    fine = replace(d, last_gc_end=NOW - DAY)
    health = ds_health.of_state(state([], datastores=[fine], snaps={group(1): snaps[group(1)]}), {(*DS_A, "")})[DS_A]
    (only,) = tv._health_chips(health, data, DS_A, "active", ZoneInfo("Europe/Berlin"), NOW)
    assert (only["text"], only["cls"]) == ("Verify 100 %", "is-muted")
    assert tv._health_chips(None, data, DS_A, "active", ZoneInfo("Europe/Berlin"), NOW) == []


def test_a_failure_with_a_newer_verified_snapshot_counts_as_covered() -> None:
    d = ds(verify_every_days=5)
    failed = replace(snap(NOW - 6 * DAY), verify_failed_at=NOW - 4 * DAY)
    cured = (failed, snap(NOW - 3 * DAY, verified=NOW - 2 * DAY), snap(NOW - timedelta(hours=3)))
    # the snapshot after the failed one is verified: the guest has a verified backup again, the planner waits
    # for the cadence - covered, no red chip
    cover = ds_health.verify_cover(state([], datastores=[d], snaps={group(1): cured}), d)
    assert (cover["ok"], cover["pct"], cover["level"], cover["open"]) == (1, 100, "", [])
    # only an OLDER snapshot is verified: the newest judged one failed - still failed
    older = (snap(NOW - 8 * DAY, verified=NOW - 2 * DAY), failed, snap(NOW - timedelta(hours=3)))
    cover = ds_health.verify_cover(state([], datastores=[d], snaps={group(1): older}), d)
    assert (cover["ok"], cover["level"], cover["open"][0]["status"]) == (0, "critical", "failed")
    # the failed snapshot is due again after a week: open since that moment, not since it was written
    again = (replace(snap(NOW - 12 * DAY), verify_failed_at=NOW - 8 * DAY), snap(NOW - 3 * DAY, verified=NOW - 2 * DAY))
    cover = ds_health.verify_cover(state([], datastores=[d], snaps={group(1): again}), d)
    assert (cover["ok"], cover["level"]) == (0, "")
    assert cover["open"] == [{"ns": "", "group": "vm/1", "since": NOW - DAY, "status": "open"}]
