"""The one module that writes to a PBS: exact method, path and parameters of every call, and what it refuses
(run against the fake, which answers by the PBS schema and the shapes seen live)."""

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
from fake_pbs import FakePbs

from app.services.api_client import APIError
from app.services.conductor import pbs_write
from app.services.conductor.settings import MARK

HOST = "pbs-frankfurt.example.com"
CONN = {"api_url": f"https://{HOST}:8007", "api_token_id": "sentinel@pbs!conductor", "api_token_secret": "s3cr3t-xyz"}
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
AUTH = CONN["api_token_id"]
GC_UPID = "UPID:pbs-frankfurt:00001001:00002001:00000001:6A000000:garbage_collection:nas\\x2da:sentinel@pbs!conductor:"


@pytest.fixture
def fake(monkeypatch) -> FakePbs:
    f = FakePbs(HOST)
    f.add_datastore("nas-a", **{"gc-schedule": "sat 03:00"})
    f.patch(monkeypatch)
    return f


def writes(fake: FakePbs) -> list[tuple[str, str, dict]]:
    """The write calls, the `digest` parameter left out (tests of the digest look at fake.calls themselves)."""
    return [(m, p, {k: v for k, v in d.items() if k != "digest"}) for m, p, d in fake.calls if m != "GET"]


def snaps(fake: FakePbs, n: int = 4, ns: str = "") -> list[int]:
    return [fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=i + 1), ns=ns) for i in range(n)]


# ----- GC ------------------------------------------------------------------------------


def test_start_gc_posts_without_parameters_and_returns_the_upid(fake: FakePbs) -> None:
    upid = pbs_write.start_gc(CONN, "nas-a")
    assert upid.startswith("UPID:pbs-frankfurt:") and ":garbage_collection:" in upid
    assert writes(fake) == [("POST", "/admin/datastore/nas-a/gc", {})]


def test_a_second_gc_is_pbs_400_and_nothing_else_is_sent(fake: FakePbs) -> None:
    pbs_write.start_gc(CONN, "nas-a")
    with pytest.raises(APIError, match="already running") as caught:
        pbs_write.start_gc(CONN, "nas-a")
    assert caught.value.status == 400


def test_gc_schedule_is_set_and_removed_one_property_per_call(fake: FakePbs) -> None:
    pbs_write.set_gc_schedule(CONN, "nas-a", None)
    pbs_write.set_gc_schedule(CONN, "nas-a", "sun 4:00")
    assert writes(fake) == [
        ("PUT", "/config/datastore/nas-a", {"delete": "gc-schedule"}),
        ("PUT", "/config/datastore/nas-a", {"gc-schedule": "sun 4:00"}),
    ]
    assert fake.datastores["nas-a"]["gc-schedule"] == "sun 4:00"
    with pytest.raises(ValueError):
        pbs_write.set_gc_schedule(CONN, "nas-a", "  ")
    assert len(writes(fake)) == 2


# ----- verify --------------------------------------------------------------------------


def test_verify_of_a_group_in_the_root_namespace_sends_no_ns_and_no_time(fake: FakePbs) -> None:
    snaps(fake, 1)
    upid = pbs_write.start_verify(
        CONN, "nas-a", "", "vm/100", ignore_verified=True, outdated_after_days=None, read_threads=None
    )
    assert upid.startswith("UPID:")
    assert writes(fake) == [
        ("POST", "/admin/datastore/nas-a/verify", {"backup-type": "vm", "backup-id": "100", "ignore-verified": "1"})
    ]


def test_verify_sends_ignore_verified_explicitly_also_when_false(fake: FakePbs) -> None:
    snaps(fake, 1)
    pbs_write.start_verify(
        CONN, "nas-a", "", "vm/100", ignore_verified=False, outdated_after_days=None, read_threads=None
    )
    assert writes(fake)[0][2]["ignore-verified"] == "0"


def test_verify_of_a_snapshot_in_a_namespace_with_all_options(fake: FakePbs) -> None:
    stamp = snaps(fake, 1, ns="berlin/web")[0]
    pbs_write.start_verify(
        CONN,
        "nas-a",
        "berlin/web",
        "vm/100",
        ignore_verified=False,
        outdated_after_days=7,
        read_threads=1,
        snapshot=datetime.fromtimestamp(stamp, UTC),
    )
    assert writes(fake) == [
        (
            "POST",
            "/admin/datastore/nas-a/verify",
            {
                "backup-type": "vm",
                "backup-id": "100",
                "ns": "berlin/web",
                "backup-time": str(stamp),
                "ignore-verified": "0",
                "outdated-after": "7",
                "read-threads": "1",
            },
        )
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"group": "100"},
        {"group": "vm/"},
        {"group": "vm/1/2"},
        {"group": "xx/100"},
        {"ns": "a//b"},
        {"ns": "/a"},
        {"outdated_after_days": 0},
        {"outdated_after_days": True},
        {"read_threads": 0},
        {"read_threads": 33},
        {"ignore_verified": 1},
        {"snapshot": datetime(2026, 11, 28, 12, 0)},  # naive
        {"store": "x"},
    ],
)
def test_verify_refuses_bad_input_and_sends_nothing(fake: FakePbs, kwargs: dict) -> None:
    args = {
        "store": "nas-a",
        "ns": "",
        "group": "vm/100",
        "ignore_verified": True,
        "outdated_after_days": None,
        "read_threads": None,
    }
    args.update(kwargs)
    with pytest.raises(ValueError):
        pbs_write.start_verify(CONN, **args)
    assert fake.calls == []


