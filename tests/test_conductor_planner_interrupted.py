"""Interrupted pulls (an own pull aborted at the window end, none completed since): resumed first, the
destination's GC waits for them (at most GC_HOLD_FOR_PULL_DAYS), and on a slow destination no verify starts that
would still run when the pull's window opens (pure)."""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DAY_START, DS_A, DS_B, NOW, ds, guest, kinds, route, state, task, vsnap

from app.services.conductor.planner import (
    GC_HOLD_FOR_PULL_DAYS,
    GC_WAITS_FOR_PULL,
    VERIFY_WAITS_FOR_PULL,
    plan,
    pull_waits,
)

DS_C = ("pbs-c", "store-c")
DONE = DAY_START + timedelta(minutes=30)
OTHER = (*DS_B, "", "vm/200")  # a group on the destination no guest writes: the one a verify would take
CLOSED = replace(route(window_open=False, window_end=None), next_open=NOW + timedelta(hours=4))


def sguest(vmid, *, route_id=1):
    return guest(vmid, ds=DS_A, offsite=DS_B, route_id=route_id)


def pullable(*guests):
    return {g.target: (vsnap(DONE - timedelta(days=1)), vsnap(DONE, verified=None)) for g in guests}


def pulls(actions):
    return [a.group for a in kinds(actions, "start_sync")]


def gcs(actions):
    return [a.ds for a in kinds(actions, "start_gc")]


def verifies(actions):
    return [(a.ds, a.group) for a in kinds(actions, "start_verify")]


# --- rule 1: interrupted pulls first, with the whole window ---


def test_an_interrupted_pull_goes_before_every_other_and_the_longest_waiting_first() -> None:
    guests = [sguest(100), sguest(101), sguest(102)]
    base = state(
        guests,
        datastores=[ds(DS_A, mode="off"), ds(DS_B, mode="off")],
        snaps=pullable(*guests),
        routes=(route(),),
        sync_est_s={guests[1].offsite: 600},  # the shortest known estimate: first without an interruption
    )
    assert pulls(plan(base)) == ["vm/101"]  # one line per PBS: the order decides
    one = replace(base, interrupted_pulls={guests[0].offsite: NOW - timedelta(days=1)})
    assert pulls(plan(one)) == ["vm/100"]
    two = replace(
        base,
        interrupted_pulls={guests[0].offsite: NOW - timedelta(days=1), guests[2].offsite: NOW - timedelta(days=3)},
    )
    assert pulls(plan(two)) == ["vm/102"]  # waiting longest


def test_an_interrupted_pull_takes_the_whole_window_although_its_estimate_does_not_fit() -> None:
    g = sguest(100)
    s = state(
        [g],
        datastores=[ds(DS_A, mode="off"), ds(DS_B, mode="off")],
        snaps=pullable(g),
        routes=(route(window_end=NOW + timedelta(hours=1), longest_window_s=8 * 3600),),
        sync_est_s={g.offsite: 5 * 3600},  # fits a window, but not the rest of this one
    )
    assert pulls(plan(s)) == []
    assert pulls(plan(replace(s, interrupted_pulls={g.offsite: NOW - timedelta(days=1)}))) == ["vm/100"]


# --- rule 2: no GC on the destination while an interrupted pull into it waits ---


def gc_state(first_abort, *, routes=(CLOSED,), last_sync=None):
    g = sguest(100)
    return state(
        [g],
        datastores=[ds(DS_A), ds(DS_B), ds(DS_C)],  # GC due everywhere (never ran)
        snaps=pullable(g),
        retention={},  # no prune in the way of a GC
        routes=routes,
        interrupted_pulls={} if first_abort is None else {g.offsite: first_abort},
        last_sync=last_sync or {},
    )


def test_gc_on_the_destination_waits_for_an_interrupted_pull_and_says_so() -> None:
    first = NOW - timedelta(days=2)
    s = gc_state(first)
    assert gcs(plan(s)) == [DS_A, DS_C]  # the source and another datastore are not held
    assert pull_waits(s) == [
        {"reason": GC_WAITS_FOR_PULL, "ds": DS_B, "group": (*DS_B, "", "vm/100"),
         "until": first + timedelta(days=GC_HOLD_FOR_PULL_DAYS)},
    ]  # fmt: skip
    assert gcs(plan(gc_state(None))) == [DS_A, DS_B, DS_C]
    assert pull_waits(gc_state(None)) == []


def test_a_gc_on_request_waits_for_the_interrupted_pull_too() -> None:
    from app.services.conductor import ds_health
    from app.services.conductor.planner import gc_hold

    first = NOW - timedelta(days=2)
    s = gc_state(first)
    asked = replace(ds(DS_B, last_gc_end=NOW - timedelta(days=1)), gc_requested_at=NOW - timedelta(minutes=5))
    s = replace(s, datastores=(ds(DS_A), asked, ds(DS_C)))
    assert gcs(plan(s)) == [DS_A, DS_C]
    assert gc_hold(s, DS_B) == "pull"
    times = ds_health.gc_times(s, asked)
    assert (times["wait"], times["hold"]) == ("pull", first + timedelta(days=GC_HOLD_FOR_PULL_DAYS))


