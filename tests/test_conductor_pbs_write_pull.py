"""Stage 4: the writer's calls for Backup Sentinel's own pull jobs and the emergency sync job (against the fake, which
answers by the PBS schema), and what they refuse before anything is sent."""

import ast
import inspect
from datetime import UTC, datetime

import pytest
from fake_pbs import FakePbs

from app.services.conductor import offsite_ids, pbs_write
from app.services.conductor.settings import MARK

DST = "pbs-frankfurt.example.com"
SRC = "pbs-berlin.example.com"
TOKEN = "backup-sentinel@pbs!main-collector"
CONN = {"api_url": f"https://{DST}:8007", "api_token_id": TOKEN, "api_token_secret": "s3cr3t-xyz"}
JOB = "bs-pull-0123456789abcdef-0"
ESYNC = "bs-esync-0123456789abcdef"
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
WHERE = {"store": "nas-off", "remote": "berlin", "remote_store": "nas-a"}
EXPECT = {**WHERE, "ns": "", "remote_ns": "", "group": "vm/100", "owner": "root@pam", "encrypted_only": True,
          "verified_only": True}  # fmt: skip
VERIFY_UPID = f"UPID:pbs-frankfurt:00001001:00002001:00000001:6A000000:verify_group:nas\\x2doff\\x3avm-100:{TOKEN}:"
SYNCJOB_UPID_OF_ROOT = (
    "UPID:pbs-frankfurt:00001001:00002001:00000001:6A000000:syncjob:berlin\\x3anas\\x2da\\x3anas\\x2doff\\x3a\\x3a"
    "s\\x2d1234abcd\\x2d0001:root@pam:"
)


@pytest.fixture
def src(monkeypatch) -> FakePbs:
    f = FakePbs(SRC, authid=TOKEN)
    f.add_datastore("nas-a")
    f.patch(monkeypatch)
    return f


@pytest.fixture
def dst(monkeypatch, src) -> FakePbs:
    f = FakePbs(DST, authid=TOKEN)
    f.add_datastore("nas-off")
    f.add_remote("berlin", src, host="pbs-berlin")
    f.patch(monkeypatch)
    return f


def writes(fake: FakePbs) -> list:
    return [c for c in fake.calls if c[0] != "GET"]


def own_job(dst: FakePbs, **extra) -> None:
    dst.add_job("sync", JOB, store="nas-off", remote="berlin", **{"remote-store": "nas-a", "comment": MARK, **extra})


def test_the_ids_are_stable_short_and_prefixed() -> None:
    route = {"src_host": "pbs-berlin", "src_store": "nas-a", "src_ns": "", "dst_host": "pbs-frankfurt",
             "dst_store": "nas-off", "dst_ns": "site-a"}  # fmt: skip
    key = offsite_ids.route_key(route)
    assert len(key) == 16 and offsite_ids.route_key(dict(route)) == key
    assert offsite_ids.pull_job_id(route, 3) == f"bs-pull-{key}-3" and len(offsite_ids.pull_job_id(route, 3)) <= 32
    assert offsite_ids.emergency_sync_job_id(route) == f"bs-esync-{key}"
    assert len(offsite_ids.emergency_sync_job_id(route, 9)) <= 32
    assert offsite_ids.is_own_pull_job(offsite_ids.pull_job_id(route, 0))
    assert not offsite_ids.is_own_pull_job("s-1234abcd-0001")
    with pytest.raises(ValueError):
        offsite_ids.pull_job_id(route, offsite_ids.MAX_SLOTS)


def test_a_pull_job_is_created_without_schedule_and_never_removes_vanished(dst) -> None:
    pbs_write.create_pull_job(CONN, JOB, store="nas-off", remote="berlin", remote_store="nas-a",
                              owner="backup@pbs", comment="pull slot")  # fmt: skip
    method, path, params = dst.calls[-1]
    assert (method, path) == ("POST", "/config/sync")
    assert "schedule" not in params and params["remove-vanished"] == "0"
    assert (params["transfer-last"], params["verified-only"], params["encrypted-only"], params["max-depth"]) == (
        "1", "1", "1", "0"
    )  # fmt: skip
    assert params["comment"].startswith(MARK) and params["owner"] == "backup@pbs"
    assert dst.jobs["sync"][JOB]["remove-vanished"] is False


