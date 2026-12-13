"""The maintenance light of a PBS (pure: the last tick's state and plan)."""

import unittest
from datetime import UTC, datetime, timedelta

from app.services.conductor.light import pbs_light
from app.services.conductor.model import Action, Datastore, RestoreVerdict, State, Task

NOW = datetime(2026, 11, 29, 2, 0, tzinfo=UTC)
HOST = "pbs-a.example.de"
OTHER = "pbs-c.example.de"
DS = (HOST, "store-a")
DS_OTHER = (OTHER, "store-c")


def task(kind: str, ds=DS, **kw) -> Task:
    return Task(
        kind=kind,
        ds=ds,
        ns=kw.pop("ns", ""),
        group=kw.pop("group", "vm/100" if kind in ("backup", "verify", "prune") else ""),
        node="",
        src=kw.pop("src", None),
        started=kw.pop("started", NOW - timedelta(minutes=20)),
        ours=kw.pop("ours", False),
        **kw,
    )


def state(*tasks: Task, last_gc_end=None, mode="dry_run") -> State:
    gc_end = NOW - timedelta(days=1) if last_gc_end is None else last_gc_end
    return State(now=NOW, datastores=(Datastore(DS, mode, False, 7, 30, gc_end, True),), tasks=tuple(tasks))