# ----- prune ---------------------------------------------------------------------------


def test_prune_sends_the_group_and_the_valid_keep_options_only(fake: FakePbs) -> None:
    stamps = snaps(fake, 4)
    rows = pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 2, "keep-monthly": 1})
    assert writes(fake) == [
        (
            "POST",
            "/admin/datastore/nas-a/prune",
            {"backup-type": "vm", "backup-id": "100", "keep-last": "2", "keep-monthly": "1"},
        )
    ]
    assert [r["backup-time"] for r in rows] == sorted(stamps)  # PBS's rows, oldest first
    assert sum(1 for r in rows if not r["keep"]) == 2
    assert len(fake.datastores["nas-a"]["snapshots"]) == 2  # really pruned, the newest two stay


def test_prune_in_a_namespace_sends_ns_and_never_use_task_or_dry_run(fake: FakePbs) -> None:
    snaps(fake, 3, ns="berlin")
    pbs_write.prune_group(CONN, "nas-a", "berlin", "vm/100", {"keep-last": 1})
    (_, _, params) = writes(fake)[0]
    assert params["ns"] == "berlin"
    assert "dry-run" not in params and "use-task" not in params


def test_prune_dry_run_is_only_sent_through_the_keyword_and_deletes_nothing(fake: FakePbs) -> None:
    snaps(fake, 4)
    rows = pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 1}, dry_run=True)
    assert writes(fake)[0][2]["dry-run"] == "1"
    assert sum(1 for r in rows if not r["keep"]) == 3
    assert len(fake.datastores["nas-a"]["snapshots"]) == 4


def test_prune_refuses_an_empty_retention(fake: FakePbs) -> None:
    snaps(fake, 2)
    for keep in ({}, None):
        with pytest.raises(ValueError):
            pbs_write.prune_group(CONN, "nas-a", "", "vm/100", keep)  # type: ignore[arg-type]
    assert fake.calls == [] and len(fake.datastores["nas-a"]["snapshots"]) == 2


@pytest.mark.parametrize(
    "keep",
    [
        {"keep-last": 0},
        {"keep-daily": 0, "keep-weekly": 0},
        {"keep-last": -1},
        {"keep-last": 1, "keep-daily": 0},
        {"keep-weekly": True},
        {"keep-last": "3"},
        {"keep-last": 1.5},
        {"keep-forever": 1},
        {"keep-last": 1, "dry-run": 1},
        {"dry-run": 1},
        {"backup-id": 5, "keep-last": 1},
    ],
)
def test_prune_refuses_an_unknown_key_or_a_value_below_one(fake: FakePbs, keep: dict) -> None:
    snaps(fake, 2)
    with pytest.raises(ValueError):
        pbs_write.prune_group(CONN, "nas-a", "", "vm/100", keep)
    assert fake.calls == []


def test_prune_refuses_a_bad_group_and_a_bad_dry_run_flag(fake: FakePbs) -> None:
    for group in ("100", "vm/100/x", "../vm/1", ""):
        with pytest.raises(ValueError):
            pbs_write.prune_group(CONN, "nas-a", "", group, {"keep-last": 1})
    with pytest.raises(ValueError):
        pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 1}, dry_run="1")  # type: ignore[arg-type]
    assert fake.calls == []


# ----- abort ---------------------------------------------------------------------------


def test_abort_sends_delete_with_the_upid_as_one_encoded_path_segment(fake: FakePbs) -> None:
    snaps(fake, 1)
    upid = pbs_write.start_verify(
        CONN, "nas-a", "", "vm/100", ignore_verified=False, outdated_after_days=None, read_threads=1
    )
    assert pbs_write.abort_task(CONN, auth_id=AUTH, upid=upid) is None
    assert writes(fake)[-1] == ("DELETE", f"/nodes/localhost/tasks/{quote(upid, safe='')}", {})
    assert "/" not in writes(fake)[-1][1].rsplit("/tasks/", 1)[1] and ":" not in writes(fake)[-1][1]
    assert fake.request("GET", f"/nodes/localhost/tasks/{quote(upid, safe='')}/status")["status"] == "stopped"


def test_abort_refuses_a_garbage_collection_by_construction(fake: FakePbs) -> None:
    upid = pbs_write.start_gc(CONN, "nas-a")
    with pytest.raises(ValueError, match="only a verify"):
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=upid)
    with pytest.raises(ValueError):
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=GC_UPID)
    assert not any(c[0] == "DELETE" for c in fake.calls)
    assert fake.request("GET", "/nodes/localhost/tasks", {"running": "1"})[0]["upid"] == upid  # still running


@pytest.mark.parametrize(
    "upid", ["", "garbage", "upid:x", "UPID", "UPID:node:1:2:3:4", "UPID:node:1:2:3:4::id:user:", "../tasks/UPID:x"]
)
def test_abort_refuses_what_is_not_a_upid(fake: FakePbs, upid: str) -> None:
    with pytest.raises(ValueError):
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=upid)
    assert fake.calls == []