def test_a_pull_job_keeps_the_taken_over_jobs_flags(dst) -> None:
    pbs_write.create_pull_job(CONN, JOB, store="nas-off", remote="berlin", remote_store="nas-a",
                              owner="root@pam", comment="x", encrypted_only=False)  # fmt: skip
    assert dst.jobs["sync"][JOB]["encrypted-only"] is False and dst.jobs["sync"][JOB]["verified-only"] is True


def test_create_pull_job_refuses_a_foreign_id_and_a_bad_owner(dst) -> None:
    for job_id, owner in (("s-1234abcd-0001", "root@pam"), (JOB, "root"), (JOB, "a b@pam"), ("bs-esync-x123", "x@y")):
        with pytest.raises(ValueError):
            pbs_write.create_pull_job(CONN, job_id, store="nas-off", remote="berlin", remote_store="nas-a",
                                      owner=owner, comment="x")  # fmt: skip
    assert not writes(dst)


def test_prepare_sets_one_group_filter_the_owner_and_removes_a_stale_namespace(dst) -> None:
    own_job(dst, ns="old")
    pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="", remote_ns="site-a", group="vm/100", owner="root@pam", rate_in="")
    job = dst.jobs["sync"][JOB]
    assert job["group-filter"] == ["group:vm/100"] and job["owner"] == "root@pam"
    assert job["remote-ns"] == "site-a" and "ns" not in job
    assert job["transfer-last"] == 1 and job["max-depth"] == 0 and job["remove-vanished"] is False
    (put,) = [c for c in writes(dst) if c[0] == "PUT"]  # one write: the stale namespace goes in the same PUT
    assert put[2]["delete"] == "ns" and "digest" in put[2] and put[2]["resync-corrupt"] == "0"


def test_prepare_sets_namespaces_and_rate(dst) -> None:
    own_job(dst, **{"rate-in": "10MiB"})
    pbs_write.prepare_pull(
        CONN, JOB, **WHERE, ns="site-a", remote_ns="", group="ct/7", owner="backup@pbs", rate_in="50MiB"
    )
    job = dst.jobs["sync"][JOB]
    assert (job["ns"], job["rate-in"], job["group-filter"]) == ("site-a", "50MiB", ["group:ct/7"])
    pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="site-a", remote_ns="", group="ct/7", owner="backup@pbs", rate_in="")
    assert "rate-in" not in dst.jobs["sync"][JOB]


def test_prepare_refuses_a_foreign_job_and_an_own_job_with_a_schedule(dst) -> None:
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment="weekly")
    dst.add_job("sync", JOB, store="nas-off", comment=MARK, schedule="fri 18:00")
    dst.add_job("sync", "bs-pull-foreign000000000-1", store="nas-off", comment="someone else")
    for job_id in ("s-1234abcd-0001", JOB, "bs-pull-foreign000000000-1"):
        with pytest.raises(ValueError):
            pbs_write.prepare_pull(
                CONN, job_id, **WHERE, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in=""
            )
    assert not writes(dst)


def test_prepare_refuses_bad_values_before_reading(dst) -> None:
    own_job(dst)
    for kwargs in (
        {"group": "vm/1 00"}, {"group": "100"}, {"owner": "nobody"}, {"rate_in": "fast"}, {"ns": "a//b"},
    ):  # fmt: skip
        args = {**WHERE, "ns": "", "remote_ns": "", "group": "vm/100", "owner": "root@pam", "rate_in": "", **kwargs}
        with pytest.raises(ValueError):
            pbs_write.prepare_pull(CONN, JOB, **args)
    assert not writes(dst)


def test_run_returns_the_upid_or_none(dst) -> None:
    own_job(dst)
    pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in="")
    upid = pbs_write.run_pull(CONN, JOB, expect=EXPECT)
    assert upid.startswith("UPID:pbs-frankfurt:") and ":syncjob:" in upid and upid.endswith(f":{TOKEN}:")
    assert dst.calls[-1][:2] == ("POST", f"/admin/sync/{JOB}/run")
    dst.finish(upid)
    dst.run_answer = "null"
    assert pbs_write.run_pull(CONN, JOB, expect=EXPECT) is None


