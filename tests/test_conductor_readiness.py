"""The readiness checklist of the Run tab: every check on its own with patched
fetchers (never a real server), the isolation of the checks, the cache, the
view model and the fragment route (the route tests are DB-gated)."""

import os
import threading
import time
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
        "label": "Vault One / store-a → Vault Two/store-c",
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
    "/storage": [{"storage": "pbs-a", "type": "pbs"}],
    "/storage/pbs-a": {"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-all=1"},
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
        self.assertIn("Zeitüberschreitung", check.detail)
        self.assertIn("timed out", check.raw)
        self.assertTrue(check.fix)

    def test_a_pbs_that_is_not_registered_is_listed_once_and_left_out_elsewhere(self) -> None:
        third = Pbs(HOST_C, "Vault Two", (), ("store-c",))
        ctx = context(
            pbs=(context().pbs[0], third), ds_modes={(HOST_A, "store-a"): "dry_run", (HOST_C, "store-c"): "off"}
        )
        checks = run(ctx, healthy())
        listed = of(checks, "pbs_unregistered")
        self.assertEqual(len(listed), 1)
        self.assertIsNone(listed[0].ok)
        self.assertTrue(listed[0].info)
        self.assertIn("Vault Two", listed[0].title)
        for kind in ("pbs_reachable", "pbs_tasks", "versions", "pbs_rights"):
            self.assertFalse([c for c in of(checks, kind) if "Vault Two" in c.title], kind)
        modes = one(checks, "modes")
        self.assertNotIn("store-c", modes.detail)
        self.assertIs(modes.ok, True)

    def test_the_reason_is_translated_and_the_raw_text_is_kept_aside(self) -> None:
        remote = healthy()
        remote.pbs_data["/version"] = APIError(
            "PBS API request failed for /version: [Errno -2] Name or service not known"
        )
        check = one(run(context(), remote), "pbs_reachable")
        self.assertIn("auflösbar", check.detail)
        self.assertNotIn("Errno", check.detail)
        self.assertIn("Errno -2", check.raw)

    def test_common_causes_have_their_own_words(self) -> None:
        cases = {
            "PBS API request failed for /version: [Errno 111] Connection refused": "Verbindung abgelehnt",
            "PBS API request failed for /version: timed out": "Zeitüberschreitung",
            "PBS API request failed for /version: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed": "Zertifikat",
            "PBS API returned HTTP 401 for /version: unauthorized": "Token",
        }
        for raw, word in cases.items():
            with self.subTest(raw=raw):
                remote = healthy()
                remote.pbs_data["/version"] = APIError(raw)
                self.assertIn(word, one(run(context(), remote), "pbs_reachable").detail)

    def test_an_answer_that_is_not_json_is_that_pbs_only(self) -> None:
        second = Pbs(HOST_C, "Vault Two", (conn(2, HOST_C),), ("store-c",))
        remote = healthy()
        real = remote.pbs

        def broken(c, path, query=None):
            if c["id"] == 2 and path == "/version":
                raise ValueError("Expecting value: line 1 column 1 (char 0)")
            return real(c, path, query)

        found = of(run(context(pbs=(context().pbs[0], second)), remote, _pbs_get=broken), "pbs_reachable")
        self.assertEqual([c.ok for c in found], [True, False])

    def test_one_dead_registration_marks_the_whole_physical_pbs_down(self) -> None:
        two = Pbs(HOST_A, "Vault One", (conn(1, HOST_A), conn(2, HOST_A)), ("store-a",))
        remote = healthy()
        remote.pbs_data["/version"] = APIError("PBS API request failed for /version: timed out")
        run(context(pbs=(two,)), remote)
        self.assertEqual(len([c for c in remote.calls if c[0] == "pbs"]), 1)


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
        self.assertIn("Zeitüberschreitung", check.detail)
        self.assertIn("timed out", check.raw)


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


class NoDataYet(unittest.TestCase):
    def test_no_guests_is_not_ready(self) -> None:
        check = one(run(context(guests=0, vmids=frozenset()), healthy()), "guest_targets")
        self.assertIsNone(check.ok)

    def test_an_empty_diagram_is_not_ready(self) -> None:
        check = one(run(context(ds_modes={}, pbs=()), healthy()), "modes")
        self.assertIsNone(check.ok)