# ----- jobs: disable and restore --------------------------------------------------------


def test_a_prune_job_is_disabled_with_the_flag_and_restored_by_deleting_it(fake: FakePbs) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily", **{"keep-last": 3, "ns": "berlin"})
    pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001", True, schedule=None)
    assert fake.jobs["prune"]["s-12345678-0001"]["disable"] is True
    pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001", False, schedule=None)
    assert "disable" not in fake.jobs["prune"]["s-12345678-0001"]  # exactly as before
    assert writes(fake) == [
        ("PUT", "/config/prune/s-12345678-0001", {"disable": "1"}),
        ("PUT", "/config/prune/s-12345678-0001", {"delete": "disable"}),
    ]
    job = fake.jobs["prune"]["s-12345678-0001"]
    assert (job["keep-last"], job["ns"], job["store"], job["schedule"]) == (3, "berlin", "nas-a", "daily")


def test_a_verify_job_is_disabled_by_removing_the_schedule_and_restored_with_it(fake: FakePbs) -> None:
    fake.add_job("verify", "v-12345678-0001", store="nas-a", schedule="sat 1:00", **{"outdated-after": 30})
    pbs_write.set_job_disabled(CONN, "verify", "v-12345678-0001", True, schedule="ignored")
    assert "schedule" not in fake.jobs["verify"]["v-12345678-0001"]
    pbs_write.set_job_disabled(CONN, "verify", "v-12345678-0001", False, schedule="sat 1:00")
    assert fake.jobs["verify"]["v-12345678-0001"]["schedule"] == "sat 1:00"
    assert writes(fake) == [
        ("PUT", "/config/verify/v-12345678-0001", {"delete": "schedule"}),
        ("PUT", "/config/verify/v-12345678-0001", {"schedule": "sat 1:00"}),
    ]
    assert fake.jobs["verify"]["v-12345678-0001"]["outdated-after"] == 30


def test_restoring_a_verify_job_without_a_remembered_schedule_is_refused(fake: FakePbs) -> None:
    fake.add_job("verify", "v-12345678-0001", store="nas-a")
    for schedule in (None, "", "  "):
        with pytest.raises(ValueError):
            pbs_write.set_job_disabled(CONN, "verify", "v-12345678-0001", False, schedule=schedule)
    assert fake.calls == []


def test_disable_refuses_a_bad_kind_and_job_id(fake: FakePbs) -> None:
    # stage 4: "sync" is a job kind now (a taken-over sync job loses and regains its schedule)
    for kind, job in (("gc", "s-12345678-0001"), ("prune", "../x"), ("prune", "a/b"), ("prune", "x")):
        with pytest.raises(ValueError):
            pbs_write.set_job_disabled(CONN, kind, job, True, schedule=None)  # type: ignore[arg-type]
    assert fake.calls == []


# ----- jobs of our own ------------------------------------------------------------------


def test_create_prune_job_carries_the_mark_in_its_comment(fake: FakePbs) -> None:
    pbs_write.create_prune_job(
        CONN,
        "bs-emg-nas-a",
        "nas-a",
        "",
        "2026-12-06 03:00",
        {"keep-daily": 7, "keep-last": 3},
        "emergency",
        max_depth=0,
    )
    assert writes(fake) == [
        (
            "POST",
            "/config/prune",
            {
                "id": "bs-emg-nas-a",
                "store": "nas-a",
                "schedule": "2026-12-06 03:00",
                "keep-last": "3",
                "keep-daily": "7",
                "max-depth": "0",
                "comment": f"{MARK} emergency",
            },
        )
    ]
    assert MARK in fake.jobs["prune"]["bs-emg-nas-a"]["comment"]


def test_create_prune_job_keeps_a_leading_mark_and_sends_ns_and_depth_when_given(fake: FakePbs) -> None:
    pbs_write.create_prune_job(CONN, "bs-emg-1", "nas-a", "berlin", "daily", {"keep-last": 1}, f"{MARK} y", max_depth=2)
    sent = writes(fake)[0][2]
    assert sent["comment"] == f"{MARK} y" and sent["ns"] == "berlin" and sent["max-depth"] == "2"


def test_create_prune_job_needs_max_depth_and_a_bs_id_a_valid_depth_and_a_clean_comment(fake: FakePbs) -> None:
    with pytest.raises(TypeError):  # required keyword: an omission can never mean "all sub-namespaces"
        pbs_write.create_prune_job(CONN, "bs-emg-1", "nas-a", "", "daily", {"keep-last": 1}, "c")  # type: ignore[call-arg]
    base = {"store": "nas-a", "ns": "", "schedule": "daily", "keep": {"keep-last": 1}, "comment": "c", "max_depth": 0}
    for bad in (
        {"job_id": "own-job-1"},
        {"job_id": "emg-bs-1"},
        {"max_depth": -1},
        {"max_depth": 8},
        {"max_depth": True},
        {"max_depth": None},
        {"comment": "x" * 113},  # with the mark in front: 129
        {"comment": "line\nbreak"},
        {"comment": "tab\there"},
        {"ns": "a/b/c/d/e/f/g/h/i"},
        {"ns": "a\n"},
    ):
        with pytest.raises(ValueError):
            pbs_write.create_prune_job(CONN, **{"job_id": "bs-emg-1", **base, **bad})
    assert fake.calls == []
    pbs_write.create_prune_job(CONN, **{"job_id": "bs-emg-1", **base, "comment": "x" * 112})  # 128 with the mark