def test_the_gc_hold_ends_after_fourteen_days_from_the_first_abort() -> None:
    almost = gc_state(NOW - timedelta(days=GC_HOLD_FOR_PULL_DAYS) + timedelta(minutes=1))
    assert DS_B not in gcs(plan(almost))
    over = gc_state(NOW - timedelta(days=GC_HOLD_FOR_PULL_DAYS))
    assert DS_B in gcs(plan(over))
    assert pull_waits(over) == []


def test_no_gc_hold_for_a_pull_no_longer_due_or_on_a_route_switched_off() -> None:
    first = NOW - timedelta(days=2)
    pulled = gc_state(first, last_sync={(*DS_B, "", "vm/100"): NOW - timedelta(hours=1)})  # pulled this cycle
    assert DS_B in gcs(plan(pulled))
    off = gc_state(first, routes=(replace(CLOSED, mode="off"),))
    assert DS_B in gcs(plan(off))


def test_a_held_gc_holds_no_verify_back() -> None:
    s = replace(gc_state(NOW - timedelta(days=2)), snaps={**gc_state(None).snaps, OTHER: (vsnap(DONE, verified=None),)})
    assert (DS_B, "vm/200") in verifies(plan(s))  # a due GC would have held it (fast datastore)


# --- rule 3: on a slow destination no verify of the PULL'S OWN GROUP that would still run when its window opens ---

MINE = (*DS_B, "", "vm/100")  # the group the interrupted pull writes into (an older copy waits for its verify)


def verify_state(*, slow=True, est=None, interrupted=True, tasks=(), routes=(CLOSED,), group=MINE):
    g = sguest(100)
    return state(
        [g],
        datastores=[ds(DS_A, mode="off"), ds(DS_B, slow=slow, last_gc_end=NOW - timedelta(days=1))],
        snaps={**pullable(g), group: (vsnap(DONE - timedelta(days=3), verified=None),)},
        routes=routes,
        tasks=tasks,
        interrupted_pulls={g.offsite: NOW - timedelta(days=1)} if interrupted else {},
        verify_est_s={} if est is None else {group: est},
    )


def test_a_verify_that_ends_before_the_window_opens_starts() -> None:
    s = verify_state(est=3600)  # 1 h + margin before the window in 4 h
    assert verifies(plan(s)) == [(DS_B, "vm/100")]
    assert pull_waits(s) == []


def test_a_verify_that_would_still_run_or_has_no_estimate_waits_and_says_so() -> None:
    from app.services.conductor.planner import verify_waits

    named = {"reason": VERIFY_WAITS_FOR_PULL, "ds": DS_B, "group": MINE, "until": CLOSED.next_open}
    # a long verify: the group's own wait for its pull names it ("verifies wait for the offsite pull")
    s = verify_state(est=4 * 3600)
    assert verifies(plan(s)) == [] and verify_waits(s) == {MINE: "pull"}
    # no estimate: it could block the window - the interrupted pull's hold names it
    s = verify_state(est=None)
    assert verifies(plan(s)) == [] and pull_waits(s) == [named]
    # without an interrupted pull, or on a fast destination, it starts as before
    assert verifies(plan(verify_state(est=None, interrupted=False))) == [(DS_B, "vm/100")]
    assert verifies(plan(verify_state(est=None, slow=False))) == [(DS_B, "vm/100")]


def test_the_verify_of_another_group_never_waits_for_an_interrupted_pull() -> None:
    # Seen live: every verify of a slow destination waited for one interrupted pull. Only the pull's own group
    # waits: one pull and a verify of another group run side by side.
    for est in (4 * 3600, None):
        s = verify_state(est=est, group=OTHER)
        assert verifies(plan(s)) == [(DS_B, "vm/200")]
        assert pull_waits(s) == []


def test_a_verify_waits_when_the_pulls_next_window_start_is_unknown() -> None:
    unknown = replace(CLOSED, next_open=None)
    assert verifies(plan(verify_state(est=60, routes=(unknown,)))) == []


def test_a_running_verify_on_the_slow_destination_is_never_aborted() -> None:
    running = task("verify", 200, ds_key=DS_B, upid="UPID:own:verify")
    actions = plan(verify_state(est=4 * 3600, tasks=[running]))
    assert kinds(actions, "abort") == []
    assert verifies(actions) == []


# --- the Run tab names both holds ---


