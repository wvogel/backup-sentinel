"""Stage 4: which sync jobs belong to a route, what Backup Sentinel would copy less than today (pure), and the route's
checklist against the fakes (gated)."""

import os
from datetime import timedelta

import pytest
from conductor_factories import guest

from app.services.conductor import route_readiness as rr
from app.services.conductor.model import Copy
from app.services.conductor.settings import MARK

ROUTE = {"id": 1, "src_host": "pbs-berlin", "src_store": "nas-a", "src_ns": "", "dst_host": "pbs-frankfurt",
         "dst_store": "nas-off", "dst_ns": "site-a", "remote_name": "berlin"}  # fmt: skip
EXACT = {"id": "s-1234abcd-0001", "host": "pbs-frankfurt", "store": "nas-off", "ns": "site-a", "remote": "berlin",
         "remote-store": "nas-a", "remote-ns": "", "owner": "root@pam", "schedule": "sat 18:15", "transfer-last": 1,
         "encrypted-only": True, "verified-only": True}  # fmt: skip
SRC = ("pbs-berlin", "nas-a")
DST = ("pbs-frankfurt", "nas-off")


def test_matching_jobs_tells_exact_from_overlapping() -> None:
    parent = {**EXACT, "id": "s-parent", "ns": ""}
    other_ns = {**EXACT, "id": "s-other", "ns": "site-b"}
    push = {"id": "s-push", "host": "pbs-berlin", "store": "nas-a", "remote": "frankfurt", "remote-store": "nas-off",
            "sync-direction": "push"}  # fmt: skip
    own = {**EXACT, "id": "bs-pull-0123456789abcdef-0", "comment": f"{MARK} pull slot"}
    other_source = {**EXACT, "id": "s-second", "remote-store": "nas-x1-volume1"}
    exact, overlapping = rr.matching_jobs(ROUTE, [EXACT, parent, other_ns, push, own, other_source], {})
    assert [j["id"] for j in exact] == ["s-1234abcd-0001"]
    assert sorted(j["id"] for j in overlapping) == ["s-parent", "s-push", "s-second"]


def test_apply_filters_as_pbs() -> None:
    assert rr.apply_filters(None, "vm/1") and rr.apply_filters([], "ct/7")
    assert rr.apply_filters(["type:vm"], "vm/1") and not rr.apply_filters(["type:vm"], "ct/7")
    assert not rr.apply_filters(["type:vm", "exclude:group:vm/102"], "vm/102")
    assert rr.apply_filters(["exclude:group:vm/102"], "vm/100")
    assert rr.apply_filters(["regex:^vm/1"], "vm/100") and not rr.apply_filters(["regex:^vm/1"], "vm/200")


def test_uncovered_lists_groups_of_no_guest_of_an_off_cluster_and_unencrypted() -> None:
    mine = guest(100, ds=SRC, offsite=DST, offsite_ns="site-a", route_id=1)
    elsewhere = guest(101, ds=SRC, offsite=("pbs-hamburg", "vault"), route_id=2)
    off_copy = Copy(2, 103, (*SRC, "", "vm/103"), (*DST, "site-a", "vm/103"))
    plain = {**EXACT, "encrypted-only": False}
    groups = [{"group": "vm/100", "encrypted": False}, "vm/101", "vm/102", "vm/103",
              {"group": "vm/104", "encrypted": True}, "ct/7"]  # fmt: skip
    found = rr.uncovered(ROUTE, [{**plain, "group-filter": ["type:vm"]}], groups, [mine, elsewhere], [off_copy])
    assert found == [("*", "copies_more"), ("vm/100", "unencrypted"), ("vm/101", "offsite_elsewhere"),
                     ("vm/102", "no_guest"), ("vm/103", "cluster_off"), ("vm/104", "no_guest")]  # fmt: skip
    assert rr.uncovered(ROUTE, [EXACT], ["vm/100"], [mine], []) == []


def test_a_guest_excluded_today_is_pulled_only_by_its_route_setting_and_shown() -> None:
    mine = guest(102, ds=SRC, offsite=DST, offsite_ns="site-a", route_id=1)
    job = {**EXACT, "group-filter": ["type:vm", "exclude:group:vm/102"]}
    assert rr.uncovered(ROUTE, [job], ["vm/102"], [mine], []) == []  # today's job does not copy it: not less
    assert rr.newly_pulled(ROUTE, [job], [mine]) == ["vm/102"]
    assert rr.newly_pulled(ROUTE, [job], [guest(102, ds=SRC)]) == []


def test_blocking_honours_info_drift_and_the_confirmation() -> None:
    rows = [rr.Check("route_pbs", True, "", "", ""), rr.Check("route_coverage", False, "", "", "", confirm="route:1"),
            rr.Check("route_protection", None, "", "", "", info=True), rr.Check("route_drift", False, "", "", "")]  # fmt: skip
    assert [c.key for c in rr.blocking(rows, confirmed=False)] == ["route_coverage"]
    assert rr.blocking(rows, confirmed=True) == []
    assert [c.key for c in rr.blocking([rr.Check("route_rights", None, "", "", "")], True)] == ["route_rights"]