def test_create_prune_job_refuses_a_retention_that_is_not_valid(fake: FakePbs) -> None:
    for keep in ({}, {"keep-last": 0}, {"keep-x": 1}):
        with pytest.raises(ValueError):
            pbs_write.create_prune_job(CONN, "bs-emg-1", "nas-a", "", "daily", keep, "c", max_depth=0)
    with pytest.raises(ValueError):
        pbs_write.create_prune_job(CONN, "bs-emg-1", "nas-a", "", " ", {"keep-last": 1}, "c", max_depth=0)
    assert fake.calls == []


def test_set_job_schedule_reads_the_job_first_and_changes_only_the_schedule(fake: FakePbs) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} emergency", **{"keep-last": 2})
    pbs_write.set_job_schedule(CONN, "prune", "bs-emg-1", "2026-12-07 03:00")
    assert fake.calls[0][:2] == ("GET", "/config/prune/bs-emg-1")
    assert writes(fake) == [("PUT", "/config/prune/bs-emg-1", {"schedule": "2026-12-07 03:00"})]
    assert fake.jobs["prune"]["bs-emg-1"]["keep-last"] == 2


def test_a_foreign_job_is_neither_rescheduled_nor_deleted(fake: FakePbs) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily", comment="the operator's job")
    fake.add_job("verify", "v-12345678-0001", store="nas-a", schedule="daily")  # no comment at all
    for call in (
        lambda: pbs_write.set_job_schedule(CONN, "prune", "s-12345678-0001", "hourly"),
        lambda: pbs_write.delete_own_job(CONN, "prune", "s-12345678-0001"),
        lambda: pbs_write.set_job_schedule(CONN, "verify", "v-12345678-0001", "hourly"),
        lambda: pbs_write.delete_own_job(CONN, "verify", "v-12345678-0001"),
    ):
        with pytest.raises(ValueError, match="not Backup Sentinel's own"):
            call()
    assert writes(fake) == []
    assert set(fake.jobs["prune"]) == {"s-12345678-0001"} and set(fake.jobs["verify"]) == {"v-12345678-0001"}


def test_delete_refuses_a_job_without_the_mark(fake: FakePbs) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily", comment="backup-sentinel-not")
    # "backup-sentinel-not" contains the mark as text: that is Backup Sentinel's by the contract (substring), so use
    # a comment that really lacks it
    fake.jobs["prune"]["s-12345678-0001"]["comment"] = "someone else"
    with pytest.raises(ValueError):
        pbs_write.delete_own_job(CONN, "prune", "s-12345678-0001")
    assert not any(c[0] == "DELETE" for c in fake.calls)


def test_delete_removes_a_job_that_carries_the_mark(fake: FakePbs) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} emergency")
    digest = fake.digest("prune")
    pbs_write.delete_own_job(CONN, "prune", "bs-emg-1")
    assert writes(fake) == [("DELETE", "/config/prune/bs-emg-1", {})]
    assert fake.calls[-1][2] == {"digest": digest}  # the digest of the GET, in the query of the DELETE
    assert fake.jobs["prune"] == {}


def test_a_missing_job_is_an_apierror_404_not_a_refusal(fake: FakePbs) -> None:
    with pytest.raises(APIError):
        pbs_write.delete_own_job(CONN, "prune", "bs-emg-9")
    assert writes(fake) == []


# ----- errors and logging ---------------------------------------------------------------


def test_a_403_is_an_APIError_with_status(fake: FakePbs) -> None:
    fake.deny("/admin/datastore/nas-a", "POST")
    with pytest.raises(APIError) as caught:
        pbs_write.start_gc(CONN, "nas-a")
    assert caught.value.status == 403
    fake.deny("/config/prune")
    with pytest.raises(APIError) as caught:
        pbs_write.create_prune_job(CONN, "bs-emg-1", "nas-a", "", "daily", {"keep-last": 1}, "c", max_depth=0)
    assert caught.value.status == 403


def test_every_write_logs_one_info_line_without_the_token(fake: FakePbs, caplog) -> None:
    snaps(fake, 2)
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily")
    with caplog.at_level(logging.INFO, logger=pbs_write.logger.name):
        pbs_write.start_gc(CONN, "nas-a")
        pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 1})
        pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001", True, schedule=None)
    lines = [r.getMessage() for r in caplog.records if r.name == pbs_write.logger.name]
    assert len(lines) == 3 and all(m.startswith("conductor write: ") for m in lines)
    assert lines[0] == "conductor write: start GC pbs-frankfurt.example.com/nas-a"
    assert "nas-a/vm/100" in lines[1]
    assert not any("s3cr3t" in r.getMessage() or "sentinel@pbs" in r.getMessage() for r in caplog.records)


