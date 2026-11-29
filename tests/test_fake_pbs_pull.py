"""The fake PBS's pull (stage 4) models what the PBS source does (server/pull.rs, 4.1): filters first, then
transfer-last, nothing older than the newest local copy, the exact owner check, no protection carried."""

from datetime import UTC, datetime, timedelta

import pytest
from fake_pbs import FakePbs

from app.services import pbs
from app.services.conductor.settings import MARK

TOKEN = "backup-sentinel@pbs!main-collector"
DST = "pbs-frankfurt.example.com"
CONN = {"api_url": f"https://{DST}:8007", "api_token_id": TOKEN, "api_token_secret": "x"}
JOB = "bs-pull-0123456789abcdef-0"
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def pair(monkeypatch):
    src = FakePbs("pbs-berlin.example.com", authid=TOKEN)
    src.add_datastore("nas-a")
    dst = FakePbs(DST, authid=TOKEN)
    dst.add_datastore("nas-off")
    dst.add_remote("berlin", src, host="pbs-berlin")
    src.patch(monkeypatch)
    dst.patch(monkeypatch)
    return src, dst


def job(dst, **extra):
    config = {"store": "nas-off", "remote": "berlin", "remote-store": "nas-a", "comment": MARK, "transfer-last": 1,
              "verified-only": True, "encrypted-only": True, "max-depth": 0, "owner": TOKEN,
              "group-filter": ["group:vm/100"]}  # fmt: skip
    config.update(extra)
    dst.add_job("sync", JOB, **config)


def run(dst) -> str:
    upid = dst.request("POST", f"/api2/json/admin/sync/{JOB}/run")
    dst.finish(upid)
    return upid


def times(dst, group="100"):
    return sorted(s["backup-time"] for s in dst.datastores["nas-off"]["snapshots"] if s["backup-id"] == group)


def test_the_fake_pull_copies_the_newest_verified_encrypted_snapshot_only(pair) -> None:
    src, dst = pair
    a = src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=3), verified="ok", encrypted=True)
    b = src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=2), verified="ok", encrypted=True)
    src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1), encrypted=True)  # not verified
    src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(hours=1), verified="ok")  # not encrypted
    src.add_snapshot("nas-a", "vm", "101", T0 - timedelta(days=1), verified="ok", encrypted=True)  # filtered out
    job(dst)
    run(dst)
    assert times(dst) == [b] and a != b and times(dst, "101") == []


def test_the_fake_pull_skips_what_is_older_than_the_newest_local_copy(pair) -> None:
    src, dst = pair
    old = src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=3), verified="ok", encrypted=True)
    dst.add_snapshot("nas-off", "vm", "100", T0 - timedelta(days=2), owner=TOKEN)
    job(dst, **{"transfer-last": 5})
    run(dst)
    assert old not in times(dst)


def test_a_pull_into_a_group_of_another_owner_ends_with_owner_check_failed(pair) -> None:
    src, dst = pair
    src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1), verified="ok", encrypted=True)
    dst.add_snapshot("nas-off", "vm", "100", T0 - timedelta(days=5), owner="root@pam")
    job(dst)
    upid = run(dst)
    (task,) = [t for t in dst.tasks if t["upid"] == upid]
    assert task["status"] == "sync failed with some errors." and len(times(dst)) == 1
    job(dst, owner="root@pam")
    upid = run(dst)
    assert next(t for t in dst.tasks if t["upid"] == upid)["status"] == "OK" and len(times(dst)) == 2


def test_the_fake_pull_does_not_carry_protection_and_a_new_group_gets_the_job_owner(pair) -> None:
    src, dst = pair
    src.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1), verified="ok", encrypted=True, protected=True)
    job(dst, owner="backup@pbs")
    run(dst)
    (copy,) = dst.datastores["nas-off"]["snapshots"]
    assert copy["protected"] is False and copy["verification"]["state"] == "ok"
    assert dst.datastores["nas-off"]["groups"][("", "vm", "100")]["owner"] == "backup@pbs"
    assert pbs.fetch_group_owner(CONN, "nas-off", "", "vm/100") == "backup@pbs"
    assert pbs.fetch_group_owner(CONN, "nas-off", "", "vm/101") is None


def test_exclude_filters_win_and_types_include(pair) -> None:
    src, dst = pair
    for vmid in ("100", "102"):
        src.add_snapshot("nas-a", "vm", vmid, T0 - timedelta(days=1), verified="ok", encrypted=True)
    src.add_snapshot("nas-a", "ct", "7", T0 - timedelta(days=1), verified="ok", encrypted=True)
    job(dst, **{"group-filter": ["type:vm", "exclude:group:vm/102"]})
    del dst.jobs["sync"][JOB]["max-depth"]
    run(dst)
    groups = {s["backup-id"] for s in dst.datastores["nas-off"]["snapshots"]}
    assert groups == {"100"}


def test_a_second_run_of_a_running_job_is_refused(pair) -> None:
    _src, dst = pair
    job(dst)
    dst.request("POST", f"/api2/json/admin/sync/{JOB}/run")
    with pytest.raises(Exception, match="already running"):
        dst.request("POST", f"/api2/json/admin/sync/{JOB}/run")


def test_the_task_rows_carry_the_job_id(pair) -> None:
    _src, dst = pair
    job(dst, ns="site-a")
    upid = dst.request("POST", f"/api2/json/admin/sync/{JOB}/run")
    (running,) = [t for t in pbs.fetch_running_tasks(CONN) if t["upid"] == upid]
    assert running["job_id"] == JOB and running["kind"] == "sync" and running["ns"] == "site-a"
    assert running["user"] == TOKEN
    dst.finish(upid)
    (row,) = [t for t in pbs.fetch_pbs_task_history(CONN, T0 - timedelta(days=1)) if t["upid"] == upid]
    assert row["job_id"] == JOB and row["ok"] is True


def test_remotes_are_listed_and_the_timezone_is_stripped(pair) -> None:
    _src, dst = pair
    assert [r["name"] for r in dst.request("GET", "/api2/json/config/remote")] == ["berlin"]
    dst.timezone = "Europe/Berlin"
    original = dst._time

    def with_newline(params, node):  # seen live: "Europe/Berlin\n"
        return {**original(params, node), "timezone": "Europe/Berlin\n"}

    dst._routes = [(p, m, with_newline if h == original else h) for p, m, h in dst._routes]
    assert pbs.fetch_pbs_timezone(CONN) == "Europe/Berlin"


def test_own_sync_jobs_are_left_out_of_the_job_inventory(pair) -> None:
    _src, dst = pair
    job(dst)
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", remote="berlin", schedule="sat 18:15",
                **{"remote-store": "nas-a"})  # fmt: skip
    dst.add_job("sync", "bs-pull-foreign000000000-0", store="nas-off", comment="a human's",
                **{"remote-store": "nas-a"})  # fmt: skip
    ids = {j["job_id"] for j in pbs.fetch_pbs_job_configs(CONN) if j["kind"] == "sync"}
    assert ids == {"s-1234abcd-0001", "bs-pull-foreign000000000-0"}


def test_a_group_in_an_offsite_namespace_not_created_yet_is_new(pair) -> None:
    assert pbs.fetch_group_owner(CONN, "nas-off", "site-new", "vm/100") is None
