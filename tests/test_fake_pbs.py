"""The fake PBS the conductor's stage-2 tests run against: it must answer the
way the PBS API schema says (docs/conductor-pbs-api.md) and in the shapes the
app's own read functions already parse."""

from datetime import UTC, datetime, timedelta

import pytest
from fake_pbs import FakePbs

from app.services import api_client, pbs
from app.services.api_client import APIError

HOST = "pbs-frankfurt.example.com"
CONN = {"api_url": f"https://{HOST}:8007", "api_token_id": "sentinel@pbs!conductor", "api_token_secret": "x"}
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def fake(monkeypatch) -> FakePbs:
    f = FakePbs(HOST)
    f.add_datastore("nas-a", **{"gc-schedule": "sat 03:00"})
    f.patch(monkeypatch)
    return f


def running(fake: FakePbs) -> list[dict]:
    return fake.request("GET", "/api2/json/nodes/localhost/tasks", {"running": "1", "limit": "0"})


def test_gc_start_returns_a_upid_and_shows_as_running(fake: FakePbs) -> None:
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    assert upid.startswith("UPID:pbs-frankfurt:") and upid.endswith(":")
    rows = running(fake)
    assert [(r["upid"], r["worker_type"], r["worker_id"]) for r in rows] == [(upid, "garbage_collection", "nas-a")]
    assert "endtime" not in rows[0]
    # a second GC on the same datastore is refused, like PBS does
    with pytest.raises(APIError, match="already running"):
        fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")


def test_the_apps_own_readers_parse_the_fakes_answers(fake: FakePbs) -> None:
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    tasks = pbs.fetch_running_tasks(CONN)
    assert [(t["upid"], t["kind"], t["store"]) for t in tasks] == [(upid, "gc", "nas-a")]
    fake.finish(upid)
    assert pbs.fetch_running_tasks(CONN) == []
    history = pbs.fetch_pbs_task_history(CONN, T0 - timedelta(days=1))
    assert [(t["upid"], t["kind"], t["ok"]) for t in history] == [(upid, "gc", True)]
    fake.add_job("prune", "p1", store="nas-a", schedule="daily", **{"keep-daily": 7})
    fake.add_job("verify", "v1", store="nas-a", schedule="sat 01:00")
    jobs = {(j["kind"], j["job_id"]): j for j in pbs.fetch_pbs_job_configs(CONN)}
    assert set(jobs) == {("prune", "p1"), ("verify", "v1"), ("gc", "gc:nas-a")}
    assert jobs[("gc", "gc:nas-a")]["schedule"] == "sat 03:00"


def test_deny_gives_a_403_with_the_status(fake: FakePbs) -> None:
    fake.deny("/admin/datastore/nas-a/gc")
    with pytest.raises(APIError) as caught:
        fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    assert caught.value.status == 403
    assert "HTTP 403" in str(caught.value)
    assert running(fake) == []  # nothing was started
    # the denial reaches the GET helpers of the app too
    with pytest.raises(APIError) as caught:
        api_client.api_get_payload(CONN["api_url"], "/api2/json/admin/datastore/nas-a/gc", "PBSAPIToken=a:b")
    assert caught.value.status == 403


def test_finish_moves_the_task_to_the_history(fake: FakePbs) -> None:
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    fake.finish(upid)
    assert running(fake) == []
    rows = fake.request("GET", "/api2/json/nodes/localhost/tasks", {"since": str(int(T0.timestamp()) - 60)})
    assert [(r["upid"], r["status"]) for r in rows] == [(upid, "OK")]
    status = fake.request("GET", f"/api2/json/nodes/localhost/tasks/{upid}/status")
    assert (status["status"], status["exitstatus"]) == ("stopped", "OK")
    gc = fake.request("GET", "/api2/json/admin/datastore/nas-a/gc")
    assert (gc["last-run-state"], gc["upid"]) == ("OK", upid)
    # a failed one carries its error text, and a finished one cannot be finished again
    upid2 = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    fake.finish(upid2, ok=False)
    status2 = fake.request("GET", f"/api2/json/nodes/localhost/tasks/{upid2}/status")
    assert status2["exitstatus"].startswith("Error")
    with pytest.raises(AssertionError):
        fake.finish(upid2)


def test_abort_stops_a_running_task(fake: FakePbs) -> None:
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    assert fake.request("DELETE", f"/api2/json/nodes/localhost/tasks/{upid}") is None
    assert running(fake) == []
    status = fake.request("GET", f"/api2/json/nodes/localhost/tasks/{upid}/status")
    assert status["status"] == "stopped" and status["exitstatus"] != "OK"