def test_the_token_goes_in_the_authorization_header_only(monkeypatch) -> None:
    seen = {}

    def fake_send(method, base_url, path, auth_header, *, data=None, timeout=0.0, label="API"):
        seen.update(method=method, base_url=base_url, path=path, auth=auth_header, data=data, timeout=timeout)
        return "UPID:n:1:2:3:4:garbage_collection:nas\\x2da:u@pbs:"

    monkeypatch.setattr(pbs_write, "api_send", fake_send)
    pbs_write.start_gc(CONN, "nas-a")
    assert seen == {
        "method": "POST",
        "base_url": f"https://{HOST}:8007",
        "path": "/api2/json/admin/datastore/nas-a/gc",
        "auth": "PBSAPIToken=sentinel@pbs!conductor:s3cr3t-xyz",
        "data": None,
        "timeout": 20.0,
    }


def test_an_answer_without_a_task_id_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(pbs_write, "api_send", lambda *a, **k: None)
    with pytest.raises(APIError):
        pbs_write.start_gc(CONN, "nas-a")


# ----- protect / unprotect ---------------------------------------------------------------


def test_set_protected_sends_exact_parameters_for_root_and_nested_namespace(fake: FakePbs) -> None:
    root = snaps(fake, 1)[0]
    nested = snaps(fake, 1, ns="berlin/web")[0]
    pbs_write.set_protected(CONN, "nas-a", "", "vm/100", datetime.fromtimestamp(root, UTC), True)
    pbs_write.set_protected(CONN, "nas-a", "berlin/web", "vm/100", datetime.fromtimestamp(nested, UTC), False)
    assert writes(fake) == [
        (
            "PUT",
            "/admin/datastore/nas-a/protected",
            {"backup-type": "vm", "backup-id": "100", "backup-time": str(root), "protected": "1"},
        ),
        (
            "PUT",
            "/admin/datastore/nas-a/protected",
            {"backup-type": "vm", "backup-id": "100", "backup-time": str(nested), "protected": "0", "ns": "berlin/web"},
        ),
    ]


def test_a_protected_snapshot_survives_prune_and_takes_no_slot_until_unprotected(fake: FakePbs) -> None:
    stamps = snaps(fake, 3)  # newest first: stamps[0] is the newest, stamps[2] the oldest
    pbs_write.set_protected(CONN, "nas-a", "", "vm/100", datetime.fromtimestamp(stamps[2], UTC), True)
    pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 1})
    left = {s["backup-time"] for s in fake.datastores["nas-a"]["snapshots"]}
    assert left == {stamps[0], stamps[2]}  # the newest takes the one slot, the protected one stays besides
    pbs_write.set_protected(CONN, "nas-a", "", "vm/100", datetime.fromtimestamp(stamps[2], UTC), False)
    pbs_write.prune_group(CONN, "nas-a", "", "vm/100", {"keep-last": 1})
    assert {s["backup-time"] for s in fake.datastores["nas-a"]["snapshots"]} == {stamps[0]}


def test_protecting_an_unknown_snapshot_is_pbs_400(fake: FakePbs) -> None:
    snaps(fake, 1)
    with pytest.raises(APIError, match="does not exist") as caught:
        pbs_write.set_protected(CONN, "nas-a", "", "vm/100", T0 - timedelta(days=90), True)
    assert caught.value.status == 400


def test_set_protected_refuses_bad_input_and_a_403_is_an_apierror(fake: FakePbs) -> None:
    stamp = snaps(fake, 1)[0]
    when = datetime.fromtimestamp(stamp, UTC)
    for args in (
        ("nas-a", "", "100", when, True),
        ("nas-a", "a//b", "vm/100", when, True),
        ("nas-a", "", "vm/100", datetime(2026, 1, 1), True),
        ("nas-a", "", "vm/100", when, 1),
    ):
        with pytest.raises(ValueError):
            pbs_write.set_protected(CONN, *args)  # type: ignore[arg-type]
    assert fake.calls == []
    fake.deny("/admin/datastore/nas-a/protected", "PUT")
    with pytest.raises(APIError) as caught:
        pbs_write.set_protected(CONN, "nas-a", "", "vm/100", when, True)
    assert caught.value.status == 403


def test_set_protected_logs_one_line(fake: FakePbs, caplog) -> None:
    stamp = snaps(fake, 1)[0]
    with caplog.at_level(logging.INFO, logger=pbs_write.logger.name):
        pbs_write.set_protected(CONN, "nas-a", "", "vm/100", datetime.fromtimestamp(stamp, UTC), True)
    lines = [r.getMessage() for r in caplog.records if r.name == pbs_write.logger.name]
    assert lines == [f"conductor write: protect pbs-frankfurt.example.com/nas-a/vm/100@{stamp}"]


# ----- fix round 1 ----------------------------------------------------------------------


def test_a_prune_job_run_of_an_emergency_job_with_depth_zero_leaves_a_child_namespace_alone(fake: FakePbs) -> None:
    for ns in ("", "berlin"):
        snaps(fake, 3, ns=ns)
    pbs_write.create_prune_job(CONN, "bs-emg-nas-a", "nas-a", "", "daily", {"keep-last": 1}, "e", max_depth=0)
    fake.finish(fake.run_job("prune", "bs-emg-nas-a"))
    counts = {}
    for snap in fake.datastores["nas-a"]["snapshots"]:
        counts[snap["ns"]] = counts.get(snap["ns"], 0) + 1
    assert counts == {"": 1, "berlin": 3}


