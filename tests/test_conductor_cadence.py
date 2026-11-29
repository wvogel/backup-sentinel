"""The hourly cadence "every N hours within a daily window" (stage 3, D1-D3): slots, validation, the planner's
rules and a simulated day. Neutral names only."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import conductor_factories as f
import pytest
from conductor_factories import DS_A, guest, snap, started

from app.services.conductor import cadence, validate
from app.services.conductor import settings as chain
from app.services.conductor.model import Cluster
from app.services.conductor.planner import hourly_due, is_due, night_due, plan
from app.services.conductor.simulator import World
from app.services.conductor.validate import Invalid

BERLIN = ZoneInfo("Europe/Berlin")
DAY = date(2026, 12, 1)  # a Tuesday, CET (UTC+1)


def _utc(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=BERLIN).astimezone(UTC)


# --- slots (pure) ---


def test_slots_every_three_hours_from_seven():
    assert cadence.slots(DAY, BERLIN, 3, "07:00", "19:00") == [_utc(7), _utc(10), _utc(13), _utc(16)]  # 19 excluded


def test_slot_coalesces_missed_slots():
    # 07:00 and 09:00 passed unseen: at 10:30 the latest slot (09:00 with N=2... here 09:00) is the one that counts
    assert cadence.hourly_slot(_utc(10, 30), BERLIN, 2, "07:00", "19:00") == _utc(9)
    assert cadence.hourly_slot(_utc(11, 0), BERLIN, 2, "07:00", "19:00") == _utc(11)


def test_no_slot_outside_the_window():
    assert cadence.hourly_slot(_utc(6, 59), BERLIN, 1, "07:00", "19:00") is None
    assert cadence.hourly_slot(_utc(19, 0), BERLIN, 1, "07:00", "19:00") is None
    assert cadence.hourly_slot(_utc(23, 0), BERLIN, 1, "07:00", "19:00") is None
    assert cadence.hourly_slot(_utc(18, 59), BERLIN, 12, "07:00", "19:00") == _utc(7)


def test_slots_across_a_dst_change_stay_on_the_wall_clock():
    spring = date(2026, 3, 29)  # Europe/Berlin: 02:00 -> 03:00
    found = cadence.slots(spring, BERLIN, 4, "07:00", "19:00")
    assert [s.astimezone(BERLIN).hour for s in found] == [7, 11, 15]
    assert found[0] == datetime(2026, 3, 29, 5, 0, tzinfo=UTC)  # CEST: UTC+2
    assert cadence.slots(date(2026, 3, 28), BERLIN, 4, "07:00", "19:00")[0] == datetime(2026, 3, 28, 6, tzinfo=UTC)


# --- validation and settings ---


def test_n_and_window_are_validated():
    assert validate.hourly_every("1") == 1 and validate.hourly_every("12") == 12
    for bad in ("0", "13", "x", ""):
        with pytest.raises(Invalid):
            validate.hourly_every(bad)
    assert validate.hourly_window("7:00", "19:00") == ("07:00", "19:00")
    for start, end in (("19:00", "07:00"), ("07:00", "07:00")):
        with pytest.raises(Invalid):
            validate.hourly_window(start, end)
    assert "hourly" in validate.CADENCES


def test_the_plan_carries_n_and_the_nightly_flag():
    cluster = {"default_storage": "pbs-a"}
    hourly = chain.resolve_guest({}, {"c_cadence": "hourly", "c_hourly_every": 3, "c_hourly_nightly": False}, cluster,
                                 None, {"pbs-a"})  # fmt: skip
    assert (hourly.cadence, hourly.hourly_every, hourly.hourly_nightly) == ("hourly", 3, False)
    default = chain.resolve_guest({}, {"c_cadence": "hourly"}, cluster, None, {"pbs-a"})
    assert (default.hourly_every, default.hourly_nightly) == (1, True)
    daily = chain.resolve_guest({}, {"c_cadence": "daily", "c_hourly_every": 3}, cluster, None, {"pbs-a"})
    assert daily.hourly_every is None
    assert chain.resolve_cluster_value("hourly_start", None, {}).value == "07:00"
    assert chain.resolve_cluster_value("hourly_end", {"hourly_end": "18:00"}, {}).value == "18:00"


def test_an_hourly_guest_resolves_its_retention_like_a_daily_one():
    ns = {"retention_daily": {"keep-hourly": 12, "keep-daily": 30}, "retention_weekly": {"keep-weekly": 4}}
    assert chain.resolve_retention(None, "hourly", ns, pull_target=False) == {"keep-hourly": 12, "keep-daily": 30}


# --- the planner (pure) ---

NOON = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)  # Sunday 12:00 Berlin: daytime
NIGHT_DAY_START = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)  # the backup day began Saturday 18:30
NIGHT_END = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)  # ... its night ended Sunday 07:00


def hourly(vmid=100, node="pve-node-1", *, every=2, nightly=True, slot=None, **kw):
    g = guest(vmid, node, cadence="hourly", **kw)
    return replace(g, plan=replace(g.plan, hourly_every=every, hourly_nightly=nightly), hourly_slot=slot)


def day_cluster(**kw):
    return Cluster(id=1, mode="active", day_start=NIGHT_DAY_START, week_start=NIGHT_DAY_START - timedelta(days=1),
                   pause_until=None, stopped=False, night_end=NIGHT_END, **kw)  # fmt: skip


def day_state(guests, now=NOON, **kw):
    return replace(f.state(guests, datastores=(f.ds(DS_A, mode="off"),), clusters=(day_cluster(),), **kw), now=now)


def test_an_hourly_guest_is_due_at_its_slot_and_not_again_until_the_next():
    slot = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)  # 11:00 local
    g = hourly(slot=slot)
    night = {g.target: (snap(NIGHT_DAY_START + timedelta(hours=2)),)}  # the nightly backup is done
    actions = plan(day_state([g], snaps=night))
    assert started(actions) == [("pve-node-1", "vm/100")] and actions[0].reason == "due_hourly"
    done = {g.target: (*night[g.target], snap(slot + timedelta(minutes=10)))}
    assert not hourly_due(g, done[g.target]) and plan(day_state([g], snaps=done)) == []
    nxt = replace(g, hourly_slot=slot + timedelta(hours=2))
    assert hourly_due(nxt, done[g.target])


def test_a_daily_guest_still_waits_for_the_night():
    g = guest(100)
    assert plan(day_state([g])) == []  # due by the daily rule, but outside the night window


def test_hourly_without_nightly_is_not_backed_up_at_night():
    g = hourly(nightly=False, slot=None)
    at_night = replace(day_state([g]), now=NIGHT_DAY_START + timedelta(hours=1))
    assert not night_due(g, (), day_cluster()) and not is_due(g, (), day_cluster())
    assert plan(at_night) == []


def test_hourly_with_nightly_gets_the_nightly_backup():
    g = hourly(nightly=True, slot=None)
    actions = plan(replace(day_state([g]), now=NIGHT_DAY_START + timedelta(hours=1)))
    assert started(actions) == [("pve-node-1", "vm/100")] and actions[0].reason == "due_daily"


def test_hourly_due_sorts_before_daily_due():
    at = NIGHT_DAY_START + timedelta(minutes=15)  # 18:45: the window and the night overlap
    h = hourly(100, slot=at - timedelta(minutes=45), inc=3 * 3600, nightly=False)
    d = guest(101, "pve-node-2", inc=60)
    one_slot = [f.backup_task(900, "pve-node-9", cluster_id=2)]
    actions = plan(replace(day_state([h, d], tasks=one_slot), now=at))
    assert started(actions) == [("pve-node-1", "vm/100")]


def test_an_open_run_is_not_started_twice():
    slot = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    g = hourly(slot=slot)
    assert plan(day_state([g], open_backup_groups=frozenset({g.target}))) == []  # its nightly one is not settled
    running = f.backup_task(100, "pve-node-1", cluster_id=1)
    assert plan(day_state([g], tasks=[running])) == []


def test_one_backup_per_node_also_for_hourly_runs():
    slot = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    a, b = hourly(100, slot=slot), hourly(101, slot=slot)
    assert len(started(plan(day_state([a, b])))) == 1


def test_an_hourly_slot_does_not_hold_a_slow_datastores_verify_back():
    """The slow-datastore rule (no new verify while the night's backups flow) is not triggered by hourly runs: an
    hourly guest due by its slot that cannot start (its node is busy) does not hold verifies back all day."""
    at = NIGHT_DAY_START + timedelta(minutes=20)  # in the night window and the daytime window
    g = hourly(slot=at - timedelta(minutes=20), nightly=False)
    other = guest(200, "pve-node-2", ns="other")
    snaps = {
        other.target: (snap(NIGHT_DAY_START + timedelta(minutes=10)),),  # a backup ended 10 min ago: flow
        ("pbs-a", "store-a", "", "vm/300"): (snap(NIGHT_DAY_START - timedelta(days=1)),),  # to verify
    }
    busy = [f.backup_task(900, "pve-node-1", ds_key=f.DS_B, cluster_id=1)]  # g's node runs another backup
    store = f.ds(DS_A, slow=True, last_gc_end=at)
    st = replace(f.state([g, other], datastores=(store,), clusters=(day_cluster(),), snaps=snaps, tasks=busy), now=at)
    assert hourly_due(g, ()) and not night_due(g, (), day_cluster())
    assert "start_verify" in {a.kind for a in plan(st)}
    # the same guest due by the night's rule (nightly on) holds the verify, as before
    nightly = replace(g, plan=replace(g.plan, hourly_nightly=True))
    st2 = replace(st, guests=(nightly, other))
    assert "start_verify" not in {a.kind for a in plan(st2)}


# --- a simulated day ---


def _day_world(every, nightly=True):
    start = datetime(2026, 11, 30, 5, 0, tzinfo=UTC)  # Monday 06:00 Berlin
    w = World(start)
    w.add_cluster(1, night_end="07:00")
    w.add_node("pve-node-1")
    w.add_datastore(DS_A, last_gc_end=start - timedelta(days=1))
    w.add_guest(100, "pve-node-1", DS_A, inc_s=600, full_s=3600, cadence="hourly", hourly_every=every,
                hourly_nightly=nightly)  # fmt: skip
    w.add_guest(101, "pve-node-1", DS_A, inc_s=600, full_s=3600)
    w.seed()
    return w


@pytest.mark.parametrize(("every", "slots"), [(2, [7, 9, 11, 13, 15, 17]), (12, [7])])
def test_a_simulated_day_backs_up_at_the_slots(every, slots):
    w = _day_world(every)
    w.run(datetime(2026, 11, 30, 17, 0, tzinfo=UTC), step_s=60)  # until 18:00 Berlin
    ours = sorted((i for i in w.intervals() if i.kind == "backup" and i.ours), key=lambda i: i.start)
    hours = [i.start.astimezone(BERLIN).hour for i in ours if i.group[3] == "vm/100"]
    assert hours == slots  # one run per slot, never more
    assert not [i for i in ours if i.group[3] == "vm/101"]  # the daily guest waits for the night
    for a in ours:  # never two of one guest at once, one per node
        for b in ours:
            if a is not b and a.start < (b.end or w.now) and b.start < (a.end or w.now):
                assert a.node != b.node


# --- the observer's part (pure helpers) ---


def test_the_observer_fills_the_slot_from_the_clusters_window():
    from app.services.conductor import observer

    plan = replace(guest(100).plan, cadence="hourly", hourly_every=3)
    at = _utc(14, 30)
    assert observer.hourly_slot(plan, {"hourly_start": "07:00", "hourly_end": "19:00"}, BERLIN, at) == _utc(13)
    assert observer.hourly_slot(plan, {"hourly_start": "08:00", "hourly_end": "12:00"}, BERLIN, at) is None
    assert observer.hourly_slot(plan, {}, BERLIN, at) == _utc(13)  # the built-in 07:00-19:00
    assert observer.hourly_slot(guest(100).plan, {}, BERLIN, at) is None  # a daily guest has none


def test_daytime_failures_are_no_attempts_of_the_night():
    """A failed hourly run in the day neither counts as an attempt of the night nor marks the guest."""
    from app.services.conductor import observer

    night_start, night_end = _utc(18, 30, date(2026, 11, 30)), _utc(7)
    rows = [
        {"cluster_id": 1, "vmid": 100, "ok": False, "ended_at": _utc(9, 5), "detail": "job errors",
         "started_at": _utc(9), "upid": "UPID:a"},
        {"cluster_id": 1, "vmid": 100, "ok": False, "ended_at": _utc(11, 5), "detail": "job errors",
         "started_at": _utc(11), "upid": "UPID:b"},
    ]  # fmt: skip
    night = observer._failure_counts([], rows, {1: night_start}, {1: night_end}, _utc(12))
    day = observer._failure_counts([], rows, {1: night_end}, {}, _utc(12))
    assert night == {} and day == {(1, 100): 2}