# --- gated: the checklist against the fakes --------------------------------------------------------------

gated = pytest.mark.skipif(os.environ.get("BSENTINEL_DB_TESTS") != "1", reason="database tests")
DS_RIGHTS = {"Datastore.Backup": 1, "Datastore.Modify": 1, "Datastore.Audit": 1}


def ready(w, *, modify=True, remote_read=True):
    from offsite_world import NOW

    from app import db
    from app.services.conductor import engine, observer

    w.dst.version["version"] = "4.2"
    w.dst.permissions["/datastore/nas-off"] = {k: 1 for k in DS_RIGHTS if modify or k != "Datastore.Modify"}
    if remote_read:
        w.dst.permissions["/remote/berlin/nas-a"] = {"Remote.Read": 1}
    db.set_route_mode(w.route_id, "dry_run")
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_route SET dry_run_since = %s WHERE id = %s", (NOW - timedelta(days=2), w.route_id)
        )
        conn.commit()
    engine._set_last((observer.Observation(w.state(NOW)), []))


@pytest.fixture
def w(monkeypatch):
    from offsite_world import OffsiteWorld

    from app import db
    from app.services.conductor import engine

    db.init_db()
    world = OffsiteWorld(monkeypatch)
    yield world
    world.close()
    engine.reset()


def by_key(checks):
    return {c.key: c for c in checks}


@gated
def test_check_route_refuses_below_pbs_4_1_and_without_remote_read(w) -> None:
    from offsite_world import NOW

    ready(w, remote_read=False)
    w.dst.version["version"] = "4.0"
    checks = by_key(rr.check_route(w.route_id, now=NOW))
    assert checks["route_pbs"].ok is False and "4.0" in checks["route_pbs"].detail
    assert checks["route_rights"].ok is False and "Remote.Read" in checks["route_rights"].detail
    assert "--conductor-remote berlin/nas-a" in checks["route_rights"].fix


@gated
def test_route_owner_is_a_cross_for_root_owned_groups_without_datastore_modify(w) -> None:
    from offsite_world import NOW

    ready(w, modify=False)
    w.dst.add_snapshot("nas-off", "vm", "100", NOW - timedelta(days=8), owner="root@pam")
    checks = by_key(rr.check_route(w.route_id, now=NOW))
    assert checks["route_owner"].ok is False and "vm/100" in checks["route_owner"].detail


@gated
def test_route_owner_names_root_pam_as_the_pulls_owner_when_rights_are_there(w) -> None:
    from offsite_world import NOW, OLD_JOB

    ready(w)
    w.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", owner="root@pam", schedule="sat 18:15",
                  **{"remote-store": "nas-a"})  # fmt: skip
    w.dst.add_snapshot("nas-off", "vm", "100", NOW - timedelta(days=8), owner="root@pam")
    w.dst.add_snapshot("nas-off", "vm", "101", NOW - timedelta(days=8), owner="backup@pbs")  # mixed, seen live
    checks = by_key(rr.check_route(w.route_id, now=NOW))
    owner = checks["route_owner"]
    assert owner.ok is True and "root@pam (1)" in owner.detail and "backup@pbs (1)" in owner.detail
    assert "vm/101 (backup@pbs)" in owner.detail  # differs from today's job's owner: shown
    assert checks["route_jobs"].ok is True and OLD_JOB in checks["route_jobs"].detail
    assert checks["route_remote"].ok and checks["route_source"].ok and checks["route_dry_run"].ok


@gated
def test_a_job_of_another_route_into_the_same_namespace_does_not_block(w) -> None:
    from offsite_world import DST as DST_HOST
    from offsite_world import NOW
    from offsite_world import SRC as SRC_HOST

    from app import db

    ready(w)
    db.upsert_conductor_route(src_host=SRC_HOST, src_store="nas-x1-volume1", src_ns="", dst_host=DST_HOST,
                              dst_store="nas-off", dst_ns="", remote_name="berlin")  # fmt: skip
    w.dst.add_job("sync", "s-second", store="nas-off", remote="berlin", **{"remote-store": "nas-x1-volume1"})
    w.dst.add_job("sync", "s-stray", store="nas-off", remote="other", **{"remote-store": "nas-q"})
    jobs = by_key(rr.check_route(w.route_id, now=NOW))["route_jobs"]
    assert jobs.ok is False and "s-stray" in jobs.detail and "s-second" in jobs.detail


@gated
def test_a_push_job_of_the_source_pbs_towards_the_offsite_store_blocks(w) -> None:
    from offsite_world import NOW

    from app.services.pbs import fetch_sync_job_configs

    ready(w)
    w.src.add_job("sync", "s-push", store="nas-a", remote="frankfurt", **{"remote-store": "nas-off",
                  "sync-direction": "push"})  # fmt: skip
    assert [j["id"] for j in fetch_sync_job_configs(dict(w.src_conn))] == ["s-push"]  # asked with all directions
    assert w.src.request("GET", "/api2/json/config/sync") == []  # PBS's default lists pull jobs only
    jobs = by_key(rr.check_route(w.route_id, now=NOW))["route_jobs"]
    assert jobs.ok is False and "s-push" in jobs.detail