@pytest.mark.parametrize(
    ("job_id", "comment"),
    [
        ("bs-emg-1", "a human wrote backup-sentinel in the middle"),  # mentions the mark, does not start with it
        ("bs-emg-1", f" {MARK}"),
        ("bs-emg-1", ""),
        ("s-12345678-0001", f"{MARK} but not a bs- id"),  # the mark alone is not enough
        ("emg-bs-1", f"{MARK} x"),
    ],
)
def test_only_a_bs_job_whose_comment_starts_with_the_mark_is_ours(fake: FakePbs, job_id: str, comment: str) -> None:
    fake.add_job("prune", job_id, store="nas-a", schedule="daily", comment=comment)
    with pytest.raises(ValueError, match="not Backup Sentinel's own"):
        pbs_write.delete_own_job(CONN, "prune", job_id)
    with pytest.raises(ValueError, match="not Backup Sentinel's own"):
        pbs_write.set_job_schedule(CONN, "prune", job_id, "hourly")
    assert writes(fake) == []


def test_own_job_edits_send_the_digest_of_the_read_and_a_stale_one_is_refused(fake: FakePbs, monkeypatch) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} e")
    pbs_write.set_job_schedule(CONN, "prune", "bs-emg-1", "hourly")
    # a change between the read and the write: the write is refused by PBS, nothing is overwritten
    real = pbs_write._own_job

    def read_then_someone_edits(conn, kind, job_id):
        found = real(conn, kind, job_id)
        other = fake.jobs["prune"].setdefault("s-other-0001", {"id": "s-other-0001", "store": "nas-a"})
        other["schedule"] = f"edit-{len(fake.calls)}"  # a different content every time
        return found

    monkeypatch.setattr(pbs_write, "_own_job", read_then_someone_edits)
    with pytest.raises(APIError, match="detected modified") as caught:
        pbs_write.set_job_schedule(CONN, "prune", "bs-emg-1", "daily")
    assert caught.value.status == 400
    assert fake.jobs["prune"]["bs-emg-1"]["schedule"] == "hourly"
    with pytest.raises(APIError, match="detected modified"):
        pbs_write.delete_own_job(CONN, "prune", "bs-emg-1")
    assert "bs-emg-1" in fake.jobs["prune"]


def test_the_digest_sent_is_the_one_the_read_returned(fake: FakePbs) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} e")
    expected = fake.digest("prune")
    pbs_write.set_job_schedule(CONN, "prune", "bs-emg-1", "hourly")
    assert fake.calls[0][:2] == ("GET", "/config/prune/bs-emg-1")
    assert fake.calls[1] == ("PUT", "/config/prune/bs-emg-1", {"schedule": "hourly", "digest": expected})


def test_foreign_job_and_gc_schedule_edits_read_first_and_send_the_digest(fake: FakePbs) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily")
    fake.add_job("verify", "v-12345678-0001", store="nas-a", schedule="daily")
    prune_d, verify_d, ds_d = fake.digest("prune"), fake.digest("verify"), fake.digest("datastore")
    pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001", True, schedule=None)
    pbs_write.set_job_disabled(CONN, "verify", "v-12345678-0001", True, schedule=None)
    pbs_write.set_gc_schedule(CONN, "nas-a", None)
    assert fake.calls == [
        ("GET", "/config/prune/s-12345678-0001", {}),
        ("PUT", "/config/prune/s-12345678-0001", {"disable": "1", "digest": prune_d}),
        ("GET", "/config/verify/v-12345678-0001", {}),
        ("PUT", "/config/verify/v-12345678-0001", {"delete": "schedule", "digest": verify_d}),
        ("GET", "/config/datastore/nas-a", {}),
        ("PUT", "/config/datastore/nas-a", {"delete": "gc-schedule", "digest": ds_d}),
    ]


def test_a_foreign_edit_after_the_read_is_refused_not_overwritten(fake: FakePbs, monkeypatch) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily")
    real = pbs_write._read_config

    def read_then_someone_edits(conn, path):
        found = real(conn, path)
        fake.datastores["nas-a"]["comment"] = f"edited by a human {len(fake.calls)}"
        fake.jobs["prune"]["s-12345678-0001"]["comment"] = f"edited by a human {len(fake.calls)}"
        return found

    monkeypatch.setattr(pbs_write, "_read_config", read_then_someone_edits)
    with pytest.raises(APIError, match="detected modified"):
        pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001", True, schedule=None)
    with pytest.raises(APIError, match="detected modified"):
        pbs_write.set_gc_schedule(CONN, "nas-a", "sun 4:00")
    assert "disable" not in fake.jobs["prune"]["s-12345678-0001"]
    assert fake.datastores["nas-a"]["gc-schedule"] == "sat 03:00"


