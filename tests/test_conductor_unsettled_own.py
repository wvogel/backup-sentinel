"""observer._unsettled_own: an own GC or verify that ended since the last tick keeps its slot until it is settled."""

from datetime import UTC, datetime, timedelta

import pytest

from app.services.conductor import observer
from app.services.conductor.model import Task

NOW = datetime(2026, 12, 19, 21, 30, tzinfo=UTC)
HOST, STORE, UPID = "pbs-a", "store-a", "UPID:pbs-a:1:gc"
ROW = {"id": 7, "kind": "gc", "pbs_host": HOST, "store": STORE, "ns": "", "grp": "", "upid": UPID,
       "started_at": NOW - timedelta(hours=1), "ended_at": None}  # fmt: skip
RUNNING = Task(
    kind="gc", ds=(HOST, STORE), ns="", group="", node="", src=None, started=ROW["started_at"], ours=True, upid=UPID
)


@pytest.fixture(autouse=True)
def _fresh():
    observer._unsettled_since.clear()
    yield
    observer._unsettled_since.clear()


def held(tasks, readable, now):
    return [(t.kind, t.ds) for t in observer._unsettled_own([ROW], tasks, readable, set(), now)[0]]


def test_a_gc_that_just_ended_keeps_its_slot_for_five_minutes() -> None:
    assert held([RUNNING], {HOST}, NOW) == []  # running: PBS lists it itself
    assert held([], {HOST}, NOW + timedelta(minutes=1)) == [("gc", (HOST, STORE))]
    assert held([], {HOST}, NOW + timedelta(minutes=6)) == [("gc", (HOST, STORE))]
    assert held([], {HOST}, NOW + timedelta(minutes=7)) == []  # a settle that fails longer holds nothing


def test_a_tick_that_could_not_read_the_pbs_does_not_start_the_clock() -> None:
    # Seen live (v4.33.0): one unreadable tick in the middle of a two-hour GC started the five minutes; when the
    # GC ended they were long over, nothing held its slot, and the same tick started the next GC.
    assert held([], set(), NOW) == []  # the PBS did not answer: nothing is known of the task
    assert held([RUNNING], {HOST}, NOW + timedelta(minutes=1)) == []
    assert held([], {HOST}, NOW + timedelta(hours=1)) == [("gc", (HOST, STORE))]  # ended now: held


def test_a_task_seen_running_again_starts_the_clock_anew() -> None:
    # A read that leaves the running task out once (a list cut short) is no end either.
    assert held([], {HOST}, NOW) == [("gc", (HOST, STORE))]
    assert held([RUNNING], {HOST}, NOW + timedelta(minutes=1)) == []
    assert held([], {HOST}, NOW + timedelta(hours=1)) == [("gc", (HOST, STORE))]