# --- review I4: sub-namespaces and the flags of today's job ---


def test_uncovered_sees_groups_below_the_source_namespace_down_to_the_jobs_depth() -> None:
    route = {**ROUTE, "src_ns": "site-a"}
    job = {**EXACT, "remote-ns": "site-a"}  # no max-depth: recursive, as real jobs are
    inner = guest(105, ds=SRC, ns="site-a/inner", offsite=DST, offsite_ns="site-a/inner", route_id=1)
    groups = [{"ns": "site-a/inner", "group": "vm/105"}, {"ns": "site-a/inner", "group": "vm/106"},
              {"ns": "site-b", "group": "vm/107"}]  # fmt: skip
    assert rr.uncovered(route, [job], groups, [inner], []) == [("inner/vm/106", "no_guest")]
    flat = {**job, "max-depth": 0}  # a job that copies only its own namespace does not copy inner ones
    assert rr.uncovered(route, [flat], groups, [], []) == []
    assert rr.newly_pulled(route, [flat], [inner]) == ["vm/105"]


def test_copies_more_flags_transfer_last_and_verified_only() -> None:
    assert not rr.copies_more(EXACT)
    assert rr.copies_more({**EXACT, "transfer-last": 2})
    assert rr.copies_more({k: v for k, v in EXACT.items() if k != "verified-only"})
    assert rr.copies_more({k: v for k, v in EXACT.items() if k != "transfer-last"})


@gated
def test_the_coverage_row_reads_the_source_sub_namespaces(w) -> None:
    from offsite_world import NOW, OLD_JOB

    ready(w)
    w.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", owner="root@pam", schedule="sat 18:15",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True, "verified-only": True})  # fmt: skip
    w.src.add_snapshot("nas-a", "vm", "300", NOW - timedelta(days=1), ns="deep", verified="ok", encrypted=True)
    coverage = by_key(rr.check_route(w.route_id, now=NOW))["route_coverage"]
    assert coverage.ok is False and "deep/vm/300" in coverage.detail


@gated
def test_coverage_is_unknown_without_a_recent_observation(w) -> None:
    from offsite_world import NOW, OLD_JOB

    from app.services.conductor import engine

    ready(w)
    w.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", owner="root@pam", schedule="sat 18:15",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True, "verified-only": True})  # fmt: skip
    engine.reset()  # no tick yet (a route alone in Dry-Run is just starting)
    checks = by_key(rr.check_route(w.route_id, now=NOW))
    assert checks["route_coverage"].ok is None and not checks["route_coverage"].confirm
    assert checks["route_dry_run"].ok is True  # no minimum time
    ready(w)
    assert by_key(rr.check_route(w.route_id, now=NOW + timedelta(hours=1)))["route_coverage"].ok is None  # stale


def test_the_fix_names_the_slug_of_the_checked_token() -> None:
    assert rr.token_slug("backup-sentinel@pbs!pve-berlin-collector") == "pve-berlin"
    assert rr.token_slug("sentinel@pbs!conductor") == "<slug>"


# --- after the merge with stage 3: the cluster's gate and the route's gate stay apart ---


def test_route_rows_never_block_a_clusters_activation() -> None:
    from app.services.conductor import cluster_takeover, readiness_backup
    from app.services.conductor.readiness import Check

    assert not set(rr.KEYS) & (readiness_backup.GATE_KINDS | set(readiness_backup.KINDS))
    failing = [Check(key, ok, key, "", "") for key in rr.KEYS for ok in (False, None)]
    assert cluster_takeover.gate_of(failing) == []
    assert not [c for c in failing if readiness_backup.blocks_activation(c)]


@gated
def test_a_stopped_cluster_off_and_its_rows_do_not_block_the_route(w) -> None:
    from offsite_world import NOW, OLD_JOB

    from app import db

    ready(w)
    w.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", owner="root@pam", schedule="sat 18:15",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True, "verified-only": True})  # fmt: skip
    before = rr.check_route(w.route_id, now=NOW)
    db.set_conductor_cluster(w.cid, mode="off")  # nothing a cluster's checklist would accept
    db.set_switch("cluster", str(w.cid), "stop", None, "alice@example.com")
    after = rr.check_route(w.route_id, now=NOW)
    assert {c.kind for c in after} <= set(rr.KEYS)  # only the route's own rows
    assert [c.key for c in rr.blocking(after, True)] == [c.key for c in rr.blocking(before, True)]


def test_a_guest_gone_from_pve_is_no_copy_less_than_today() -> None:
    from dataclasses import replace

    gone = replace(guest(100, ds=SRC, offsite=DST, offsite_ns="site-a", route_id=1), gone=True)
    assert rr.uncovered(ROUTE, [EXACT], ["vm/100"], [gone], []) == []  # Backup Sentinel still pulls it (its last copy)
