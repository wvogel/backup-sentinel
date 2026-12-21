"""A backup group is never shown without its guest's name where the name is known - and the name comes from the
group's place (PBS, datastore, namespace), never from the bare vmid."""

import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.i18n import set_language
from app.services import notifications
from app.services.conductor import guest_names, page
from app.services.conductor.light import LightLine
from app.web import activity

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)
A = ("pbs-a.example.de", "store-a", "one", "vm/100")
B = ("pbs-a.example.de", "store-a", "two", "vm/100")
OFF = ("pbs-b.example.de", "off", "", "vm/100")


def state(*guests, copies=()):
    return SimpleNamespace(guests=guests, copies=copies)


def guest(cid, vmid, target, offsite=None):
    return SimpleNamespace(cluster_id=cid, vmid=vmid, target=target, offsite=offsite)


NAMES = {1: {100: "web-one"}, 2: {100: "db-two"}}


class ByPlace(unittest.TestCase):
    def setUp(self) -> None:
        patch = mock.patch.object(guest_names, "of_cluster", side_effect=lambda cid: NAMES.get(cid, {}))
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_same_vmid_in_two_namespaces_is_two_guests(self) -> None:
        name = guest_names.by_place(state(guest(1, 100, A, OFF), guest(2, 100, B)))
        self.assertEqual(name(A), "web-one")
        self.assertEqual(name(B), "db-two")
        self.assertEqual(name(OFF), "web-one")  # the offsite copy is the guest's too
        self.assertIsNone(name(("pbs-a.example.de", "store-a", "three", "vm/100")))  # nobody's: no guessed name

    def test_the_places_are_kept_for_the_time_before_the_first_tick(self) -> None:
        """Right after an app start there is no tick yet: the names come from what the last tick kept."""
        kept: dict[str, str] = {}
        with (
            mock.patch.object(guest_names.db, "save_settings", side_effect=kept.update) as save,
            mock.patch.object(guest_names.db, "get_settings_dict", side_effect=lambda prefix="": dict(kept)),
            mock.patch.object(guest_names, "_saved", None),
            mock.patch("app.services.conductor.engine.last_state", return_value=None),
        ):
            seen = state(guest(1, 100, A, OFF), guest(2, 100, B))
            guest_names.remember(seen)
            guest_names.remember(seen)  # unchanged: nothing written again
            self.assertEqual(save.call_count, 1)
            name = guest_names.by_place()
            self.assertEqual((name(A), name(B), name(OFF)), ("web-one", "db-two", "web-one"))
            self.assertIsNone(name(("pbs-a.example.de", "store-a", "three", "vm/100")))

    def test_nothing_kept_and_no_tick_leaves_the_group_alone(self) -> None:
        with (
            mock.patch.object(guest_names.db, "get_settings_dict", side_effect=RuntimeError("no database")),
            mock.patch("app.services.conductor.engine.last_state", return_value=None),
        ):
            self.assertIsNone(guest_names.by_place()(A))

    def test_a_group_two_guests_claim_has_no_name(self) -> None:
        name = guest_names.by_place(state(guest(1, 100, A, OFF), copies=(guest(2, 100, B, OFF),)))
        self.assertIsNone(name(OFF))
        self.assertEqual(guest_names.labeller(state(guest(1, 100, A)))(A), "web-one vm/100")
        self.assertEqual(guest_names.labeller(state())(A), "vm/100")

    def test_a_guest_by_cluster_and_vmid(self) -> None:
        self.assertEqual(guest_names.guest_shown({100: "web-one"}, 100), "web-one (100)")
        self.assertEqual(guest_names.guest_shown({}, "100"), "100")


