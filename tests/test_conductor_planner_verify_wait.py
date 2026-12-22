"""A verify waits for a write of its group that is about to come (planner.verify_wait), pure tests.

The production case: a verify due at 17:24 that takes ~4.7 h, the group's backup due at 18:30 - one verify
after the backup covers both snapshots instead of two verifies reading nearly the same chunks.
Neutral names only.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.services.conductor import planner
from app.services.conductor.engine import real_state
from app.services.conductor.maintenance import Span
from app.services.conductor.model import Cluster, Snap, State
from app.services.conductor.simulator import World
from tests.conductor_factories import DS_A, DS_B, backup_task, ds, guest, kinds, node, route

# Times in UTC; the backup day starts 18:30, the night window ends 06:00.
YESTERDAY_1830 = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)
TODAY_0600 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
TODAY_1830 = datetime(2026, 12, 1, 18, 30, tzinfo=UTC)
TOMORROW_0600 = datetime(2026, 12, 2, 6, 0, tzinfo=UTC)
AT_1724 = datetime(2026, 12, 1, 17, 24, tzinfo=UTC)
LONG_S = 4 * 3600 + 43 * 60  # the group's last verify: 4 h 43 min
KEY = (*DS_A, "", "vm/101")
OFF_KEY = (*DS_B, "offsite", "vm/101")


def _cluster(now, *, mode="active", pause_until=None, stopped=False, maintenance=(), night_end=True):
    """The backup day that holds at `now` (start 18:30, night until 06:00)."""
    day_start = TODAY_1830 if now >= TODAY_1830 else YESTERDAY_1830
    return Cluster(
        id=1,
        mode=mode,
        day_start=day_start,
        week_start=datetime(2026, 11, 27, 18, 30, tzinfo=UTC),
        pause_until=pause_until,
        stopped=stopped,
        night_end=(day_start + timedelta(hours=11, minutes=30)) if night_end else None,
        maintenance=tuple(maintenance),
    )


def _snaps(*extra):
    """Two nights ago: verified; last night (18:36-19:10): not verified yet."""
    return (
        Snap(
            YESTERDAY_1830 - timedelta(days=1, minutes=-6), YESTERDAY_1830 - timedelta(hours=23), YESTERDAY_1830, True
        ),
        Snap(YESTERDAY_1830 + timedelta(minutes=6), YESTERDAY_1830 + timedelta(minutes=40), None, True),
        *extra,
    )


def _state(now, *, g=None, cluster_kw=None, snaps=None, est=LONG_S, tasks=(), nodes=None, **kw):
    g = g or guest(101)
    return State(
        now=now,
        clusters=(_cluster(now, **(cluster_kw or {})),),
        nodes=tuple(nodes or (node(),)),
        guests=(g,),
        datastores=(ds(last_gc_end=YESTERDAY_1830),),
        snaps={KEY: snaps if snaps is not None else _snaps()},
        tasks=tuple(tasks),
        verify_est_s={KEY: est} if est else {},
        **kw,
    )


def _verifies(state, key=KEY):
    return [a for a in kinds(planner.plan(state), "start_verify") if (*a.ds, a.ns, a.group) == key]


# --- the production case ---


def test_verify_due_before_tonights_backup_waits_for_it():
    st = _state(AT_1724)
    assert _verifies(st) == []
    assert planner.verify_waits(st) == {KEY: "backup"}


def test_verify_waits_while_the_backup_is_pending_in_the_night():
    # 18:45: the guest is due, its node busy with another guest's backup: the write is still to come
    st = _state(TODAY_1830 + timedelta(minutes=15), tasks=(backup_task(102),))
    assert _verifies(st) == []
    assert planner.verify_waits(st) == {KEY: "backup"}


def test_after_the_backup_one_verify_takes_both_snapshots():
    new = Snap(TODAY_1830 + timedelta(minutes=6), TODAY_1830 + timedelta(minutes=50), None, True)
    st = _state(TODAY_1830 + timedelta(hours=1), snaps=_snaps(new))
    [verify] = _verifies(st)
    # PBS's filter takes every snapshot not verified yet: last night's and tonight's, in one task
    assert verify.ignore_verified is True and verify.snapshots == ()
    assert planner.verify_waits(st) == {}


def test_a_verify_that_ends_well_before_the_backup_starts():
    st = _state(TODAY_1830 - timedelta(hours=6))  # 12:30 + 4 h 43 min + margin < 18:30
    assert len(_verifies(st)) == 1
    assert planner.verify_waits(st) == {}


def test_without_an_estimate_a_default_duration_is_assumed():
    assert _verifies(_state(TODAY_1830 - timedelta(minutes=80), est=0)) == []  # 1 h + 30 min margin reach 18:30
    assert len(_verifies(_state(TODAY_1830 - timedelta(minutes=100), est=0))) == 1


def test_a_very_long_verify_waits_at_most_the_lead_cap():
    days_long = 30 * 3600
    assert len(_verifies(_state(TODAY_1830 - timedelta(hours=8, minutes=1), est=days_long))) == 1
    assert _verifies(_state(TODAY_1830 - timedelta(hours=7, minutes=59), est=days_long)) == []


# --- never starve verify: no wait when the write is not going to happen soon ---


def _hourly():
    g = guest(101, cadence="hourly")
    return replace(g, plan=replace(g.plan, hourly_every=1, hourly_nightly=True))


@pytest.mark.parametrize(
    "why, kw",
    [
        ("hourly guest", {"g": _hourly()}),
        ("cluster off (foreign)", {"cluster_kw": {"mode": "off"}}),
        ("cluster paused", {"cluster_kw": {"pause_until": TODAY_1830 + timedelta(hours=2)}}),
        ("cluster stopped", {"cluster_kw": {"stopped": True}}),
        ("maintenance now", {"cluster_kw": {"maintenance": (Span(AT_1724 - timedelta(hours=1), TODAY_1830, ()),)}}),
        (
            "maintenance when the night starts",
            {"cluster_kw": {"maintenance": (Span(TODAY_1830 - timedelta(minutes=30), TOMORROW_0600, ()),)}},
        ),
        ("guest gone", {"g": replace(guest(101), gone=True)}),
        ("guest excluded", {"g": guest(101, backup=False)}),
        ("guest needs attention", {"g": guest(101, needs_attention=True)}),
        ("node offline", {"nodes": (node(online=False),)}),
    ],
)
def test_no_wait_when_the_backup_is_not_coming(why, kw):
    st = _state(AT_1724, **kw)
    assert len(_verifies(st)) == 1, why
    assert planner.verify_waits(st) == {}, why


def test_no_wait_while_a_failed_backup_is_in_its_retry_gap():
    now = TODAY_1830 + timedelta(minutes=40)
    held = {("backup", KEY): now + timedelta(minutes=30)}
    st = _state(now, g=guest(101, attempts=1), not_before=held)
    assert len(_verifies(st)) == 1
    assert planner.verify_waits(st) == {}


def test_a_pending_backup_holds_at_most_twelve_hours_after_the_day_started():
    # no night window: the guest stays due all day; something the planner cannot see keeps it from starting
    busy = (backup_task(102),)
    late = _state(TODAY_1830 + timedelta(hours=11, minutes=59), cluster_kw={"night_end": False}, tasks=busy)
    assert _verifies(late) == []
    over = _state(TODAY_1830 + timedelta(hours=12, minutes=1), cluster_kw={"night_end": False}, tasks=busy)
    assert len(_verifies(over)) == 1


def test_a_pending_backup_holds_no_longer_than_the_night_window():
    # 06:01: the night is over and the guest was not backed up; the next chance is 18:30 - far away
    st = _state(TOMORROW_0600 + timedelta(minutes=1), est=3600)
    assert len(_verifies(st)) == 1


def test_the_held_group_lets_another_group_verify():
    other = (*DS_A, "", "vm/102")
    st = _state(AT_1724)
    st = replace(st, snaps={**st.snaps, other: _snaps()})
    [verify] = kinds(planner.plan(st), "start_verify")
    assert verify.group == "vm/102"  # no guest: nothing to wait for


# --- dry run: the same rule; the real plan of a cluster in dry run waits for nothing ---


def test_dry_run_waits_exactly_like_active():
    st = _state(AT_1724, cluster_kw={"mode": "dry_run"})
    assert _verifies(st) == []
    assert planner.verify_waits(st) == {KEY: "backup"}
    assert len(_verifies(real_state(st))) == 1  # the real plan: the cluster is not conducted


# --- offsite: a pull namespace waits for the route's pull ---


def _offsite_state(now, *, window_open=False, next_open=TODAY_1830 + timedelta(hours=1), mode="active", **kw):
    g = guest(101, offsite=DS_B, offsite_ns="offsite", route_id=1)
    r = route(
        1,
        dst_ns="offsite",
        window_open=window_open,
        window_end=TOMORROW_0600 if window_open else None,
        mode=mode,
    )
    r = replace(r, next_open=None if window_open else next_open, cycle_start=YESTERDAY_1830 - timedelta(days=3))
    copy = Snap(YESTERDAY_1830 - timedelta(days=1, minutes=-6), YESTERDAY_1830 - timedelta(hours=23), None, True)
    st = _state(now, routes=(r,), **kw)
    snaps = {**st.snaps, OFF_KEY: (copy,)}
    return replace(
        st,
        guests=(g,),
        datastores=(ds(last_gc_end=YESTERDAY_1830), ds(DS_B, pull_namespaces=("offsite",), last_gc_end=YESTERDAY_1830)),
        snaps=snaps,
        verify_est_s={**st.verify_est_s, OFF_KEY: LONG_S},
    )


def test_offsite_verify_waits_for_the_chain_backup_then_pull():
    st = _offsite_state(AT_1724)
    assert _verifies(st, OFF_KEY) == []
    assert planner.verify_waits(st)[OFF_KEY] == "pull"


def test_offsite_verify_waits_for_a_snapshot_not_pulled_yet_inside_the_window():
    # 19:30: tonight's backup is done, last night's snapshot is still not copied, the window is open
    new = Snap(TODAY_1830 + timedelta(minutes=6), TODAY_1830 + timedelta(minutes=50), None, True)
    st = _offsite_state(TODAY_1830 + timedelta(hours=1), window_open=True, snaps=_snaps(new))
    assert _verifies(st, OFF_KEY) == []
    assert planner.verify_waits(st)[OFF_KEY] == "pull"


def test_offsite_verify_waits_for_a_pull_whose_aborted_attempt_left_an_unfinished_snapshot():
    # the unfinished snapshot an aborted pull left behind is no copy: the snapshot is still to be pulled
    new = Snap(TODAY_1830 + timedelta(minutes=6), TODAY_1830 + timedelta(minutes=50), None, True)
    st = _offsite_state(TODAY_1830 + timedelta(hours=1), window_open=True, snaps=_snaps(new))
    st = replace(st, snaps={**st.snaps, OFF_KEY: (*st.snaps[OFF_KEY], replace(new, ended=None))})
    assert _verifies(st, OFF_KEY) == []
    assert planner.verify_waits(st)[OFF_KEY] == "pull"


def test_offsite_verify_does_not_wait_for_a_route_that_is_off():
    st = _offsite_state(AT_1724, mode="off")
    assert len(_verifies(st, OFF_KEY)) == 1
    assert OFF_KEY not in planner.verify_waits(st)


def test_offsite_verify_does_not_wait_for_a_pull_in_back_off():
    st = _offsite_state(AT_1724, not_before={("sync", OFF_KEY): AT_1724 + timedelta(hours=6)})
    assert len(_verifies(st, OFF_KEY)) == 1


def test_offsite_verify_does_not_wait_when_everything_is_copied_and_no_backup_comes():
    st = _offsite_state(AT_1724)
    excluded = replace(st.guests[0], plan=replace(st.guests[0].plan, backup=False))  # no backup tonight
    st = replace(st, guests=(excluded,), snaps={**st.snaps, OFF_KEY: st.snaps[KEY]})  # every snapshot copied
    assert len(_verifies(st, OFF_KEY)) == 1


# --- the simulator: whole evening and night ---


def test_simulated_night_verifies_the_group_once_with_both_snapshots():
    start = datetime(2026, 12, 1, 16, 24, tzinfo=UTC)  # 17:24 Berlin
    w = World(start)
    w.add_cluster(1)
    w.add_node("pve-node-1")
    w.add_datastore(DS_A, last_gc_end=start, verify_snap_s=LONG_S)
    g = w.add_guest(101, "pve-node-1", DS_A, inc_s=600, full_s=3600)
    last_night = datetime(2026, 11, 30, 17, 36, tzinfo=UTC)
    w.add_snapshot(g.target, last_night - timedelta(days=1), last_night - timedelta(days=1, minutes=-10),
                   verified=last_night)  # fmt: skip
    w.add_snapshot(g.target, last_night, last_night + timedelta(minutes=10))
    w.last_prune[g.target] = start
    w.verify_est[g.target] = LONG_S
    w.run(start + timedelta(hours=20), step_s=60)

    verifies = [t for t in w.history if t.kind == "verify" and t.group == g.target]
    assert len(verifies) == 1
    backup = next(t for t in w.history if t.kind == "backup")
    assert verifies[0].start >= backup.end
    checked = {s for _, key, s, ok in w.verify_attempts if key == g.target and ok}
    assert len(checked) == 2  # last night's and tonight's snapshot, in that one task


def test_next_window_start_of_the_default_windows():
    from zoneinfo import ZoneInfo

    from app.services.conductor.settings import DEFAULT_WINDOWS, next_window_start

    berlin = ZoneInfo("Europe/Berlin")
    tuesday_noon = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)  # 12:00 Berlin
    assert next_window_start(DEFAULT_WINDOWS, tuesday_noon, berlin) == datetime(2026, 12, 1, 17, 30, tzinfo=UTC)
    saturday_noon = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)  # inside the weekend window: the next one is Monday's
    assert next_window_start(DEFAULT_WINDOWS, saturday_noon, berlin) == datetime(2026, 12, 7, 17, 30, tzinfo=UTC)
    assert next_window_start([], tuesday_noon, berlin) is None


# --- what stands between a group and its next verify (planner.verify_holds) ---


def test_the_hold_names_the_backup_a_verify_waits_for():
    assert planner.verify_holds(_state(AT_1724)) == {KEY: ("backup", None, 0)}


def test_a_group_that_may_start_now_is_next():
    assert planner.verify_holds(_state(TODAY_1830 - timedelta(hours=6))) == {KEY: ("next", None, 0)}


def test_a_back_off_names_its_moment():
    now = TODAY_1830 - timedelta(hours=6)
    until = now + timedelta(hours=1)
    st = _state(now, not_before={("verify", KEY): until})
    assert planner.verify_holds(st) == {KEY: ("backoff", until, 0)}
    assert _verifies(st) == []


def test_a_running_verify_of_the_group_is_said_as_running():
    from tests.conductor_factories import task

    now = TODAY_1830 - timedelta(hours=6)
    st = _state(now, tasks=(task("verify", 101),))
    assert planner.verify_holds(st)[KEY][0] == "running"


def test_a_group_with_nothing_open_owes_nothing():
    done = tuple(replace(s, verified=YESTERDAY_1830) for s in _snaps())
    assert planner.verify_holds(_state(TODAY_1830 - timedelta(hours=6), snaps=done)) == {}


# --- a verify that was cut off keeps the group's turn (State.verify_cut) ---


def _cut_state(cut: bool):
    """A cadence of 7 days. The group's verify an hour ago got through the newest snapshot and was cut off (a
    PBS shutdown): PBS has marked that one verified, the older one is still open."""
    now = TODAY_1830 - timedelta(hours=6)
    newest = Snap(
        YESTERDAY_1830 + timedelta(minutes=6), YESTERDAY_1830 + timedelta(minutes=40), now - timedelta(hours=1), True
    )
    older = Snap(YESTERDAY_1830 - timedelta(days=1, minutes=-6), YESTERDAY_1830 - timedelta(hours=23), None, True)
    st = _state(now, snaps=(older, newest), verify_cut=frozenset({KEY}) if cut else frozenset())
    return replace(st, datastores=(ds(last_gc_end=YESTERDAY_1830, verify_every_days=7),))


def test_without_the_cut_the_cadence_counts_from_the_snapshot_the_cut_run_got_through():
    from app.services.conductor import ds_health

    st = _cut_state(False)
    assert _verifies(st) == []  # "verified an hour ago": not its turn for a week - the open one waits
    assert ds_health.verify_cover(st, st.datastores[0])["pct"] == 100


def test_a_cut_verify_keeps_the_groups_turn_and_is_not_counted_as_covered():
    from app.services.conductor import ds_health

    st = _cut_state(True)
    assert len(_verifies(st)) == 1
    cover = ds_health.verify_cover(st, st.datastores[0])
    assert (cover["ok"], cover["all"], cover["pct"]) == (0, 1, 0)
    # open since the cut run verified its last snapshot (an hour ago) - not since "now", as the cadence counted
    # from that run would say, and not since the open snapshot's own day (with a cadence that is no delay)
    assert cover["open"][0]["since"] == st.now - timedelta(hours=1)
    assert cover["open"][0]["status"] == "open"
    assert planner.verify_holds(st) == {KEY: ("next", None, 0)}


def test_the_latest_ended_verify_of_a_group_decides_whether_it_was_cut():
    from app.services.conductor import observer

    def row(started, ended, ok, group="vm/101"):
        return {"kind": "verify", "host": DS_A[0], "store": DS_A[1], "ns": "", "group": group,
                "started": started, "ended": ended, "ok": ok}  # fmt: skip

    t0 = YESTERDAY_1830
    hour = timedelta(hours=1)
    assert observer.verify_cut([row(t0, t0 + hour, True), row(t0 + 2 * hour, t0 + 3 * hour, False)]) == {KEY}
    assert observer.verify_cut([row(t0, t0 + hour, False), row(t0 + 2 * hour, t0 + 3 * hour, True)]) == frozenset()
    assert observer.verify_cut([row(t0, t0 + hour, None)]) == {KEY}  # aborted: no result
    # the next try runs: not covered before it has ended OK
    assert observer.verify_cut([row(t0, t0 + hour, False), row(t0 + 2 * hour, None, None)]) == {KEY}
    assert observer.verify_cut([row(t0, None, None)]) == frozenset()  # a first verify, still running
    assert observer.verify_cut([row(t0, t0 + hour, False, group="")]) == frozenset()  # a job run names no group


def test_while_the_next_try_of_a_cut_group_runs_it_is_not_started_twice_and_not_covered():
    from app.services.conductor import ds_health
    from tests.conductor_factories import task

    st = replace(_cut_state(True), tasks=(task("verify", 101),))
    assert _verifies(st) == []
    assert planner.verify_holds(st)[KEY][0] == "running"
    assert ds_health.verify_cover(st, st.datastores[0])["pct"] == 0
