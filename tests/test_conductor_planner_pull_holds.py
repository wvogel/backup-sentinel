"""Why a missing offsite copy is not being pulled (`planner.pull_holds`): what the Run tab says per active route.
Pure. Neutral names only."""

from datetime import timedelta

from conductor_factories import CYCLE_START, DS_A, DS_B, NOW, ds, guest, route, state, sync_task, vsnap

from app.services.conductor import planner

SNAP = NOW - timedelta(hours=5)


def build(guests, *, routes, offsite_snaps=(), last_sync=None, unverified=(), **kw):
    snaps = {}
    for g in guests:
        snaps[g.target] = [vsnap(SNAP, verified=None if g.vmid in unverified else NOW - timedelta(hours=1))]
    for g in offsite_snaps:
        snaps[g.offsite] = [vsnap(SNAP)]
    return state(guests, routes=tuple(routes), snaps=snaps, last_sync=last_sync or {},
                 datastores=(ds(DS_A, mode="active"), ds(DS_B, mode="active")), **kw)  # fmt: skip


def counts(s):
    return {(h["src"], h["dst"]): h["counts"] for h in planner.pull_holds(s)}


def test_a_current_copy_is_not_counted_and_a_due_one_starts_next() -> None:
    done, due = (guest(v, offsite=DS_B, route_id=1) for v in (100, 101))
    s = build([done, due], routes=[route(mode="active")], offsite_snaps=[done])
    assert counts(s) == {((*DS_A, ""), (*DS_B, "")): {"next": 1}}


def test_the_reasons_in_the_order_they_are_checked() -> None:
    cycle, raw, due = (guest(v, offsite=DS_B, route_id=1) for v in (100, 101, 102))
    last = {cycle.offsite: CYCLE_START + timedelta(hours=1)}
    s = build([cycle, raw, due], routes=[route(mode="active")], last_sync=last, unverified={101})
    assert counts(s)[((*DS_A, ""), (*DS_B, ""))] == {"not_pullable": 1, "next": 1}  # pulled this cycle: not owed
    closed = build([due], routes=[route(mode="active", window_open=False, window_end=None)])
    assert counts(closed)[((*DS_A, ""), (*DS_B, ""))] == {"window": 1}
    backed = build([due], routes=[route(mode="active")], not_before={("sync", due.offsite): NOW + timedelta(hours=1)})
    assert counts(backed)[((*DS_A, ""), (*DS_B, ""))] == {"backoff": 1}


def test_a_route_that_is_not_active_says_nothing() -> None:
    g = guest(100, offsite=DS_B, route_id=1)
    assert planner.pull_holds(build([g], routes=[route(mode="dry_run")])) == []


def test_a_running_pull_counts_as_running_while_its_unfinished_copy_is_listed() -> None:
    # Seen live: three pulls ran and the line said "1 running" - the listing showed the other two's unfinished
    # copies (same snapshot time), which counted as "copy is current".
    listed, fresh, due = (guest(v, offsite=DS_B, route_id=1) for v in (100, 101, 102))
    s = build([listed, fresh, due], routes=[route(mode="active")], offsite_snaps=[listed],
              tasks=(sync_task(100), sync_task(101)), pulls_per_direction={DS_A[0]: 3, DS_B[0]: 3})  # fmt: skip
    assert counts(s)[((*DS_A, ""), (*DS_B, ""))] == {"running": 2, "next": 1}