class Shown(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")

    def test_a_notification_names_the_guest_beside_group_or_vmid(self) -> None:
        self.assertEqual(notifications._with_guest("pbs/store/ns/vm/100", "web-one"), "pbs/store/ns/web-one vm/100")
        self.assertEqual(notifications._with_guest("cluster-a/100", "web-one"), "cluster-a/web-one (100)")
        self.assertEqual(notifications._with_guest("pbs/store", ""), "pbs/store")

    def test_the_activity_tooltip_names_the_guest_of_the_group_verified(self) -> None:
        def name(store, ns, group):
            return {("store-a", "one", "vm/100"): "web-one"}.get((store, ns, group))

        self.assertEqual(activity._guest_path("one/vm/100", "store-a", name), "one | web-one vm/100")
        self.assertEqual(activity._guest_path("vm/100", "store-a", name), "vm/100")  # another namespace: no name
        self.assertEqual(
            activity._guest_path("one/vm/100/2026-11-28T02:00:00Z", "store-a", name),
            "one | web-one vm/100 · 2026-11-28T02:00:00Z",
        )
        self.assertEqual(activity._guest_path("job-1", "store-a", name), "job-1")
        # as a worker id names a snapshot in a namespace (seen live): `ns/` markers, the time as 8 hex digits
        self.assertEqual(
            activity._guest_path("ns/one/vm/100/6B11AB8F", "store-a", name), "one | web-one vm/100 · 03.12. 18:49"
        )
        self.assertEqual(activity._namespace("ns/one/ns/two/vm/100"), ("one/two", True))
        self.assertEqual(activity._namespace("ns/one"), ("one", False))
        self.assertEqual(activity._namespace(""), ("", False))

    def test_a_cluster_sees_only_the_verifies_of_its_own_namespaces_on_a_shared_datastore(self) -> None:
        places = {("pbs-b", "store-b", "one"), ("pbs-a", "store-a", "")}

        def task(target, kind="verify", store="store-b", worker_type="verify"):
            return {"kind": kind, "store": store, "target": target, "worker_type": worker_type}

        def concerns(t):
            return activity.concerns(t, "pbs-b", places)

        self.assertTrue(concerns(task("ns/one/vm/100/6B11AB8F")))
        self.assertFalse(concerns(task("ns/two/vm/100/6B11AB8F")))  # another cluster's namespace
        self.assertFalse(concerns(task("vm/100")))  # the root namespace is not this cluster's here
        self.assertTrue(concerns(task("")))  # the whole datastore
        self.assertTrue(concerns(task("ns/one")) and not concerns(task("ns/two")))  # a whole namespace
        self.assertTrue(concerns(task("", kind="gc")))  # a GC works on the whole datastore
        self.assertTrue(concerns(task("ns/two/vm/100", store="store-x")))  # no place of the cluster there: shown
        self.assertTrue(activity.concerns(task("ns/two/vm/100"), "pbs-b", None))  # places unknown: shown
        # no place of the cluster on that datastore, but ANOTHER cluster's namespace: shown there, not here
        others = {("pbs-b", "store-x", "two")}
        self.assertFalse(activity.concerns(task("ns/two/vm/100", store="store-x"), "pbs-b", places, others))
        self.assertTrue(activity.concerns(task("ns/three/vm/100", store="store-x"), "pbs-b", places, others))
        self.assertTrue(activity.concerns(task("", store="store-x"), "pbs-b", places, others))  # whole datastore

    def test_the_places_of_the_other_clusters(self) -> None:
        found = state(guest(1, 100, ("pbs-a", "store-a", "one", "vm/100")),
                      guest(2, 100, ("pbs-a", "store-a", "two", "vm/100")))  # fmt: skip
        self.assertEqual(activity.cluster_places(1, found), {("pbs-a", "store-a", "one")})
        self.assertEqual(activity.cluster_places(1, found, others=True), {("pbs-a", "store-a", "two")})

    def test_the_start_page_asks_for_each_clusters_own_activity(self) -> None:
        html = Path("templates/dashboard.html").read_text(encoding="utf-8")
        self.assertIn('data-pbs-activity="{{ pbs.id }}@{{ cluster.cluster_id }}"', html)
        self.assertNotIn("cluster.id", html)  # a summary has no `id`: the key was "<pbs>@", unfiltered

    def test_the_light_names_the_guest(self) -> None:
        line = LightLine("verify", "store-a/one/vm/100", NOW, "verify", A)
        text = page._light_line(line, NOW, lambda key: "web-one vm/100")["text"]
        self.assertEqual(text, "Verify store-a/one/web-one vm/100")
        self.assertEqual(page._light_line(LightLine("gc", "store-a", NOW, "gc"), NOW, lambda key: "x")["text"],
                         "Garbage Collection auf store-a")  # fmt: skip

    def test_the_light_lays_a_task_out_in_columns(self) -> None:
        line = LightLine("verify", "store-a/one/vm/100", NOW - timedelta(minutes=7), "verify", A)
        cols = page._light_line(line, NOW, lambda key: "web-one vm/100", "pbs-a")["cols"]
        self.assertEqual((cols["kind"], cols["what"]), ("Verify", "pbs-a | store-a/one/web-one vm/100"))
        self.assertEqual((cols["duration"], cols["tone"]), ("7 min", "warning"))
        self.assertRegex(cols["at"], r"^\d\d:\d\d$")
        gc = page._light_line(LightLine("gc", "store-a", NOW, "gc"), NOW)["cols"]
        self.assertEqual((gc["kind"], gc["tone"]), ("GC", "critical"))
        due = page._light_line(LightLine("due_sync", "store-a", NOW, "due"), NOW)["cols"]
        self.assertEqual((due["kind"], due["at"], due["duration"], due["tone"]), ("Sync", "", "", "ok"))
        template = (Path(__file__).resolve().parents[1] / "templates" / "_conductor_light.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('class="light-rows"', template)
        self.assertNotIn("light-lines", template)