class Modes(unittest.TestCase):
    def test_dry_run_everywhere_is_ready(self) -> None:
        check = one(run(context(), healthy()), "modes")
        self.assertIs(check.ok, True)

    def test_datastores_that_are_off_never_make_it_missing_they_are_counted(self) -> None:
        ctx = context(ds_modes={(HOST_A, "store-a"): "off", (HOST_A, "store-b"): "dry_run", (HOST_A, "store-c"): "off"})
        check = one(run(ctx, healthy()), "modes")
        self.assertIsNot(check.ok, False)
        self.assertTrue(check.info)
        self.assertIn("2 aus", check.detail)
        self.assertIn("1 im Dry-Run", check.detail)

    def test_the_cluster_off_is_a_note_not_missing(self) -> None:
        check = one(run(context(mode="off"), healthy()), "modes")
        self.assertIsNone(check.ok)
        self.assertTrue(check.info)


class VerifyReady(unittest.TestCase):
    def test_not_observed_yet_after_a_restart(self) -> None:
        check = one(run(context(observed=False), healthy()), "verify_ready")
        self.assertIsNone(check.ok)
        self.assertIn("beobachtet", check.detail)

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


class PrivilegeFlag(unittest.TestCase):
    def test_a_privilege_with_propagate_bit_0_is_granted(self) -> None:
        self.assertEqual(readiness._privileges({"/x": {"A": 0, "B": 1}}, "/x"), {"A", "B"})

    def test_pve_rights_with_value_0_are_not_missing(self) -> None:
        remote = healthy()
        remote.pve_data["/access/permissions?/"] = {"/": {"Sys.Modify": 0}}
        self.assertIs(one(run(context(), remote), "pve_rights").ok, True)

    def test_pbs_rights_with_value_0_are_not_missing(self) -> None:
        remote = healthy()
        remote.pbs_data["/access/permissions?/datastore/store-a"] = {
            "/datastore/store-a": {"Datastore.Modify": 0, "Datastore.Verify": 0}
        }
        self.assertIs(one(run(context(), remote), "pbs_rights").ok, True)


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
        self.assertIn("proxmox-bootstrap.sh --conductor", check.fix)
        self.assertIn("--dry-run", check.fix)
        self.assertNotIn("pbs-bootstrap.sh", check.fix)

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
        self.assertIn("pbs-bootstrap.sh --conductor", check.fix)
        self.assertNotIn("proxmox-bootstrap", check.fix)
        self.assertNotIn("PVE", check.fix)

    def test_two_pulls_into_one_datastore_name_each_missing_right_once(self) -> None:
        pulling = Pbs(HOST_C, "Vault Two", (conn(2, HOST_C),), ("store-c",))
        ctx = context(pbs=(context().pbs[0], pulling), routes=(route(), route(rid=2)))
        remote = healthy()
        remote.pbs_data["/access/permissions?/datastore/store-c"] = {"/datastore/store-c": {}}
        remote.pbs_data["/access/permissions?/remote/remote-a/store-a"] = {"/remote/remote-a/store-a": {}}
        (check,) = [c for c in of(run(ctx, remote), "pbs_rights") if "Vault Two" in c.title]
        self.assertEqual(check.detail.count("Datastore.Backup"), 1, check.detail)
        self.assertEqual(check.detail.count("Remote.Read"), 1, check.detail)
        self.assertLess(check.detail.index("Datastore.Modify"), check.detail.index("Datastore.Backup"))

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
    def check(self, storages: dict[str, dict], listed: object = None) -> Check:
        """`storages`: what GET /storage (the list) carries per PBS storage - its full config."""
        remote = healthy()
        remote.pve_data["/storage"] = (
            listed if listed is not None else [*storages.values(), {"storage": "local", "type": "dir"}]
        )
        for key in [k for k in remote.pve_data if k.startswith("/storage/")]:
            del remote.pve_data[key]
        return one(run(context(), remote), "storage_keep")

    def test_keep_all_is_fine(self) -> None:
        check = self.check({"pbs-a": {"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-all=1"}})
        self.assertIs(check.ok, True)

    def test_no_setting_is_fine(self) -> None:
        self.assertIs(self.check({"pbs-a": {"storage": "pbs-a", "type": "pbs"}}).ok, True)

    def test_a_keep_limit_is_listed(self) -> None:
        check = self.check(
            {
                "pbs-a": {"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-daily=7,keep-last=3"},
                "pbs-b": {"storage": "pbs-b", "type": "pbs", "prune-backups": "keep-all=1"},
            }
        )
        self.assertIs(check.ok, False)
        self.assertIn("pbs-a", check.detail)
        self.assertNotIn("pbs-b", check.detail)

    def test_the_limit_is_read_from_the_list_without_a_single_storage_read(self) -> None:
        # GET /storage/<id> needs Datastore.Allocate; the list (Audit/AllocateSpace) carries the full config
        remote = healthy()
        remote.pve_data["/storage"] = [{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}]
        asked = []
        real = remote.pve

        def tracking(cluster, path, query=None):
            asked.append(path)
            return real(cluster, path, query)

        check = one(run(context(), remote, _pve_get=tracking), "storage_keep")
        self.assertIs(check.ok, False)
        self.assertEqual([p for p in asked if p.startswith("/storage/")], [])

    def test_an_object_value_is_read_like_a_string(self) -> None:
        check = self.check({"pbs-a": {"storage": "pbs-a", "type": "pbs", "prune-backups": {"keep-last": "3"}}})
        self.assertIs(check.ok, False)
        self.assertIn("keep-last=3", check.detail)

    def test_legacy_maxfiles_counts(self) -> None:
        check = self.check({"pbs-a": {"storage": "pbs-a", "type": "pbs", "maxfiles": 5}})
        self.assertIs(check.ok, False)
        self.assertIn("pbs-a", check.detail)

    def test_other_storage_types_are_not_looked_at(self) -> None:
        remote = healthy()
        remote.pve_data["/storage"] = [{"storage": "local", "type": "dir", "prune-backups": "keep-last=2"}]
        self.assertIs(one(run(context(), remote), "storage_keep").ok, True)

    def test_a_list_that_is_not_a_list_is_unknown(self) -> None:
        self.assertIsNone(self.check({}, listed={"data": 1}).ok)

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
        self.assertIn("Vault One / store-a", check.title)

    def test_a_missing_remote_is_missing(self) -> None:
        check = one(run(offsite_context(), offsite_remote(remotes=("other",))), "offsite")
        self.assertIs(check.ok, False)
        self.assertIn("remote-a", check.detail)

    def test_owner_differs_reported_not_failed(self) -> None:
        check = one(run(offsite_context(), offsite_remote(owner="root@pam")), "offsite")
        self.assertIsNone(check.ok)  # a fact (own pulls run as the group's owner), not a failure
        self.assertTrue(check.info)  # "i Hinweis", not "? Unbekannt"
        (row,) = [r for g in readiness.view([check])["groups"] for r in g["rows"]]
        self.assertEqual(row["state"], "info")
        self.assertIn("root@pam", check.detail)
        self.assertIn(TOKEN, check.detail)
        from app.i18n import tl

        for lang, later in (("en", "later stage"), ("de", "spätere Etappe")):  # stage 4 pulls now: no "later"
            self.assertNotIn(later, tl(lang, "readiness.offsite_owner_differs", group="vm/1", owner="o", token="t"))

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

    def test_a_remote_list_that_is_not_a_list_is_unknown_not_missing(self) -> None:
        remote = offsite_remote()
        remote.pbs_data["/config/remote"] = {"unexpected": True}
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