def test_any_http_error_on_the_read_means_cannot_confirm_it_is_ours_and_nothing_is_sent(fake: FakePbs) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} e")
    fake.deny("/config/prune/bs-emg-1", "GET")
    for call in (
        lambda: pbs_write.delete_own_job(CONN, "prune", "bs-emg-1"),
        lambda: pbs_write.set_job_schedule(CONN, "prune", "bs-emg-1", "hourly"),
        lambda: pbs_write.set_job_disabled(CONN, "prune", "bs-emg-1", True, schedule=None),
    ):
        with pytest.raises(APIError) as caught:
            call()
        assert caught.value.status == 403
    assert writes(fake) == [] and "bs-emg-1" in fake.jobs["prune"]


def test_a_missing_job_is_refused_whatever_status_pbs_answers(fake: FakePbs) -> None:
    for call in (
        lambda: pbs_write.delete_own_job(CONN, "prune", "bs-emg-9"),
        lambda: pbs_write.set_job_schedule(CONN, "verify", "bs-emg-9", "daily"),
    ):
        with pytest.raises(APIError) as caught:
            call()
        assert caught.value.status == 400  # the fake answers like a plain config error; the code never branches on it
    assert writes(fake) == []


def _upid(wtype: str, wid: str = "nas\\x2da", node: str = "pbs-frankfurt", suffix: str = ":") -> str:
    return f"UPID:{node}:00001001:00002001:00000001:6A000000:{wtype}:{wid}:sentinel@pbs!conductor{suffix}"


@pytest.mark.parametrize("wtype", ["verify", "verify_group", "verify_snapshot"])
def test_abort_passes_the_verify_types_only(fake: FakePbs, wtype: str) -> None:
    upid = _upid(wtype, "nas\\x2da\\x3avm-100")
    with pytest.raises(APIError):  # unknown to the fake: PBS's own answer, but the module let it through
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=upid)
    assert fake.calls[-1][0] == "DELETE"


@pytest.mark.parametrize(
    "wtype",
    [
        "garbage_collection",
        "backup",
        "reader",
        "syncjob",
        "sync",
        "prune",
        "prunejob",
        "verificationjob",
        "tape-backup",
    ],
)
def test_abort_refuses_every_other_worker_type(fake: FakePbs, wtype: str) -> None:
    with pytest.raises(ValueError):
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=_upid(wtype))
    assert fake.calls == []


@pytest.mark.parametrize(
    "upid",
    [
        _upid("verify_group") + "\n",
        "\n" + _upid("verify_group"),
        _upid("verify_group", suffix=""),  # no closing colon
        _upid("verify_group").replace("00001001", "0000100"),  # pid too short
        _upid("verify_group").replace("6A000000", "6A00000G"),
        _upid("verify_group", node="-bad"),
        _upid("verify_group", wid="a b"),
        _upid("verify_group").replace(":verify_group:", ":verify group:"),
        _upid("verify_group") + "extra",
        _upid("verify_group") + ":",
        _upid("verify_group").replace("UPID", "upid"),
        "garbage_collection:" + _upid("verify_group"),
    ],
)
def test_abort_refuses_a_malformed_upid(fake: FakePbs, upid: str) -> None:
    with pytest.raises(ValueError):
        pbs_write.abort_task(CONN, auth_id=AUTH, upid=upid)
    assert fake.calls == []


def test_validators_do_not_accept_a_trailing_newline_or_a_deep_or_long_namespace(fake: FakePbs) -> None:
    with pytest.raises(ValueError):
        pbs_write.start_gc(CONN, "nas-a\n")
    with pytest.raises(ValueError):
        pbs_write.start_verify(
            CONN, "nas-a", "", "vm/100\n", ignore_verified=True, outdated_after_days=None, read_threads=None
        )
    for ns in ("a/b/c/d/e/f/g/h", "a" * 257, "x\n"):  # 8 levels: one more than PBS's MAX_NAMESPACE_DEPTH
        with pytest.raises(ValueError):
            pbs_write.prune_group(CONN, "nas-a", ns, "vm/100", {"keep-last": 1})
    with pytest.raises(ValueError):
        pbs_write.set_job_disabled(CONN, "prune", "s-12345678-0001\n", True, schedule=None)
    assert fake.calls == []
    snaps(fake, 1, ns="/".join("abcdefg"))  # 7 levels are allowed (PBS: MAX_NAMESPACE_DEPTH = 7)
    pbs_write.prune_group(CONN, "nas-a", "/".join("abcdefg"), "vm/100", {"keep-last": 1})


def test_the_fake_refuses_a_namespace_deeper_than_seven_levels(fake: FakePbs) -> None:
    with pytest.raises(APIError) as caught:
        fake.request("POST", "/api2/json/admin/datastore/nas-a/prune",
                     {"backup-type": "vm", "backup-id": "1", "ns": "/".join("abcdefgh"), "keep-last": "1"})  # fmt: skip
    assert caught.value.status == 400


def test_abort_refuses_a_verify_started_by_another_user(fake: FakePbs) -> None:
    snaps(fake, 1)
    fake.authid = "root@pam"
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/verify", {"backup-type": "vm", "backup-id": "100"})
    fake.authid = AUTH
    before = len(fake.calls)
    with pytest.raises(ValueError, match="started by"):
        pbs_write.abort_task(CONN, upid, auth_id=AUTH)
    assert fake.calls[before:] == []
    assert pbs_write.upid_auth_id(upid) == "root@pam"
    with pytest.raises(TypeError):
        pbs_write.abort_task(CONN, upid)  # auth_id is required


