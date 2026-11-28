"""The readiness checklist of the Run tab: every check on its own with patched
fetchers (never a real server), the isolation of the checks, the cache, the
view model and the fragment route (the route tests are DB-gated)."""

import os
import unittest
from dataclasses import replace
from unittest import mock

from app.i18n import set_language
from app.services.api_client import APIError
from app.services.conductor import readiness
from app.services.conductor.readiness import Check, Context, Pbs

TOKEN = "sentinel@pbs!conductor"
HOST_A = "pbs-a.example.de"
HOST_C = "pbs-c.example.de"


def conn(cid: int, host: str, token: str = TOKEN) -> dict:
    return {
        "id": cid,
        "name": f"conn-{cid}",
        "api_url": f"https://{host}:8007",
        "api_token_id": token,
        "api_token_secret": "secret",
    }


def route(rid: int = 1, remote: str = "remote-a", dst_ns: str = "") -> dict:
    return {
        "id": rid,
        "label": "Vault One/store-a → Vault Two/store-c",
        "src_host": HOST_A,
        "src_store": "store-a",
        "src_ns": "",
        "dst_host": HOST_C,
        "dst_store": "store-c",
        "dst_ns": dst_ns,
        "remote_name": remote,
    }


def context(**over) -> Context:
    base = Context(
        cluster={
            "id": 1,
            "name": "A",
            "slug": "a",
            "api_url": "https://pve-a.example.de:8006",
            "api_user": "sentinel@pve",
            "token_id": "bs",
            "token_secret": "secret",
        },
        mode="dry_run",
        nodes=("node-a", "node-b"),
        pbs=(Pbs(HOST_A, "Vault One", (conn(1, HOST_A),), ("store-a",)),),
        pbs_storages=("pbs-a",),
        fleecing=(),
        routes=(),
        ds_modes={(HOST_A, "store-a"): "dry_run"},
        guests=3,
        problems=(),
        vmids=frozenset({100, 101, 102}),
        jobs=(),
        not_ready=frozenset(),
    )
    return replace(base, **over)


class Remote:
    """What PVE and PBS answer: path (permissions: path + '?' + the asked path) → data or an error."""

    def __init__(self, pbs: dict | None = None, pve: dict | None = None):
        self.pbs_data = pbs or {}
        self.pve_data = pve or {}
        self.calls: list[tuple[str, str]] = []

    @staticmethod
    def _key(path: str, query: dict | None) -> str:
        return path + (f"?{query['path']}" if query and "path" in query else "")

    def _answer(self, table: dict, kind: str, path: str, query: dict | None):
        key = self._key(path, query)
        self.calls.append((kind, key))
        if key not in table:
            raise APIError(f"{kind} API returned HTTP 404 for {path}")
        value = table[key]
        if isinstance(value, Exception):
            raise value
        return value

    def pbs(self, conn_row, path, query=None):
        return self._answer(self.pbs_data, "pbs", path, query)

    def pve(self, cluster, path, query=None):
        return self._answer(self.pve_data, "pve", path, query)


def run(ctx: Context, remote: Remote | None = None, **patches) -> list[Check]:
    remote = remote or Remote()
    defaults = {
        "_pbs_get": remote.pbs,
        "_pve_get": remote.pve,
        "may_list_all_tasks": lambda c, **kw: True,
        "running_backups": lambda cluster, nodes: ({}, set()),
    }
    stack = [mock.patch.object(readiness, name, value) for name, value in {**defaults, **patches}.items()]
    for patch in stack:
        patch.start()
    try:
        return readiness.run_checks(ctx)
    finally:
        for patch in stack:
            patch.stop()


def of(checks: list[Check], kind: str) -> list[Check]:
    return [c for c in checks if c.key.split(":")[0] == kind]


def one(checks: list[Check], kind: str) -> Check:
    found = of(checks, kind)
    assert len(found) == 1, found
    return found[0]


def version(release: str) -> dict:
    return {"version": release, "release": "1", "repoid": "abc"}