class ForeignDuties(unittest.TestCase):
    """Prune/verify jobs and GC schedules without Sentinel's mark on a datastore under conduction."""

    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")

    def job(self, kind="prune", **over) -> dict:
        base = {
            "owner_kind": "pbs",
            "owner_id": 1,
            "kind": kind,
            "job_id": f"{kind}-1",
            "store": "store-a",
            "schedule": "daily",
            "enabled": True,
            "comment": "",
        }
        return base | over

    def rows(self, jobs, mode="active"):
        ctx = context(jobs=tuple(jobs), ds_modes={(HOST_A, "store-a"): mode})
        return of(run(ctx, healthy()), "foreign_duties")

    def test_foreign_duties_missing_on_active_info_on_dry_run(self) -> None:
        jobs = [self.job("prune"), self.job("verify"), self.job("gc", job_id="gc:store-a")]
        (active,) = self.rows(jobs, "active")
        self.assertIs(active.ok, False)
        self.assertFalse(active.info)
        self.assertEqual(active.key, f"foreign_duties:{HOST_A}/store-a")
        for word in ("Prune jobs: 1", "Verify jobs: 1", "GC schedule: 1", "backup-sentinel"):
            self.assertIn(word, active.detail)
        self.assertTrue(active.fix)
        (dry,) = self.rows(jobs, "dry_run")
        self.assertIsNone(dry.ok)
        self.assertTrue(dry.info)

    def test_marked_disabled_and_unscheduled_jobs_are_not_foreign(self) -> None:
        jobs = [
            self.job("prune", comment="managed by backup-sentinel"),
            self.job("verify", enabled=False, job_id="v2"),
            self.job("verify", schedule="", job_id="v3"),  # enabled, but PBS never starts it by itself
            self.job("sync", job_id="s1"),
            self.job("prune", store="store-other", job_id="p9"),  # not a datastore under conduction
        ]
        (check,) = self.rows(jobs)
        self.assertIs(check.ok, True)

    def test_a_sentinel_marked_gc_schedule_is_no_foreign_duty(self) -> None:
        (check,) = self.rows([self.job("gc", job_id="gc:store-a", comment="backup-sentinel: GC")])
        self.assertIs(check.ok, True)

    def test_a_clean_active_datastore_keeps_its_ok_row_when_a_dry_run_one_has_findings(self) -> None:
        pbs = (Pbs(HOST_A, "Vault One", (conn(1, HOST_A),), ("store-a", "store-b")),)
        ctx = context(pbs=pbs, jobs=(self.job("prune", store="store-b"),),
                      ds_modes={(HOST_A, "store-a"): "active", (HOST_A, "store-b"): "dry_run"})  # fmt: skip
        rows = {c.key: c for c in of(run(ctx, healthy()), "foreign_duties")}
        self.assertEqual(set(rows), {f"foreign_duties:{HOST_A}/store-a", f"foreign_duties:{HOST_A}/store-b"})
        clean = rows[f"foreign_duties:{HOST_A}/store-a"]
        self.assertIs(clean.ok, True)
        self.assertFalse(clean.info)
        self.assertTrue(rows[f"foreign_duties:{HOST_A}/store-b"].info)

    def test_datastores_that_are_off_are_not_watched(self) -> None:
        (check,) = self.rows([self.job()], "off")
        self.assertIsNone(check.ok)
        self.assertTrue(check.info)

    def test_one_pbs_registered_twice_counts_its_job_once(self) -> None:
        pbs = (Pbs(HOST_A, "Vault One", (conn(1, HOST_A), conn(2, HOST_A)), ("store-a",)),)
        jobs = [self.job(), self.job(owner_id=2)]
        ctx = context(pbs=pbs, jobs=tuple(jobs), ds_modes={(HOST_A, "store-a"): "active"})
        (check,) = of(run(ctx, healthy()), "foreign_duties")
        self.assertIn("Prune jobs: 1", check.detail)

    def test_the_mark_is_the_one_constant(self) -> None:
        from app.services.conductor.settings import MARK

        self.assertEqual(MARK, "backup-sentinel")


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