def test_set_own_prune_retention_sets_first_then_removes_one_option_per_call(fake: FakePbs) -> None:
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} emergency",
                 **{"keep-last": 2, "keep-weekly": 4, "max-depth": 3})  # fmt: skip
    pbs_write.set_own_prune_retention(CONN, "bs-emg-1", {"keep-daily": 30, "keep-monthly": 6}, max_depth=0)
    assert writes(fake) == [
        ("PUT", "/config/prune/bs-emg-1", {"keep-daily": "30", "keep-monthly": "6", "max-depth": "0"}),
        ("PUT", "/config/prune/bs-emg-1", {"delete": "keep-last"}),
        ("PUT", "/config/prune/bs-emg-1", {"delete": "keep-weekly"}),
    ]
    job = fake.jobs["prune"]["bs-emg-1"]
    assert {k: job[k] for k in ("keep-daily", "keep-monthly", "max-depth")} == {
        "keep-daily": 30, "keep-monthly": 6, "max-depth": 0,
    }  # fmt: skip
    assert "keep-last" not in job and "keep-weekly" not in job
    # every write went with the digest of a read just before it
    assert [m for m, _p, _d in fake.calls] == ["GET", "PUT", "GET", "PUT", "GET", "PUT"]


def test_set_own_prune_retention_refuses_a_foreign_job_and_an_empty_retention(fake: FakePbs) -> None:
    fake.add_job("prune", "s-12345678-0001", store="nas-a", schedule="daily", comment="the operator's job")
    with pytest.raises(ValueError, match="not Backup Sentinel's own"):
        pbs_write.set_own_prune_retention(CONN, "s-12345678-0001", {"keep-last": 1}, max_depth=0)
    fake.add_job("prune", "bs-emg-1", store="nas-a", schedule="daily", comment=f"{MARK} emergency")
    with pytest.raises(ValueError):
        pbs_write.set_own_prune_retention(CONN, "bs-emg-1", {}, max_depth=0)
    assert writes(fake) == []


# ----- a job that is off is deleted, created again as remembered; the note verify job -----


def test_only_a_foreign_job_that_is_off_is_deleted(fake: FakePbs) -> None:
    fake.add_job("verify", "v-on", store="nas-a", schedule="daily")
    fake.add_job("prune", "p-on", store="nas-a", schedule="daily", **{"keep-last": 1})
    fake.add_job("verify", "bs-vfy-1", store="nas-a", comment=f"{MARK} note")
    fake.add_job("verify", "v-other", store="nas-b")
    for kind, job_id, why in (("verify", "v-on", "switched on"), ("prune", "p-on", "switched on"),
                              ("verify", "bs-vfy-1", "Backup Sentinel's own"), ("verify", "v-other", "not a job of")):  # fmt: skip
        with pytest.raises(ValueError, match=why):
            pbs_write.delete_off_job(CONN, kind, job_id, store="nas-a")
    assert writes(fake) == []
    fake.add_job("verify", "v-off", store="nas-a")
    fake.add_job("prune", "p-off", store="nas-a", schedule="daily", disable=True, **{"keep-last": 1})
    digest = fake.digest("verify")
    pbs_write.delete_off_job(CONN, "verify", "v-off", store="nas-a")
    assert fake.calls[-1][2] == {"digest": digest}
    pbs_write.delete_off_job(CONN, "prune", "p-off", store="nas-a")
    assert writes(fake) == [("DELETE", "/config/verify/v-off", {}), ("DELETE", "/config/prune/p-off", {})]


def test_a_push_sync_job_is_never_deleted_as_off(fake: FakePbs) -> None:
    fake.add_job("sync", "s-push", store="nas-a", remote="r", **{"remote-store": "x", "sync-direction": "push"})
    with pytest.raises(ValueError, match="push job"):
        pbs_write.delete_off_job(CONN, "sync", "s-push", store="nas-a")
    assert writes(fake) == []


def test_a_deleted_job_is_created_again_exactly_as_remembered(fake: FakePbs) -> None:
    original = {"id": "v-1", "store": "nas-a", "schedule": "sat 1:00", "outdated-after": 30, "ignore-verified": True,
                "digest": "0" * 64}  # fmt: skip
    pbs_write.recreate_job(CONN, "verify", original)
    assert fake.jobs["verify"]["v-1"] == {k: v for k, v in original.items() if k != "digest"}


def test_the_note_verify_job_has_no_schedule_and_carries_the_mark(fake: FakePbs) -> None:
    pbs_write.create_verify_note_job(CONN, "bs-vfy-0001", "nas-a", f"{MARK}: verify is run by Backup Sentinel")
    assert writes(fake) == [("POST", "/config/verify", {"id": "bs-vfy-0001", "store": "nas-a",
                                                        "comment": f"{MARK}: verify is run by Backup Sentinel"})]  # fmt: skip
    with pytest.raises(ValueError):
        pbs_write.create_verify_note_job(CONN, "note-1", "nas-a", "x")