HEALTHY_PVE = {
    "/version": version("9.0.3"),
    "/access/permissions?/": {"/": {"Sys.Modify": 1}},
    "/access/permissions?/vms": {"/vms": {"VM.Backup": 1}},
    "/access/permissions?/storage/pbs-a": {"/storage/pbs-a": {"Datastore.AllocateSpace": 1, "Datastore.Allocate": 1}},
    "/storage": [{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-all=1"}],
}
HEALTHY_PBS = {
    "/version": version("4.0.1"),
    "/access/permissions?/datastore/store-a": {"/datastore/store-a": {"Datastore.Modify": 1, "Datastore.Verify": 1}},
}


def healthy() -> Remote:
    return Remote(dict(HEALTHY_PBS), dict(HEALTHY_PVE))


class PbsReachable(unittest.TestCase):
    def test_reachable_with_its_token(self) -> None:
        check = one(run(context(), healthy()), "pbs_reachable")
        self.assertIs(check.ok, True)
        self.assertIn("Vault One", check.title)
        self.assertIn("4.0.1", check.detail)

    def test_one_line_per_physical_pbs(self) -> None:
        second = Pbs(HOST_C, "Vault Two", (conn(2, HOST_C),), ("store-c",))
        ctx = context(pbs=(context().pbs[0], second))
        remote = healthy()
        remote.pbs_data["/version"] = version("4.0.1")
        found = of(run(ctx, remote), "pbs_reachable")
        self.assertEqual(len(found), 2)
        self.assertTrue(any("Vault Two" in c.title for c in found))

    def test_unreachable_is_missing_with_the_reason(self) -> None:
        remote = healthy()
        remote.pbs_data["/version"] = APIError("PBS API request failed for /version: timed out")
        check = one(run(context(), remote), "pbs_reachable")
        self.assertIs(check.ok, False)
        self.assertIn("timed out", check.detail)
        self.assertTrue(check.fix)

    def test_without_a_token_it_is_missing(self) -> None:
        ctx = context(pbs=(Pbs(HOST_A, "Vault One", (), ("store-a",)),))
        check = one(run(ctx, healthy()), "pbs_reachable")
        self.assertIs(check.ok, False)


class PbsTasks(unittest.TestCase):
    def test_may_list_all_tasks(self) -> None:
        self.assertIs(one(run(context(), healthy()), "pbs_tasks").ok, True)

    def test_without_sys_audit_the_datastores_are_not_planned(self) -> None:
        checks = run(context(), healthy(), may_list_all_tasks=lambda c, **kw: False)
        check = one(checks, "pbs_tasks")
        self.assertIs(check.ok, False)
        self.assertIn("Sys.Audit", check.detail)
        self.assertIn("/system/tasks", check.detail)

    def test_the_first_registration_that_may_is_enough(self) -> None:
        two = Pbs(HOST_A, "Vault One", (conn(1, HOST_A), conn(2, HOST_A)), ("store-a",))
        allowed = {1: False, 2: True}
        checks = run(context(pbs=(two,)), healthy(), may_list_all_tasks=lambda c, **kw: allowed[c["id"]])
        self.assertIs(one(checks, "pbs_tasks").ok, True)

    def test_unknown_when_the_pbs_cannot_be_asked(self) -> None:
        def broken(c, **kw):
            raise APIError("PBS API request failed for /access/permissions: timed out")

        check = one(run(context(), healthy(), may_list_all_tasks=broken), "pbs_tasks")
        self.assertIsNone(check.ok)
        self.assertIn("timed out", check.detail)


class RunningBackups(unittest.TestCase):
    def test_readable_on_every_online_node(self) -> None:
        check = one(run(context(), healthy()), "pve_running")
        self.assertIs(check.ok, True)
        self.assertIn("2", check.detail)

    def test_a_node_that_cannot_be_read_is_named(self) -> None:
        check = one(run(context(), healthy(), running_backups=lambda c, n: ({}, {"node-b"})), "pve_running")
        self.assertIs(check.ok, False)
        self.assertIn("node-b", check.detail)
        self.assertNotIn("node-a", check.detail)

    def test_no_online_node_cannot_be_determined(self) -> None:
        self.assertIsNone(one(run(context(nodes=()), healthy()), "pve_running").ok)

    def test_a_failing_read_cannot_be_determined(self) -> None:
        def broken(cluster, nodes):
            raise APIError("PVE API request failed")

        self.assertIsNone(one(run(context(), healthy(), running_backups=broken), "pve_running").ok)


class GuestTargets(unittest.TestCase):
    def test_all_resolve(self) -> None:
        check = one(run(context(), healthy()), "guest_targets")
        self.assertIs(check.ok, True)
        self.assertIn("3", check.detail)

    def test_guests_with_a_problem_are_named(self) -> None:
        ctx = context(problems=(("web (100)", "no_default_target"), ("db (101)", "unknown_storage")))
        check = one(run(ctx, healthy()), "guest_targets")
        self.assertIs(check.ok, False)
        self.assertIn("web (100)", check.detail)
        self.assertIn("db (101)", check.detail)

    def test_at_most_ten_names_then_a_count(self) -> None:
        ctx = context(problems=tuple((f"guest{i}", "no_default_target") for i in range(14)))
        detail = one(run(ctx, healthy()), "guest_targets").detail
        self.assertIn("guest9", detail)
        self.assertNotIn("guest10", detail)
        self.assertIn("+4", detail)


class Modes(unittest.TestCase):
    def test_dry_run_everywhere_is_ready(self) -> None:
        check = one(run(context(), healthy()), "modes")
        self.assertIs(check.ok, True)
        self.assertIn("store-a", check.detail)

    def test_an_off_datastore_is_named(self) -> None:
        check = one(run(context(ds_modes={(HOST_A, "store-a"): "off"}), healthy()), "modes")
        self.assertIs(check.ok, False)
        self.assertIn("store-a", check.detail)

    def test_the_cluster_off_is_not_ready(self) -> None:
        self.assertIs(one(run(context(mode="off"), healthy()), "modes").ok, False)


class VerifyReady(unittest.TestCase):
    def test_listed(self) -> None:
        self.assertIs(one(run(context(), healthy()), "verify_ready").ok, True)

    def test_waiting_for_the_next_sync(self) -> None:
        check = one(run(context(not_ready=frozenset({(HOST_A, "store-a")})), healthy()), "verify_ready")
        self.assertIsNone(check.ok)
        self.assertIn("store-a", check.detail)


class Versions(unittest.TestCase):
    def test_current_versions(self) -> None:
        found = of(run(context(), healthy()), "versions")
        self.assertEqual([c.ok for c in found], [True, True])

    def test_pve_below_the_fleecing_minimum(self) -> None:
        remote = healthy()
        remote.pve_data["/version"] = version("8.1.4")
        pve = of(run(context(), remote), "versions")[0]
        self.assertIs(pve.ok, False)
        self.assertIn("8.1.4", pve.detail)
        self.assertIn("8.2", pve.detail)

    def test_pbs_below_the_pull_minimum(self) -> None:
        remote = healthy()
        remote.pbs_data["/version"] = version("3.3.2")
        pbs = of(run(context(), remote), "versions")[1]
        self.assertIs(pbs.ok, False)
        self.assertIn("3.4", pbs.detail)

    def test_unreadable_cannot_be_determined(self) -> None:
        remote = healthy()
        remote.pve_data["/version"] = APIError("PVE API request failed for /version: timed out")
        self.assertIsNone(of(run(context(), remote), "versions")[0].ok)


class PveRights(unittest.TestCase):
    def test_everything_granted(self) -> None:
        self.assertIs(one(run(context(), healthy()), "pve_rights").ok, True)

    def test_missing_right_named(self) -> None:
        remote = healthy()
        remote.pve_data["/access/permissions?/"] = {"/": {"Sys.Audit": 1}}
        remote.pve_data["/access/permissions?/storage/pbs-a"] = {"/storage/pbs-a": {"Datastore.AllocateSpace": 1}}
        check = one(run(context(), remote), "pve_rights")
        self.assertIs(check.ok, False)
        self.assertIn("Sys.Modify", check.detail)
        self.assertIn("Datastore.Allocate ", check.detail + " ")
        self.assertIn("/storage/pbs-a", check.detail)
        self.assertNotIn("VM.Backup", check.detail)

    def test_fleecing_storages_in_use_need_allocate_space(self) -> None:
        remote = healthy()
        remote.pve_data["/access/permissions?/storage/fast"] = {"/storage/fast": {}}
        check = one(run(context(fleecing=("fast",)), remote), "pve_rights")
        self.assertIs(check.ok, False)
        self.assertIn("Datastore.AllocateSpace", check.detail)
        self.assertIn("/storage/fast", check.detail)

    def test_unreadable_cannot_be_determined(self) -> None:
        remote = healthy()
        remote.pve_data["/access/permissions?/vms"] = APIError("PVE API request failed")
        self.assertIsNone(one(run(context(), remote), "pve_rights").ok)


class PbsRights(unittest.TestCase):
    def test_everything_granted(self) -> None:
        self.assertIs(one(run(context(), healthy()), "pbs_rights").ok, True)

    def test_missing_right_named(self) -> None:
        remote = healthy()
        remote.pbs_data["/access/permissions?/datastore/store-a"] = {"/datastore/store-a": {"Datastore.Audit": 1}}
        check = one(run(context(), remote), "pbs_rights")
        self.assertIs(check.ok, False)
        self.assertIn("Datastore.Modify", check.detail)
        self.assertIn("Datastore.Verify", check.detail)
        self.assertIn("/datastore/store-a", check.detail)

    def test_the_pulling_pbs_needs_backup_and_remote_read(self) -> None:
        pulling = Pbs(HOST_C, "Vault Two", (conn(2, HOST_C),), ("store-c",))
        ctx = context(pbs=(context().pbs[0], pulling), routes=(route(),))
        remote = healthy()
        remote.pbs_data["/access/permissions?/datastore/store-c"] = {
            "/datastore/store-c": {"Datastore.Modify": 1, "Datastore.Verify": 1}
        }
        remote.pbs_data["/access/permissions?/remote/remote-a/store-a"] = {"/remote/remote-a/store-a": {}}
        found = [c for c in of(run(ctx, remote), "pbs_rights") if "Vault Two" in c.title]
        self.assertEqual(len(found), 1)
        self.assertIs(found[0].ok, False)
        self.assertIn("Datastore.Backup", found[0].detail)
        self.assertIn("Remote.Read", found[0].detail)
        self.assertIn("/remote/remote-a/store-a", found[0].detail)

    def test_unreadable_cannot_be_determined(self) -> None:
        remote = healthy()
        remote.pbs_data["/access/permissions?/datastore/store-a"] = APIError("PBS API request failed")
        self.assertIsNone(one(run(context(), remote), "pbs_rights").ok)


class StorageKeepLimits(unittest.TestCase):
    def check(self, storages: list[dict]) -> Check:
        remote = healthy()
        remote.pve_data["/storage"] = storages
        return one(run(context(), remote), "storage_keep")

    def test_keep_all_is_fine(self) -> None:
        check = self.check([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-all=1"}])
        self.assertIs(check.ok, True)

    def test_no_setting_is_fine(self) -> None:
        self.assertIs(self.check([{"storage": "pbs-a", "type": "pbs"}]).ok, True)

    def test_a_keep_limit_is_listed(self) -> None:
        check = self.check(
            [
                {"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-daily=7,keep-last=3"},
                {"storage": "pbs-b", "type": "pbs", "prune-backups": "keep-all=1"},
            ]
        )
        self.assertIs(check.ok, False)
        self.assertIn("pbs-a", check.detail)
        self.assertNotIn("pbs-b", check.detail)

    def test_legacy_maxfiles_counts(self) -> None:
        check = self.check([{"storage": "pbs-a", "type": "pbs", "maxfiles": 5}])
        self.assertIs(check.ok, False)
        self.assertIn("pbs-a", check.detail)

    def test_other_storage_types_are_not_looked_at(self) -> None:
        self.assertIs(self.check([{"storage": "local", "type": "dir", "prune-backups": "keep-last=2"}]).ok, True)

    def test_unreadable_cannot_be_determined(self) -> None:
        remote = healthy()
        remote.pve_data["/storage"] = APIError("PVE API request failed")
        self.assertIsNone(one(run(context(), remote), "storage_keep").ok)


def offsite_remote(owner: str | None = TOKEN, remotes: tuple[str, ...] = ("remote-a",)) -> Remote:
    remote = healthy()
    remote.pbs_data["/config/remote"] = [{"name": n} for n in remotes]
    groups = [{"backup-type": "vm", "backup-id": "100", "owner": owner}] if owner else []
    remote.pbs_data["/admin/datastore/store-c/groups"] = groups
    remote.pbs_data["/access/permissions?/datastore/store-c"] = {
        "/datastore/store-c": {"Datastore.Modify": 1, "Datastore.Verify": 1, "Datastore.Backup": 1}
    }
    remote.pbs_data["/access/permissions?/remote/remote-a/store-a"] = {"/remote/remote-a/store-a": {"Remote.Read": 1}}
    return remote


def offsite_context() -> Context:
    pulling = Pbs(HOST_C, "Vault Two", (conn(2, HOST_C),), ("store-c",))
    return context(pbs=(context().pbs[0], pulling), routes=(route(),))


class Offsite(unittest.TestCase):
    def test_remote_exists_and_the_token_owns_the_group(self) -> None:
        check = one(run(offsite_context(), offsite_remote()), "offsite")
        self.assertIs(check.ok, True)
        self.assertIn("Vault One/store-a", check.title)

    def test_a_missing_remote_is_missing(self) -> None:
        check = one(run(offsite_context(), offsite_remote(remotes=("other",))), "offsite")
        self.assertIs(check.ok, False)
        self.assertIn("remote-a", check.detail)

    def test_owner_differs_reported_not_failed(self) -> None:
        check = one(run(offsite_context(), offsite_remote(owner="root@pam")), "offsite")
        self.assertIsNone(check.ok)  # a fact for the later stage, not a failure
        self.assertIn("root@pam", check.detail)
        self.assertIn(TOKEN, check.detail)

    def test_only_groups_of_this_cluster_count(self) -> None:
        remote = offsite_remote()
        remote.pbs_data["/admin/datastore/store-c/groups"] = [
            {"backup-type": "vm", "backup-id": "999", "owner": "root@pam"},
            {"backup-type": "vm", "backup-id": "101", "owner": TOKEN},
        ]
        self.assertIs(one(run(offsite_context(), remote), "offsite").ok, True)

    def test_no_group_yet_cannot_be_determined(self) -> None:
        check = one(run(offsite_context(), offsite_remote(owner=None)), "offsite")
        self.assertIsNone(check.ok)

    def test_the_groups_of_the_routes_namespace_are_read(self) -> None:
        ctx = context(pbs=offsite_context().pbs, routes=(route(dst_ns="off"),))
        remote = offsite_remote()
        run(ctx, remote)
        self.assertIn(("pbs", "/admin/datastore/store-c/groups"), remote.calls)

    def test_unreadable_cannot_be_determined(self) -> None:
        remote = offsite_remote()
        remote.pbs_data["/config/remote"] = APIError("PBS API request failed")
        self.assertIsNone(one(run(offsite_context(), remote), "offsite").ok)

    def test_no_routes_is_ready(self) -> None:
        self.assertIs(one(run(context(), healthy()), "offsite").ok, True)


class ForeignJobs(unittest.TestCase):
    JOBS = (
        {"owner_kind": "cluster", "kind": "backup", "enabled": True},
        {"owner_kind": "cluster", "kind": "backup", "enabled": False},
        {"owner_kind": "pbs", "kind": "sync", "enabled": True},
        {"owner_kind": "pbs", "kind": "sync", "enabled": True},
        {"owner_kind": "pbs", "kind": "prune", "enabled": True},
        {"owner_kind": "pbs", "kind": "verify", "enabled": False},
        {"owner_kind": "pbs", "kind": "gc", "enabled": True},
    )

    def test_enabled_jobs_are_counted_by_kind(self) -> None:
        check = one(run(context(jobs=self.JOBS), healthy()), "foreign_jobs")
        self.assertIs(check.ok, True)  # expected today: informational
        self.assertIn("5", check.detail)
        for word in ("1", "2"):
            self.assertIn(word, check.detail)
        self.assertNotIn("verify", check.detail.lower())

    def test_none_is_fine(self) -> None:
        self.assertIs(one(run(context(), healthy()), "foreign_jobs").ok, True)


class Isolation(unittest.TestCase):
    def test_one_failing_fetcher_leaves_the_other_checks(self) -> None:
        remote = healthy()
        real = remote.pve

        def breaking(cluster, path, query=None):
            if path == "/storage":
                raise RuntimeError("boom")
            return real(cluster, path, query)

        checks = run(context(), remote, _pve_get=breaking)
        self.assertIsNone(one(checks, "storage_keep").ok)
        self.assertIn("boom", one(checks, "storage_keep").detail)
        self.assertIs(one(checks, "pbs_reachable").ok, True)
        self.assertIs(one(checks, "pve_rights").ok, True)
        self.assertEqual({c.key.split(":")[0] for c in checks}, set(readiness.DRY_RUN) | set(readiness.ACTIVE))

    def test_every_check_has_its_kind_even_when_all_fail(self) -> None:
        def boom(*args, **kwargs):
            raise RuntimeError("down")

        checks = run(context(routes=(route(),)), Remote(), _pbs_get=boom, _pve_get=boom, running_backups=boom)
        self.assertEqual({c.key.split(":")[0] for c in checks}, set(readiness.DRY_RUN) | set(readiness.ACTIVE))
        self.assertTrue(all(c.title and c.detail for c in checks))

    def test_an_unreachable_server_is_asked_once(self) -> None:
        remote = healthy()
        down = APIError("PVE API request failed for /version: timed out")
        for path in ("/version", "/storage", "/access/permissions?/", "/access/permissions?/vms"):
            remote.pve_data[path] = down
        run(context(), remote)
        self.assertEqual(len([c for c in remote.calls if c[0] == "pve"]), 1)


class Order(unittest.TestCase):
    def test_dry_run_checks_come_first_in_the_listed_order(self) -> None:
        kinds = []
        for c in run(context(), healthy()):
            kind = c.key.split(":")[0]
            if kind not in kinds:
                kinds.append(kind)
        self.assertEqual(kinds, [*readiness.DRY_RUN, *readiness.ACTIVE])
        self.assertEqual(readiness.DRY_RUN[:2], ("pbs_reachable", "pbs_tasks"))


class Cache(unittest.TestCase):
    def setUp(self) -> None:
        readiness.reset()
        self.addCleanup(readiness.reset)
        self.now = 1000.0
        for patch in (
            mock.patch.object(readiness, "_clock", lambda: self.now),
            mock.patch.object(readiness, "_load", self.load),
            mock.patch.object(readiness, "run_checks", self.compute),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.loads = 0

    def load(self, cluster_id: int) -> Context:
        self.loads += 1
        return context()

    def compute(self, ctx: Context) -> list[Check]:
        return [Check("modes", True, "t", "d", "")]

    def test_the_second_call_within_a_minute_reads_nothing(self) -> None:
        readiness.check_cluster(1)
        self.now += 59
        readiness.check_cluster(1)
        self.assertEqual(self.loads, 1)

    def test_after_a_minute_it_reads_again(self) -> None:
        readiness.check_cluster(1)
        self.now += 61
        readiness.check_cluster(1)
        self.assertEqual(self.loads, 2)

    def test_fresh_bypasses_the_cache(self) -> None:
        readiness.check_cluster(1)
        readiness.check_cluster(1, fresh=True)
        self.assertEqual(self.loads, 2)

    def test_each_cluster_and_language_has_its_own_entry(self) -> None:
        readiness.check_cluster(1)
        readiness.check_cluster(2)
        set_language("en")
        self.addCleanup(set_language, "de")
        readiness.check_cluster(1)
        self.assertEqual(self.loads, 3)


def checks_for_view() -> list[Check]:
    return [
        Check("pbs_reachable:a", True, "PBS Vault One erreichbar", "ok", ""),
        Check("pbs_tasks:a", False, "PBS Vault One: alle Aufgaben", "kein Recht", "Rolle Audit geben"),
        Check("verify_ready", None, "Verify-Stand", "wartet", ""),
        Check("versions:pve", True, "Version", "9.0", ""),
        Check("pve_rights", False, "Rechte", "Sys.Modify fehlt", "Skript erneut ausführen"),
    ]


class View(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")

    def test_groups_rows_and_a_word_beside_each_mark(self) -> None:
        view = readiness.view(checks_for_view())
        self.assertEqual([g["id"] for g in view["groups"]], ["dry_run", "active"])
        self.assertEqual(view["groups"][0]["title"], "For the dry run")
        self.assertEqual(view["groups"][1]["title"], "For active operation (later)")
        rows = [r for g in view["groups"] for r in g["rows"]]
        self.assertEqual([r["state"] for r in rows], ["ok", "missing", "unknown", "ok", "missing"])
        self.assertEqual([r["word"] for r in rows], ["Ready", "Missing", "Unknown", "Ready", "Missing"])
        self.assertTrue(all(r["mark"] for r in rows))

    def test_the_summary_counts_checks_not_rows(self) -> None:
        checks = [*checks_for_view(), Check("pbs_reachable:b", True, "PBS Two", "ok", "")]
        view = readiness.view(checks)
        # dry run: pbs_reachable (a ok, b ok) ready, pbs_tasks missing, verify_ready unknown -> 1 of 3
        # active: versions ready, pve_rights missing -> 1 of 2
        self.assertEqual(view["summary"], "Dry run: 1 of 3 ready · Active operation: 1 of 2 ready")

    def test_german(self) -> None:
        set_language("de")
        view = readiness.view(checks_for_view())
        self.assertEqual(view["groups"][0]["title"], "Für den Trockenlauf")
        self.assertEqual(view["groups"][1]["title"], "Für den aktiven Betrieb (später)")
        self.assertTrue(view["summary"].startswith("Trockenlauf: 1 von 3 bereit · Aktiver Betrieb: 1 von 2 bereit"))


if os.environ.get("BSENTINEL_DB_TESTS") == "1":
    from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
    from test_cluster_tabs import panel

    from app.web import auth

    def setUpModule() -> None:
        from app import db

        db.init_db()

    class FragmentRoute(ClusterPageCase):
        def setUp(self) -> None:
            super().setUp()
            self.seen: list[dict] = []
            patch = mock.patch.object(readiness, "check_cluster", self.fake)
            patch.start()
            self.addCleanup(patch.stop)
            operators = mock.patch.object(auth, "OPERATORS", auth.parse_names("carol@example.com"))
            operators.start()
            self.addCleanup(operators.stop)

        def fake(self, cluster_id: int, *, fresh: bool = False) -> list[Check]:
            self.seen.append({"cluster_id": cluster_id, "fresh": fresh})
            return checks_for_view()

        def get(self, headers: dict, slug: str = "a", query: str = ""):
            return self.client.get(f"/clusters/{slug}/conductor/readiness-fragment{query}", headers=headers)

        def test_admin_gets_the_checklist(self) -> None:
            response = self.get(ADMIN)
            self.assertEqual(response.status_code, 200)
            html = response.text
            self.assertIn("<legend>Readiness<span", html)  # the heading sits in the border, the button with it
            self.assertIn("For the dry run", html)
            self.assertIn("For active operation (later)", html)
            self.assertIn("Dry run: 1 of 3 ready · Active operation: 1 of 2 ready", html)
            self.assertIn("Check again", html)
            self.assertEqual(self.seen, [{"cluster_id": self.cid, "fresh": False}])

        def test_every_status_mark_has_a_word_beside_it(self) -> None:
            html = self.get(ADMIN).text
            for word in ("Ready", "Missing", "Unknown"):
                self.assertIn(word, html)
            self.assertEqual(html.count('class="rd-mark'), html.count("rd-word"))
            self.assertEqual(html.count('class="rd-mark'), 5)
            self.assertIn("Skript erneut ausführen", html)  # what to do, for a missing item

        def test_fresh_is_passed_on(self) -> None:
            self.get(ADMIN, query="?fresh=1")
            self.assertEqual(self.seen[-1]["fresh"], True)

        def test_viewer_and_operator_are_refused(self) -> None:
            self.assertEqual(self.get(VIEWER).status_code, 403)
            self.assertEqual(self.get({"x-forwarded-email": "carol@example.com"}).status_code, 403)
            self.assertEqual(self.seen, [])

        def test_unknown_cluster_is_404(self) -> None:
            self.assertEqual(self.get(ADMIN, slug="nope").status_code, 404)

        def test_a_failing_check_gives_a_message_not_a_500(self) -> None:
            def broken(cluster_id: int, *, fresh: bool = False):
                raise RuntimeError("database gone")

            with mock.patch.object(readiness, "check_cluster", broken):
                response = self.get(ADMIN)
            self.assertEqual(response.status_code, 503)

        def test_the_run_tab_has_a_placeholder_below_the_dry_run_box_for_admins_only(self) -> None:
            run_tab = panel(self.page(ADMIN), "run")
            self.assertIn("data-readiness-fragment", run_tab)
            self.assertIn("<legend>Readiness</legend>", run_tab)
            self.assertIn("Checking readiness", run_tab)
            self.assertLess(run_tab.index('id="dryrun"'), run_tab.index('id="readiness"'))
            self.assertNotIn("readiness", panel(self.page(VIEWER), "run"))
            self.assertNotIn("data-readiness-fragment", panel(self.page(ADMIN), "overview"))

    class LoadedContext(ClusterPageCase):
        """What `_load` reads from the database, on the page fixture's cluster."""

        def setUp(self) -> None:
            super().setUp()
            readiness.reset()
            self.addCleanup(readiness.reset)

        def test_the_context_holds_the_diagram_the_routes_and_the_guests(self) -> None:
            ctx = readiness._load(self.cid)
            self.assertEqual(ctx.mode, "dry_run")
            self.assertEqual(ctx.nodes, ("node-a", "node-b"))
            self.assertEqual(ctx.pbs_storages, ("pbs-a", "pbs-b"))
            self.assertEqual(ctx.guests, 4)
            self.assertEqual(ctx.vmids, frozenset({100, 101, 102, 103}))
            self.assertEqual(ctx.pbs[0].host, "pbs-a.example.de")
            self.assertEqual(len(ctx.pbs[0].conns), 1)
            self.assertIn("pbs-c.example.de", {p.host for p in ctx.pbs})  # the route's target, not registered
            self.assertEqual([r["dst_store"] for r in ctx.routes], ["store-c"])
            self.assertEqual({job["kind"] for job in ctx.jobs}, {"backup"})

        def test_check_cluster_runs_end_to_end_with_patched_fetchers(self) -> None:
            remote = healthy()
            remote.pbs_data["/config/remote"] = [{"name": "r"}]
            remote.pbs_data["/admin/datastore/store-c/groups"] = []
            with (
                mock.patch.object(readiness, "_pbs_get", remote.pbs),
                mock.patch.object(readiness, "_pve_get", remote.pve),
                mock.patch.object(readiness, "may_list_all_tasks", lambda c, **kw: True),
                mock.patch.object(readiness, "running_backups", lambda cl, n: ({}, set())),
            ):
                checks = readiness.check_cluster(self.cid, fresh=True)
            kinds = {c.kind for c in checks}
            self.assertEqual(kinds, set(readiness.DRY_RUN) | set(readiness.ACTIVE))
            unregistered = [c for c in checks if c.key == f"pbs_reachable:{HOST_C}"]
            self.assertEqual([c.ok for c in unregistered], [False])  # the target PBS has no token
            self.assertIs(one(checks, "guest_targets").ok, True)
            self.assertIs(one(checks, "foreign_jobs").ok, True)