class MayListAllTasks(unittest.TestCase):
    """The observer's permission read, shared by the readiness check."""

    def asks(self, data):
        from app.services import pbs

        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"data": data}):
            return pbs.may_list_all_tasks({"id": 1})

    def test_the_privilege_is_granted_whatever_its_propagate_bit(self) -> None:
        self.assertTrue(self.asks({"/system/tasks": {"Sys.Audit": 1}}))
        self.assertTrue(self.asks({"/system/tasks": {"Sys.Audit": 0}}))

    def test_without_the_privilege_it_is_not(self) -> None:
        self.assertFalse(self.asks({"/system/tasks": {"Sys.Modify": 1}}))
        self.assertFalse(self.asks({"/system/tasks": {}}))
        self.assertFalse(self.asks({}))
        self.assertFalse(self.asks(None))


class Deadline(unittest.TestCase):
    def test_checks_not_finished_in_time_are_unknown_with_a_timeout_word(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        remote = healthy()
        real = remote.pve

        def slow(cluster, path, query=None):
            if path == "/storage":
                gate.wait(5)
            return real(cluster, path, query)

        with mock.patch.object(readiness, "DEADLINE", 0.3):
            started = time.monotonic()
            checks = run(context(), remote, _pve_get=slow)
            took = time.monotonic() - started
        self.assertLess(took, 3)
        keep = one(checks, "storage_keep")
        self.assertIsNone(keep.ok)
        self.assertIn("Zeitüberschreitung", keep.detail)
        self.assertIs(one(checks, "pbs_reachable").ok, True)  # the others are there

    def test_the_pbs_are_asked_in_parallel(self) -> None:
        hosts = [f"pbs-{i}.example.de" for i in range(4)]
        pbs = tuple(Pbs(h, f"Vault {i}", (conn(10 + i, h),), ()) for i, h in enumerate(hosts))
        running = []
        peak = []
        lock = threading.Lock()

        def slow(c, path, query=None):
            with lock:
                running.append(1)
                peak.append(len(running))
            time.sleep(0.2)
            with lock:
                running.pop()
            return version("4.0.1")

        ctx = context(pbs=pbs, ds_modes={})
        started = time.monotonic()
        run(ctx, healthy(), _pbs_get=slow)
        self.assertGreater(max(peak), 1)
        self.assertLess(time.monotonic() - started, 2.0)


class SingleFlight(unittest.TestCase):
    def setUp(self) -> None:
        readiness.reset()
        self.addCleanup(readiness.reset)

    def test_concurrent_loads_share_one_computation(self) -> None:
        loads = []
        gate = threading.Event()

        def load(cluster_id: int) -> Context:
            loads.append(cluster_id)
            gate.wait(2)
            return context()

        results = []
        with (
            mock.patch.object(readiness, "_load", load),
            mock.patch.object(readiness, "run_checks", lambda ctx: [Check("modes", True, "t", "d", "")]),
        ):
            threads = [threading.Thread(target=lambda: results.append(readiness.check_cluster(1))) for _ in range(4)]
            for th in threads:
                th.start()
            time.sleep(0.2)
            gate.set()
            for th in threads:
                th.join(3)
        self.assertEqual(len(loads), 1)
        self.assertEqual(len(results), 4)

    def test_a_failing_computation_reaches_every_waiter_and_is_not_cached(self) -> None:
        def load(cluster_id: int) -> Context:
            raise RuntimeError("db gone")

        with mock.patch.object(readiness, "_load", load):
            with self.assertRaises(RuntimeError):
                readiness.check_cluster(1)
            with self.assertRaises(RuntimeError):
                readiness.check_cluster(1)  # not cached, not stuck in flight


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
        self.assertEqual(view["groups"][1]["title"], "For active operation")
        rows = [r for g in view["groups"] for r in g["rows"]]
        self.assertEqual([r["state"] for r in rows], ["ok", "missing", "unknown", "ok", "missing"])
        self.assertEqual([r["word"] for r in rows], ["Ready", "Missing", "Unknown", "Ready", "Missing"])
        self.assertTrue(all(r["mark"] for r in rows))

    def test_ready_rows_are_collapsed_into_one_line_the_rest_stays_open(self) -> None:
        view = readiness.view(checks_for_view())
        dry, active = view["groups"]
        self.assertEqual([r["state"] for r in dry["open"]], ["missing", "unknown"])
        self.assertEqual(len(dry["done"]), 1)
        self.assertEqual(dry["done_label"], "1 item ready")
        self.assertEqual(active["done_label"], "1 item ready")
        many = [Check(f"versions:{i}", True, "v", "d", "") for i in range(3)]
        self.assertEqual(readiness.view(many)["groups"][1]["done_label"], "3 items ready")

    def test_a_fully_ready_group_is_one_line(self) -> None:
        group = readiness.view([Check("versions:a", True, "v", "d", ""), Check("pve_rights", True, "r", "d", "")])[
            "groups"
        ][1]
        self.assertEqual(group["open"], [])
        self.assertEqual(len(group["done"]), 2)

    def test_an_informational_check_is_a_note_with_its_own_word_and_not_counted(self) -> None:
        checks = [
            Check("pbs_reachable:a", True, "a", "d", ""),
            Check("pbs_unregistered:b", None, "b", "not registered", "", info=True),
            Check("modes", None, "m", "counts", "", info=True),
        ]
        view = readiness.view(checks)
        dry = view["groups"][0]
        self.assertEqual([r["state"] for r in dry["rows"]], ["ok", "info", "info"])
        self.assertEqual(dry["rows"][1]["word"], "Note")
        self.assertEqual(dry["total"], 1)  # neither the unregistered PBS nor the modes row is a check
        self.assertEqual(dry["ready"], 1)

    def test_info_rows_are_not_counted(self) -> None:
        checks = [
            Check("versions:pve", True, "v", "d", ""),
            Check("foreign_duties:h/s", None, "dry", "d", "", info=True),
            Check("pbs_reachable", None, "none", "no PBS", "", info=True),
        ]
        view = readiness.view(checks)
        self.assertEqual((view["groups"][1]["ready"], view["groups"][1]["total"]), (1, 1))
        self.assertEqual((view["groups"][0]["ready"], view["groups"][0]["total"]), (0, 0))
        self.assertEqual([r["state"] for r in view["groups"][1]["rows"]], ["ok", "info"])

    def test_the_raw_text_travels_with_the_row(self) -> None:
        row = readiness.view([Check("pbs_reachable:a", False, "a", "d", "f", raw="PBS API request failed")])["groups"][
            0
        ]["rows"][0]
        self.assertEqual(row["raw"], "PBS API request failed")

    def test_the_summary_counts_checks_not_rows(self) -> None:
        checks = [*checks_for_view(), Check("pbs_reachable:b", True, "PBS Two", "ok", "")]
        view = readiness.view(checks)
        self.assertEqual(view["summary"], "Dry run: 1 of 3 ready · Active operation: 1 of 2 ready")

    def test_german(self) -> None:
        set_language("de")
        view = readiness.view(checks_for_view())
        self.assertEqual(view["groups"][0]["title"], "Für den Dry-Run")
        self.assertEqual(view["groups"][1]["title"], "Für den aktiven Betrieb")
        self.assertTrue(view["summary"].startswith("Dry-Run: 1 von 3 bereit · Aktiver Betrieb: 1 von 2 bereit"))
        self.assertEqual(view["groups"][0]["done_label"], "1 Punkt bereit")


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
            self.assertIn("For active operation", html)
            self.assertIn("Dry run: 1 of 3 ready · Active operation: 1 of 2 ready", html)
            self.assertIn("Check again", html)
            self.assertEqual(self.seen, [{"cluster_id": self.cid, "fresh": False}])

        def test_every_status_mark_has_a_word_beside_it(self) -> None:
            html = self.get(ADMIN).text
            for word in ("Ready", "Missing", "Unknown"):
                self.assertIn(word, html)
            self.assertEqual(html.count('class="rd-mark'), html.count("rd-word"))
            self.assertEqual(html.count('class="rd-mark'), 5)
            self.assertIn("<details", html)  # the ready rows are folded away
            self.assertIn("1 item ready", html)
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

        def test_the_readiness_tab_has_a_placeholder_first_for_admins_only(self) -> None:
            html = self.page(ADMIN)
            tab = panel(html, "run-readiness")
            self.assertIn("data-readiness-fragment", tab)
            self.assertIn("<legend>Readiness</legend>", tab)
            self.assertIn("Checking readiness", tab)
            self.assertTrue(tab.split(">", 1)[1].lstrip().startswith('<div class="rt-host" data-readiness-fragment'))
            for key in ("overview", "run", "run-settings", "run-jobs"):
                self.assertNotIn("data-readiness-fragment", panel(html, key))
            self.assertNotIn("data-readiness-fragment", self.page(VIEWER))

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
            self.assertEqual(kinds, {*readiness.DRY_RUN, *readiness.ACTIVE, "pbs_unregistered"})
            unregistered = [c for c in checks if c.key == f"pbs_unregistered:{HOST_C}"]
            self.assertEqual([c.ok for c in unregistered], [None])  # the target PBS has no token: a note, not a miss
            self.assertIs(one(checks, "guest_targets").ok, True)
            self.assertIs(one(checks, "foreign_jobs").ok, True)


class UnsetRetention(unittest.TestCase):
    """I3: on an ACTIVE datastore a namespace without a retention of its own is not pruned - said in the
    cluster checklist (group "active"), with where to set it."""

    def setUp(self) -> None:
        set_language("de")

    def rows(self, mode="active", **over) -> list[Check]:
        remote = healthy()
        remote.pbs_data["/admin/datastore/store-a/namespace"] = [
            {"ns": ""}, {"ns": "new"}, {"ns": "offsite"}, {"ns": "offsite/site-a"},
        ]  # fmt: skip
        base = {
            "ds_modes": {(HOST_A, "store-a"): mode},
            "ns_rows": {(HOST_A, "store-a", ""): {"retention_daily": {"keep-daily": 30}},
                        (HOST_A, "store-a", "offsite"): {"retention_weekly": {"keep-last": 3}}},
            "roots": frozenset({(HOST_A, "store-a", "offsite")}),
        }  # fmt: skip
        return of(run(context(**(base | over)), remote), "unset_retention")

    def test_a_namespace_without_retention_on_an_active_datastore_is_named(self) -> None:
        (row,) = self.rows()
        self.assertIs(row.ok, False)
        self.assertEqual(row.key, f"unset_retention:{HOST_A}/store-a/new")
        self.assertIn("Namespace new auf store-a hat keine Aufbewahrung – wird nicht geprunt", row.detail)
        self.assertIn("nicht prunen", row.fix)

    def test_followers_and_namespaces_with_rows_are_fine_and_dry_run_is_not_asked(self) -> None:
        rows = self.rows(ns_rows={(HOST_A, "store-a", n): {"no_prune": True} for n in ("", "new", "offsite")})
        self.assertEqual([r.ok for r in rows], [True])
        (dry,) = self.rows("dry_run")
        self.assertIsNone(dry.ok)
        self.assertTrue(dry.info)


class PvePrunesDriftGuard(unittest.TestCase):
    """Task 9c (A8 drift guard): PVE still (or again) prunes into an ACTIVE datastore."""

    def setUp(self) -> None:
        set_language("de")

    def rows(self, mode="active", **over) -> list[Check]:
        pve = ({"host": HOST_A, "store": "store-a", "ns": "berlin", "what": "Storage pbs-a", "keep": "letzte 3"},)
        ctx = context(**({"ds_modes": {(HOST_A, "store-a"): mode}, "pve": pve} | over))
        return of(run(ctx, healthy()), "pve_prunes")

    def test_a_pve_retention_into_an_active_datastore_is_missing(self) -> None:
        (row,) = self.rows()
        self.assertIs(row.ok, False)
        self.assertIn("PVE prunt auf Vault One / store-a: Storage pbs-a · letzte 3", row.title)
        self.assertIn("Keep all", row.fix + " Keep all")  # where to switch it off
        self.assertIn("Alle behalten", row.fix)

    def test_a_do_not_prune_namespace_says_pve_prunes_it_anyway(self) -> None:
        (row,) = self.rows(ns_rows={(HOST_A, "store-a", "berlin"): {"no_prune": True}})
        self.assertIn("Namespace berlin ist auf „nicht prunen“ gesetzt – PVE prunt ihn trotzdem.", row.detail)

    def test_an_unknown_storage_retention_is_not_determinable(self) -> None:
        pve = ({"host": HOST_A, "store": "store-a", "ns": "berlin", "what": "Storage pbs-a", "unknown": True,
                "keep": "kann nicht festgestellt werden"},)  # fmt: skip
        (row,) = self.rows(pve=pve)
        self.assertIsNone(row.ok)
        self.assertFalse(row.info)
        self.assertIn("kann nicht festgestellt werden", row.title)

    def test_dry_run_and_no_pve_retention(self) -> None:
        (dry,) = self.rows("dry_run")
        self.assertTrue(dry.info)
        (clean,) = self.rows(pve=())
        self.assertIs(clean.ok, True)


def test_a_datastore_in_dry_run_without_a_recorded_start_is_ready() -> None:
    # no minimum time in dry run: the mode alone counts, also for rows from before the start was recorded
    from datetime import UTC, datetime

    from app.services.conductor import readiness

    check = readiness._dry_run_row({"mode": "dry_run", "dry_run_since": None}, datetime(2026, 11, 29, tzinfo=UTC))
    assert check.ok is True
    assert (
        readiness._dry_run_row({"mode": "off", "dry_run_since": None}, datetime(2026, 11, 29, tzinfo=UTC)).ok is False
    )