class LightTests(unittest.TestCase):
    def test_green_when_nothing_runs_and_nothing_is_due(self) -> None:
        light = pbs_light(state(), [], HOST, NOW)
        self.assertEqual((light.color, light.lines, light.free_from), ("green", (), None))

    def test_green_ignores_tasks_of_another_pbs(self) -> None:
        self.assertEqual(pbs_light(state(task("gc", DS_OTHER)), [], HOST, NOW).color, "green")

    def test_yellow_for_verify_prune_backup(self) -> None:
        for kind in ("verify", "prune", "backup"):
            with self.subTest(kind=kind):
                light = pbs_light(state(task(kind)), [], HOST, NOW)
                self.assertEqual(light.color, "yellow")
                self.assertEqual([ln.kind for ln in light.lines], [kind])

    def test_red_for_sync_gc_restore(self) -> None:
        for kind in ("sync", "gc", "restore"):
            with self.subTest(kind=kind):
                extra = {"src": DS_OTHER} if kind == "sync" else {}
                light = pbs_light(state(task(kind, **extra)), [], HOST, NOW)
                self.assertEqual(light.color, "red")
                self.assertEqual(light.lines[0].since, NOW - timedelta(minutes=20))

    def test_red_beats_yellow_and_lines_are_ordered_by_cost(self) -> None:
        light = pbs_light(state(task("backup"), task("gc")), [], HOST, NOW)
        self.assertEqual(light.color, "red")
        self.assertEqual([ln.kind for ln in light.lines], ["gc", "backup"])

    def test_red_when_another_pbs_pulls_from_it(self) -> None:
        pull = task("sync", DS_OTHER, src=DS)
        light = pbs_light(state(pull), [], HOST, NOW)
        self.assertEqual(light.color, "red")
        self.assertEqual(light.lines[0].cost_key, "pulled")
        self.assertIn(OTHER, light.lines[0].what)
        # ... and the puller itself is just as busy
        self.assertEqual(pbs_light(state(pull), [], OTHER, NOW).color, "red")

    def test_due_within_the_hour_is_not_green(self) -> None:
        start = Action(kind="start_verify", ds=DS, group="vm/100")
        light = pbs_light(state(), [start], HOST, NOW)
        self.assertEqual(light.color, "yellow")
        self.assertEqual(light.lines[0].kind, "due_verify")
        self.assertEqual(pbs_light(state(), [Action(kind="start_verify", ds=DS_OTHER)], HOST, NOW).color, "green")
        # an abort is not something that starts
        self.assertEqual(pbs_light(state(), [Action(kind="abort", ds=DS, upid="x")], HOST, NOW).color, "green")

    def test_a_pull_planned_from_this_pbs_is_due(self) -> None:
        pull = Action(kind="start_sync", ds=DS_OTHER, src=DS)
        self.assertEqual(pbs_light(state(), [pull], HOST, NOW).color, "yellow")

    def test_a_gc_whose_interval_ends_within_the_hour_is_due(self) -> None:
        soon = NOW - timedelta(days=7) + timedelta(minutes=30)
        light = pbs_light(state(last_gc_end=soon), [], HOST, NOW)
        self.assertEqual((light.color, light.lines[0].kind), ("yellow", "due_gc"))
        later = NOW - timedelta(days=7) + timedelta(hours=2)
        self.assertEqual(pbs_light(state(last_gc_end=later), [], HOST, NOW).color, "green")
        # a datastore Backup Sentinel does not conduct says nothing about its GC
        self.assertEqual(pbs_light(state(last_gc_end=soon, mode="off"), [], HOST, NOW).color, "green")

    def test_free_from_only_with_an_estimate_for_every_running_task(self) -> None:
        gc = task("gc")
        self.assertIsNone(pbs_light(state(gc), [], HOST, NOW).free_from)
        light = pbs_light(state(gc), [], HOST, NOW, gc_est_s={DS: 3600})
        self.assertEqual(light.free_from, gc.started + timedelta(hours=1))
        light = pbs_light(state(gc, task("backup")), [], HOST, NOW, gc_est_s={DS: 3600})
        self.assertIsNone(light.free_from)

    # --- restore tests (stage 5) ---

    def test_a_startable_restore_test_is_due_and_yellow(self) -> None:
        v = RestoreVerdict(1, (*DS, "", "vm/100"), True, "restore_start", "dry_run", False)
        light = pbs_light(state(), [], HOST, NOW, restore=[v])
        self.assertEqual(light.color, "yellow")
        self.assertEqual(
            [(ln.kind, ln.what, ln.cost_key) for ln in light.lines], [("due_restore", "store-a | vm/100", "due")]
        )
        off = RestoreVerdict(2, (*DS, "", "vm/101"), True, "restore_not_conducted", "off", False)
        self.assertEqual(pbs_light(state(), [], HOST, NOW, restore=[off]).color, "green")  # not conducted: not shown
        other = RestoreVerdict(3, (*DS_OTHER, "", "vm/102"), True, "restore_start", "active", False)
        self.assertEqual(pbs_light(state(), [], HOST, NOW, restore=[other]).color, "green")  # another PBS

    def test_a_waiting_restore_test_is_listed_without_colour(self) -> None:
        v = RestoreVerdict(1, (*DS, "", "vm/100"), False, "restore_wait_gc_due", "active", True)
        light = pbs_light(state(), [], HOST, NOW, restore=[v])
        self.assertEqual(light.color, "green")
        self.assertEqual([(ln.kind, ln.cost_key) for ln in light.lines], [("wait_restore", "restore_wait_gc_due")])


if __name__ == "__main__":
    unittest.main()


def test_a_namespace_is_written_as_its_name_and_places_with_bars() -> None:
    from app.services.conductor import light

    assert light._ns("ns/a") == "a"
    assert light._ns("ns/a/ns/b") == "a/b"  # nested, as a task's worker id spells it
    assert light._ns("a") == "a" and light._ns("") == ""
    assert light._where(("pbs-a", "store-a"), "ns/a", "vm/100") == "store-a | a | vm/100"


def test_a_running_tasks_key_carries_the_namespace_as_its_name() -> None:
    from app.services.conductor import light

    _color, line = light._running_line(task("verify", ns="ns/a", group="vm/100"), DS[0])
    assert line.what == f"{DS[1]} | a | vm/100"
    assert line.key == (*DS, "a", "vm/100")  # the page finds the guest's name by it
