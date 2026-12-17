"""A garbage collection on request ("GC jetzt"): the request makes the GC due at once and changes no other rule
(pure). Neutral names only."""

from datetime import timedelta

from conductor_factories import DS_A, NOW, ds, kinds, state, task

from app.services.conductor import ds_health, gc_request
from app.services.conductor.planner import gc_hold, plan

ASKED = NOW - timedelta(minutes=5)
RECENT = NOW - timedelta(days=1)  # the interval of 7 days has not passed
GC_KEY = ("gc", (*DS_A, "", ""))


def one(*, asked=ASKED, last=RECENT, mode="active", **kw):
    d = ds(last_gc_end=last, mode=mode, gc_requested_at=asked)
    return state([], datastores=[d], **kw), d


def starts(s):
    return [a.ds for a in kinds(plan(s), "start_gc")]


def test_a_request_is_open_for_24_hours_and_until_a_gc_ended_after_it() -> None:
    assert gc_request.open_request(None, RECENT, NOW) is None
    assert gc_request.open_request(ASKED, RECENT, NOW) == ASKED
    assert gc_request.open_request(ASKED, None, NOW) == ASKED
    assert gc_request.open_request(ASKED, ASKED + timedelta(minutes=2), NOW) is None  # fulfilled
    assert gc_request.open_request(NOW - timedelta(hours=24), RECENT, NOW) is None  # expired
    assert gc_request.open_request(NOW - timedelta(hours=23, minutes=59), RECENT, NOW) is not None


def test_a_requested_gc_starts_ahead_of_its_interval_on_an_idle_datastore() -> None:
    s, _d = one()
    assert starts(s) == [DS_A]
    assert gc_hold(s, DS_A) == ""
    quiet, _d = one(asked=None)
    assert starts(quiet) == []
    assert gc_hold(quiet, DS_A) == "not_due"


def test_every_other_rule_stays() -> None:
    for kind in ("backup", "sync", "verify", "restore"):
        busy, _d = one(tasks=(task(kind, 100),))
        assert starts(busy) == [], kind
        assert gc_hold(busy, DS_A) == kind
    running, _d = one(tasks=(task("gc"),))
    assert (starts(running), gc_hold(running, DS_A)) == ([], "running")
    failed, _d = one(not_before={GC_KEY: NOW + timedelta(hours=1)})
    assert (starts(failed), gc_hold(failed, DS_A)) == ([], "backoff")
    stopped, _d = one(global_stopped=True)
    assert (starts(stopped), gc_hold(stopped, DS_A)) == ([], "global_stop")
    paused, _d = one(global_pause_until=NOW + timedelta(hours=1))
    assert (starts(paused), gc_hold(paused, DS_A)) == ([], "global_pause")
    maintenance, _d = one(pbs_maintenance={DS_A[0]: NOW + timedelta(hours=1)})
    assert (starts(maintenance), gc_hold(maintenance, DS_A)) == ([], "pbs_maintenance")
    unread = state([], datastores=[ds(last_gc_end=RECENT, known=False, gc_requested_at=ASKED)])
    assert (starts(unread), gc_hold(unread, DS_A)) == ([], "unknown")
    assert gc_hold(one(mode="dry_run")[0], DS_A) == "not_active"
    assert gc_hold(one()[0], ("pbs-x", "nowhere")) == "not_active"


def test_the_gc_times_say_the_request_and_what_it_waits_for() -> None:
    s, d = one()
    times = ds_health.gc_times(s, d)
    assert (times["requested"], times["due"], times["next"], times["wait"]) == (ASKED, True, None, "")
    s, d = one(tasks=(task("verify", 100),))
    assert ds_health.gc_times(s, d)["wait"] == "verify"
    s, d = one(not_before={GC_KEY: NOW + timedelta(hours=2)})
    back_off = ds_health.gc_times(s, d)
    assert (back_off["next"], back_off["due"], back_off["wait"]) == (NOW + timedelta(hours=2), False, "backoff")
    s, d = one(asked=None)
    quiet = ds_health.gc_times(s, d)
    assert (quiet["requested"], quiet["wait"], quiet["next"]) == (None, None, RECENT + timedelta(days=7))