def seeded_group(fake: FakePbs, count: int = 5) -> None:
    for day in range(count):
        fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=day))


def times(fake: FakePbs) -> list[int]:
    rows = fake.request("GET", "/api2/json/admin/datastore/nas-a/snapshots", {"backup-type": "vm", "backup-id": "100"})
    return sorted(r["backup-time"] for r in rows)


def test_prune_dry_run_changes_nothing_and_leaves_no_task(fake: FakePbs) -> None:
    seeded_group(fake)
    before = times(fake)
    result = fake.request(
        "POST",
        "/api2/json/admin/datastore/nas-a/prune",
        {"backup-type": "vm", "backup-id": "100", "keep-last": "2", "dry-run": "1"},
    )
    assert sorted(r["keep"] for r in result) == [False] * 3 + [True] * 2
    assert times(fake) == before
    assert fake.request("GET", "/api2/json/nodes/localhost/tasks", {"limit": "0"}) == []


def test_prune_removes_what_the_retention_drops(fake: FakePbs) -> None:
    seeded_group(fake)
    result = fake.request(
        "POST", "/api2/json/admin/datastore/nas-a/prune", {"backup-type": "vm", "backup-id": "100", "keep-last": "2"}
    )
    assert isinstance(result, list) and len(result) == 5
    assert len(times(fake)) == 2
    # the synchronous prune leaves a finished task behind (PBS: WorkerTask::new), id "store:ns:group"
    rows = fake.request("GET", "/api2/json/nodes/localhost/tasks", {"limit": "0"})
    assert [(r["worker_type"], r["worker_id"], r["status"]) for r in rows] == [("prune", "nas-a::vm/100", "OK")]


def test_prune_without_keep_options_keeps_everything_and_keep_zero_is_refused(fake: FakePbs) -> None:
    seeded_group(fake)
    fake.request("POST", "/api2/json/admin/datastore/nas-a/prune", {"backup-type": "vm", "backup-id": "100"})
    assert len(times(fake)) == 5
    with pytest.raises(APIError) as caught:
        fake.request(
            "POST",
            "/api2/json/admin/datastore/nas-a/prune",
            {"backup-type": "vm", "backup-id": "100", "keep-last": "0"},
        )
    assert caught.value.status == 400


def test_prune_with_use_task_runs_as_a_task_and_applies_when_it_finishes(fake: FakePbs) -> None:
    seeded_group(fake)
    upid = fake.request(
        "POST",
        "/api2/json/admin/datastore/nas-a/prune",
        {"backup-type": "vm", "backup-id": "100", "keep-last": "1", "use-task": "1"},
    )
    assert upid.startswith("UPID:") and [r["worker_type"] for r in running(fake)] == ["prune"]
    assert len(times(fake)) == 5
    fake.finish(upid)
    assert len(times(fake)) == 1


def test_prune_keeps_protected_snapshots(fake: FakePbs) -> None:
    fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=9), protected=True)
    seeded_group(fake, 3)
    fake.request(
        "POST", "/api2/json/admin/datastore/nas-a/prune", {"backup-type": "vm", "backup-id": "100", "keep-last": "1"}
    )
    assert len(times(fake)) == 2


def test_put_prune_job_with_disable_is_reflected_by_get(fake: FakePbs) -> None:
    fake.add_job("prune", "x", store="nas-a", schedule="daily", **{"keep-last": 3})
    assert fake.request("GET", "/api2/json/config/prune/x").get("disable") is None
    assert fake.request("PUT", "/api2/json/config/prune/x", {"disable": "1"}) is None
    assert fake.request("GET", "/api2/json/config/prune/x")["disable"] is True
    assert [j["disable"] for j in fake.request("GET", "/api2/json/config/prune")] == [True]
    jobs = {j["job_id"]: j for j in pbs.fetch_pbs_job_configs(CONN)}
    assert jobs["x"]["enabled"] is False
    fake.request("PUT", "/api2/json/config/prune/x", {"delete": "disable"})
    assert "disable" not in fake.request("GET", "/api2/json/config/prune/x")


def test_a_verify_job_has_no_disable_flag_its_schedule_is_deleted_instead(fake: FakePbs) -> None:
    fake.add_job("verify", "v", store="nas-a", schedule="sat 01:00")
    with pytest.raises(APIError) as caught:
        fake.request("PUT", "/api2/json/config/verify/v", {"disable": "1"})
    assert caught.value.status == 400
    fake.request("PUT", "/api2/json/config/verify/v", {"delete": "schedule"})
    assert "schedule" not in fake.request("GET", "/api2/json/config/verify/v")
    fake.request("PUT", "/api2/json/config/verify/v", {"schedule": "sat 01:00"})
    assert fake.request("GET", "/api2/json/config/verify/v")["schedule"] == "sat 01:00"
    # a prune job's schedule is mandatory: it cannot be deleted
    fake.add_job("prune", "p", store="nas-a", schedule="daily")
    with pytest.raises(APIError) as caught:
        fake.request("PUT", "/api2/json/config/prune/p", {"delete": "schedule"})
    assert caught.value.status == 400