def test_run_refuses_a_foreign_job_and_a_scheduled_own_one(dst) -> None:
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment=f"{MARK} but not ours by id")
    own_job(dst, schedule="daily")
    for job_id in ("s-1234abcd-0001", JOB):
        with pytest.raises(ValueError):
            pbs_write.run_pull(CONN, job_id, expect=EXPECT)
    assert not writes(dst)


def test_abort_own_pull_refuses_other_types_and_other_auth_ids(dst) -> None:
    with pytest.raises(ValueError):
        pbs_write.abort_own_pull(CONN, VERIFY_UPID, auth_id=TOKEN)
    with pytest.raises(ValueError):
        pbs_write.abort_own_pull(CONN, SYNCJOB_UPID_OF_ROOT, auth_id=TOKEN)
    assert not writes(dst)


def test_abort_own_pull_ends_the_run(dst) -> None:
    own_job(dst)
    pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in="")
    upid = pbs_write.run_pull(CONN, JOB, expect=EXPECT)
    pbs_write.abort_own_pull(CONN, upid, auth_id=TOKEN)
    (task,) = [t for t in dst.tasks if t["upid"] == upid]
    assert task["status"] == "sync aborted"


def test_the_emergency_job_sends_every_filter_as_its_own_key(dst) -> None:
    pbs_write.create_emergency_sync_job(CONN, ESYNC, store="nas-off", ns="", remote="berlin",
        remote_store="nas-a", remote_ns="", max_depth=None, owner="root@pam",
        filters=["exclude:group:vm/102", "exclude:group:ct/7"], rate_in="", schedule="2026-12-04 20:00",
        comment="x")  # fmt: skip
    job = dst.jobs["sync"][ESYNC]
    assert job["group-filter"] == ["exclude:group:vm/102", "exclude:group:ct/7"]
    assert job["verified-only"] is False and job["encrypted-only"] is True and job["remove-vanished"] is False
    assert job["schedule"] == "2026-12-04 20:00" and "max-depth" not in job and job["transfer-last"] == 1


def test_the_emergency_job_refuses_a_bad_filter_and_a_foreign_id(dst) -> None:
    base = {"store": "nas-off", "ns": "", "remote": "berlin", "remote_store": "nas-a", "remote_ns": "",
            "max_depth": 0, "owner": "root@pam", "rate_in": "", "schedule": "2026-12-04 20:00", "comment": "x"}  # fmt: skip
    for job_id, filters in ((ESYNC, ["exclude:vm/102"]), (ESYNC, "exclude:group:vm/1"), ("s-1234", [])):
        with pytest.raises(ValueError):
            pbs_write.create_emergency_sync_job(CONN, job_id, filters=filters, **base)
    assert not writes(dst)


def test_own_sync_filters_are_replaced_and_removed(dst) -> None:
    dst.add_job("sync", ESYNC, store="nas-off", comment=MARK, **{"group-filter": ["exclude:group:vm/1"]})
    pbs_write.set_own_sync_filters(CONN, ESYNC, ["type:vm", "exclude:group:vm/2"])
    assert dst.jobs["sync"][ESYNC]["group-filter"] == ["type:vm", "exclude:group:vm/2"]
    pbs_write.set_own_sync_filters(CONN, ESYNC, [])
    assert "group-filter" not in dst.jobs["sync"][ESYNC]
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment=MARK)
    with pytest.raises(ValueError):
        pbs_write.set_own_sync_filters(CONN, "s-1234abcd-0001", [])
    dst.add_job("sync", JOB, store="nas-off", comment=MARK)
    with pytest.raises(ValueError):  # a pull slot job gets its one filter only through prepare_pull
        pbs_write.set_own_sync_filters(CONN, JOB, ["type:vm"])


def test_a_sync_job_is_disabled_by_removing_its_schedule_and_restored_exactly(dst) -> None:
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", schedule="sat 18:15", owner="root@pam")
    pbs_write.set_job_disabled(CONN, "sync", "s-1234abcd-0001", True, schedule=None)
    assert "schedule" not in dst.jobs["sync"]["s-1234abcd-0001"]
    assert writes(dst)[-1][2]["delete"] == "schedule"
    with pytest.raises(ValueError):
        pbs_write.set_job_disabled(CONN, "sync", "s-1234abcd-0001", False, schedule=None)
    pbs_write.set_job_disabled(CONN, "sync", "s-1234abcd-0001", False, schedule="sat 18:15")
    assert dst.jobs["sync"]["s-1234abcd-0001"] == {"id": "s-1234abcd-0001", "store": "nas-off",
                                                    "schedule": "sat 18:15", "owner": "root@pam"}  # fmt: skip


