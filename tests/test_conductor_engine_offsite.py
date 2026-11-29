"""Stage 4: the engine ticks while a route is active, and the executor gets only the pulls of active routes."""

from dataclasses import replace
from datetime import timedelta
from unittest import mock

from conductor_factories import DAY_START, DS_A, DS_B, cluster, ds, guest, route, state, vsnap

from app.services.conductor import engine, observer
from app.services.conductor.model import Action


def _state(mode):
    g = guest(100, ds=DS_A, offsite=DS_B, route_id=1)
    snaps = {g.target: (vsnap(DAY_START - timedelta(hours=2)),)}
    return state([g], clusters=[cluster(mode="dry_run")], datastores=[ds(DS_A, mode="off"), ds(DS_B, mode="off")],
                 snaps=snaps, routes=(route(mode=mode),))  # fmt: skip


def _tick(monkeypatch, st, *, routes_active, routes_dry_run=False):
    acted: list[list[Action]] = []
    monkeypatch.setattr(engine.db, "conductor_dry_run_active", lambda: False)
    monkeypatch.setattr(engine.db, "conductor_routes_dry_run", lambda: routes_dry_run)
    monkeypatch.setattr(engine.db, "conductor_active", lambda: False)
    monkeypatch.setattr(engine.db, "conductor_routes_active", lambda: routes_active)
    monkeypatch.setattr(engine.db, "finish_conductor_decisions", lambda *a: None)
    monkeypatch.setattr(engine.db, "trim_own_tasks", lambda *a: 0)

    class Lock:
        acquired = True

        def alive(self):
            return True

    class Ctx:
        def __enter__(self):
            return Lock()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(engine.db, "advisory_lock", lambda *a, **k: Ctx())
    engine.reset()
    with mock.patch.object(engine.observer, "observe_full", return_value=observer.Observation(st)):
        engine.tick(st.now, act=lambda actions, obs, now: acted.append(list(actions)))
    return acted


def test_the_tick_runs_while_only_a_route_is_active(monkeypatch) -> None:
    acted = _tick(monkeypatch, _state("active"), routes_active=True)
    assert [[(a.kind, a.group) for a in batch] for batch in acted] == [[("start_sync", "vm/100")]]
    assert _tick(monkeypatch, _state("active"), routes_active=False) == []  # no switch: no tick at all


def test_a_dry_run_route_hands_the_executor_nothing(monkeypatch) -> None:
    acted = _tick(monkeypatch, _state("dry_run"), routes_active=True)
    assert acted == [[]]
    st = replace(_state("active"), clusters=(cluster(mode="dry_run", stopped=True),))
    assert _tick(monkeypatch, st, routes_active=True) == [[]]


def test_a_route_alone_in_dry_run_starts_the_tick_and_its_dry_run(monkeypatch) -> None:
    from app.services.conductor import dryrun

    recorded = []
    monkeypatch.setattr(dryrun, "record", lambda obs, now: recorded.append(now))
    _tick(monkeypatch, _state("dry_run"), routes_active=False, routes_dry_run=True)
    assert recorded and engine.last() is not None