def test_a_list_as_delete_value_is_what_api_send_would_garble(fake: FakePbs) -> None:
    """api_send url-encodes with no doseq: a list becomes its repr and PBS refuses it."""
    fake.add_job("verify", "v", store="nas-a", schedule="sat 01:00")
    with pytest.raises(APIError) as caught:
        fake.request("PUT", "/api2/json/config/verify/v", {"delete": ["schedule"]})
    assert caught.value.status == 400


def test_the_gc_schedule_is_removed_and_restored_through_the_datastore_config(fake: FakePbs) -> None:
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"delete": "gc-schedule"})
    assert "gc-schedule" not in fake.request("GET", "/api2/json/config/datastore/nas-a")
    assert [j["kind"] for j in pbs.fetch_pbs_job_configs(CONN)] == []  # no schedule: no pseudo-job
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"gc-schedule": "sat 03:00"})
    assert fake.datastores["nas-a"]["gc-schedule"] == "sat 03:00"
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"maintenance-mode": "read-only,message=test"})
    assert fake.datastores["nas-a"]["maintenance-mode"] == "read-only,message=test"
    with pytest.raises(APIError) as caught:
        fake.request("PUT", "/api2/json/config/datastore/nas-a", {"delete": "path"})
    assert caught.value.status == 400


def test_verify_scopes_and_the_verification_state(fake: FakePbs) -> None:
    seeded_group(fake, 2)
    upid = fake.request(
        "POST",
        "/api2/json/admin/datastore/nas-a/verify",
        {"backup-type": "vm", "backup-id": "100", "read-threads": "1"},
    )
    task = running(fake)[0]
    assert (task["worker_type"], task["worker_id"]) == ("verify_group", "nas-a:/vm/100")
    assert [(t["kind"], t["store"], t["group"]) for t in pbs.fetch_running_tasks(CONN)] == [
        ("verify", "nas-a", "vm/100")
    ]
    fake.finish(upid)
    rows = fake.request("GET", "/api2/json/admin/datastore/nas-a/snapshots", {})
    assert {r["verification"]["state"] for r in rows} == {"ok"}
    assert {r["verification"]["upid"] for r in rows} == {upid}
    # one snapshot: its id carries the time in hex, a store-wide run only the store
    stamp = int((T0 - timedelta(days=1)).timestamp())
    snap_upid = fake.request(
        "POST",
        "/api2/json/admin/datastore/nas-a/verify",
        {"backup-type": "vm", "backup-id": "100", "backup-time": str(stamp)},
    )
    snap = running(fake)[0]
    assert (snap["worker_type"], snap["worker_id"]) == ("verify_snapshot", f"nas-a:/vm/100/{stamp:08X}")
    fake.finish(snap_upid, ok=False)
    states = {
        r["backup-time"]: r["verification"]["state"]
        for r in fake.request("GET", "/api2/json/admin/datastore/nas-a/snapshots", {})
    }
    assert states[stamp] == "failed"
    store_upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/verify", {})
    assert running(fake)[0]["worker_type"] == "verify" and running(fake)[0]["worker_id"] == "nas-a"
    fake.finish(store_upid)


def test_calls_are_recorded_and_unknown_things_are_refused(fake: FakePbs) -> None:
    fake.request("GET", "/api2/json/admin/datastore/nas-a/gc")
    assert fake.calls[0] == ("GET", "/admin/datastore/nas-a/gc", {})
    with pytest.raises(APIError) as caught:
        fake.request("GET", "/api2/json/admin/datastore/nope/gc")
    assert caught.value.status == 400
    with pytest.raises(APIError) as caught:
        fake.request("POST", "/api2/json/admin/datastore/nas-a/nothing")
    assert caught.value.status == 404


def test_another_host_is_left_alone(fake: FakePbs, monkeypatch) -> None:
    seen: list[str] = []

    def original(base_url, path, auth_header, **kwargs):
        seen.append(base_url)
        return {"data": []}

    monkeypatch.setattr(api_client, "api_get_payload", original)
    fake.patch(monkeypatch)  # installs itself on top of whatever is there
    api_client.api_get_payload("https://pbs-berlin.example.com:8007", "/api2/json/version", "t")
    assert seen == ["https://pbs-berlin.example.com:8007"]