def test_own_sync_jobs_are_rescheduled_and_deleted_only_when_ours(dst) -> None:
    dst.add_job("sync", ESYNC, store="nas-off", comment=MARK, schedule="2026-12-04 20:00")
    pbs_write.set_job_schedule(CONN, "sync", ESYNC, "2026-12-11 20:00")
    assert dst.jobs["sync"][ESYNC]["schedule"] == "2026-12-11 20:00"
    pbs_write.delete_own_job(CONN, "sync", ESYNC)
    assert ESYNC not in dst.jobs["sync"]
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment="weekly")
    with pytest.raises(ValueError):
        pbs_write.delete_own_job(CONN, "sync", "s-1234abcd-0001")
    assert "s-1234abcd-0001" in dst.jobs["sync"]


def _stage4_source() -> str:
    source = inspect.getsource(pbs_write)
    return source[source.index("# ----- sync (stage 4)") :]


def test_remove_vanished_cannot_be_sent_by_any_function() -> None:
    tree = ast.parse(_stage4_source())
    pairs = [
        (node.elts[0].value, node.elts[1].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Tuple) and len(node.elts) == 2 and all(isinstance(e, ast.Constant) for e in node.elts)
    ]
    dicts = [
        (k.value, v.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for k, v in zip(node.keys, node.values, strict=True)
        if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)
    ]
    sent = [v for k, v in pairs + dicts if k == "remove-vanished"]
    assert sent and set(sent) == {"0"}


def test_no_writer_function_changes_a_groups_owner() -> None:
    assert "change-owner" not in inspect.getsource(pbs_write)


# --- review I2: one PUT, and the run checks what was prepared ---


def test_prepare_sets_the_remote_again_and_deletes_several_keys_in_one_put(dst) -> None:
    own_job(dst, ns="old", **{"remote-ns": "old-src", "rate-in": "10MiB"})
    dst.jobs["sync"][JOB]["remote"] = "renamed-before"
    pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in="")
    (put,) = [c for c in writes(dst) if c[0] == "PUT"]
    assert sorted(put[2]["delete"]) == ["ns", "rate-in", "remote-ns"]
    job = dst.jobs["sync"][JOB]
    assert job["remote"] == "berlin" and not {"ns", "remote-ns", "rate-in"} & set(job)


def test_run_refuses_a_job_edited_between_prepare_and_run(dst) -> None:
    own_job(dst)
    for edit in ({"group-filter": ["type:vm"]}, {"remote": "elsewhere"}, {"owner": "backup@pbs"},
                 {"ns": "other"}, {"remove-vanished": True}, {"schedule": "daily"}, {"transfer-last": 0},
                 {"max-depth": 7}, {"encrypted-only": False}, {"verified-only": False}):  # fmt: skip
        dst.jobs["sync"][JOB] = {k: v for k, v in dst.jobs["sync"][JOB].items() if k not in edit}
        pbs_write.prepare_pull(CONN, JOB, **WHERE, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in="")
        dst.jobs["sync"][JOB].update(edit)
        with pytest.raises(ValueError, match="not as prepared"):
            pbs_write.run_pull(CONN, JOB, expect=EXPECT)
        dst.jobs["sync"][JOB].pop("schedule", None)
    assert not [c for c in writes(dst) if c[1].endswith("/run")]
    with pytest.raises(ValueError):
        pbs_write.run_pull(CONN, JOB, expect={"group": "vm/100"})


def test_the_emergency_job_keeps_encrypted_only_as_todays_job(dst) -> None:
    pbs_write.create_emergency_sync_job(CONN, ESYNC, store="nas-off", ns="", remote="berlin", remote_store="nas-a",
        remote_ns="", max_depth=None, owner="root@pam", filters=[], rate_in="", schedule="2026-12-04 20:00",
        comment="x", encrypted_only=False)  # fmt: skip
    assert dst.jobs["sync"][ESYNC]["encrypted-only"] is False