def test_the_run_tab_names_a_gc_and_a_verify_held_for_an_interrupted_pull() -> None:
    from zoneinfo import ZoneInfo

    from app.i18n import set_language
    from app.services.conductor import timeline_view as tv

    lane = {"id": "ds:pbs-b/store-b", "kind": "datastore", "label": "pbs-b/store-b", "host": DS_B[0], "store": DS_B[1]}
    data = {"now": NOW, "since": NOW - tv.BACK, "until": NOW + tv.AHEAD, "lanes": [lane], "real": [], "virtual": [],
            "decisions": []}  # fmt: skip
    group = (*DS_B, "", "vm/100")
    holds = [
        {"reason": GC_WAITS_FOR_PULL, "ds": DS_B, "group": group, "until": NOW + timedelta(days=12)},
        {"reason": VERIFY_WAITS_FOR_PULL, "ds": DS_B, "group": group, "until": NOW + timedelta(hours=4)},
        {"reason": GC_WAITS_FOR_PULL, "ds": DS_C, "group": (*DS_C, "", "vm/1"), "until": NOW},  # not shown here
    ]
    set_language("en")
    try:
        info = tv.Info(cluster_id=1, cluster_mode="dry_run", pull_waits=holds)
        texts = [n["text"] for n in tv.build(data, info, {}, ZoneInfo("Europe/Berlin"))["notes"]]
    finally:
        set_language("de")
    assert [x for x in texts if "interrupted" in x] == [
        "GC waits: the interrupted sync of vm/100 into pbs-b | store-b is resumed first (at most until 10.12. 21:00).",
        "Verify on pbs-b | store-b waits: the interrupted sync of vm/100 goes first (sync window from 29.11. 01:00).",
    ]


# --- rule 4: a begun pull is finished with THE SAME snapshot: its source is not verified, neither end pruned ---

SRC = (*DS_A, "", "vm/100")
BEGUN = DONE - timedelta(days=2)  # the snapshot the pull was begun with (verified, the newest verified one)


def pin_state(*, begun=True, source=None, there=None, routes=(CLOSED,)):
    from app.services.conductor.model import Snap

    g = sguest(100)
    src = source or (vsnap(BEGUN - timedelta(days=5)), vsnap(BEGUN), vsnap(DONE, verified=None))
    off = there if there is not None else ((Snap(BEGUN, None, None, True),) if begun else ())
    return state(
        [g],
        datastores=[ds(DS_A, last_gc_end=NOW - timedelta(days=1)), ds(DS_B, last_gc_end=NOW - timedelta(days=1))],
        snaps={SRC: src, MINE: off},
        routes=routes,
    )


def prunes(actions):
    return [(a.ds, a.group) for a in kinds(actions, "prune")]


def test_the_source_of_a_begun_pull_is_not_verified_and_says_so() -> None:
    """Seen live 2026-12-08: between two nights of a 10 TiB pull the source's verify marked a newer snapshot;
    with transfer-last=1 and verified-only the third night began that one from its first volume."""
    from app.services.conductor.planner import verify_waits

    s = pin_state()
    assert (DS_A, "vm/100") not in verifies(plan(s)) and verify_waits(s)[SRC] == "pinned"
    # nothing begun at the target: the newer snapshot is verified as ever
    free = pin_state(begun=False)
    assert (DS_A, "vm/100") in verifies(plan(free)) and SRC not in verify_waits(free)


def pin(s, key):
    from app.services.conductor import planner

    return planner.pinned(planner._Ctx.build(s), key)


def test_neither_end_of_a_begun_pull_is_pruned_whatever_the_retention() -> None:
    s = pin_state()
    assert prunes(plan(s)) == [] and pin(s, SRC) == BEGUN and pin(s, MINE) == BEGUN
    # without the pin the destination's group would be pruned (a finished copy newer than its last prune)
    done = pin_state(there=(vsnap(BEGUN),))
    assert (DS_B, "vm/100") in prunes(plan(done)) and pin(done, SRC) is None and pin(done, MINE) is None


def test_the_pin_ends_with_a_lost_snapshot_holds_no_verify_beside_a_newer_verified_one_and_ends_after_its_days() -> (
    None
):
    from app.services.conductor.model import Snap
    from app.services.conductor.planner import PIN_DAYS, verify_waits

    # an unfinished snapshot OLDER than a finished copy is no begun pull (PBS will not resume it)
    old = pin_state(there=(Snap(BEGUN - timedelta(days=5), None, None, True), vsnap(BEGUN)))
    assert pin(old, SRC) is None
    # the source no longer has the snapshot: nothing to finish
    gone = pin_state(source=(vsnap(BEGUN - timedelta(days=5)), vsnap(DONE, verified=None)))
    assert pin(gone, SRC) is None
    # a newer snapshot is verified already (someone else's verify): holding the verify keeps nothing - the
    # ends stay unpruned all the same
    moved = pin_state(source=(vsnap(BEGUN), vsnap(DONE - timedelta(days=1)), vsnap(DONE, verified=None)))
    assert verify_waits(moved).get(SRC) != "pinned" and pin(moved, SRC) == BEGUN and prunes(plan(moved)) == []
    # a route that is off pulls nothing: no pin; nor after PIN_DAYS
    assert pin(pin_state(routes=(replace(CLOSED, mode="off"),)), SRC) is None
    late = replace(pin_state(), now=BEGUN + timedelta(days=PIN_DAYS, minutes=1))
    assert pin(late, SRC) is None and verify_waits(late).get(SRC) != "pinned"
