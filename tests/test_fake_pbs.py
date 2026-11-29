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


def test_abort_of_another_auth_ids_task_is_refused(fake: FakePbs) -> None:
    # PBS lets a token without Sys.Modify abort only its own tasks (A2): another user's is a 403.
    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    fake.authid = "someone@pbs!other"  # the caller is now another token
    with pytest.raises(APIError) as refused:
        fake.request("DELETE", f"/api2/json/nodes/localhost/tasks/{upid}")
    assert refused.value.status == 403
    assert [t["upid"] for t in running(fake)] == [upid]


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
    assert (task["worker_type"], task["worker_id"]) == ("verify_group", "nas-a:vm/100")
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
        {"backup-type": "vm", "backup-id": "100", "backup-time": str(stamp), "ignore-verified": "0"},
    )
    snap = running(fake)[0]
    assert (snap["worker_type"], snap["worker_id"]) == ("verify_snapshot", f"nas-a:vm/100/{stamp:08X}")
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


# ----- fix round 1 ---------------------------------------------------------------------


def verify(fake: FakePbs, **params: str) -> str:
    return fake.request(
        "POST", "/api2/json/admin/datastore/nas-a/verify", {"backup-type": "vm", "backup-id": "100", **params}
    )


def snapshot_rows(fake: FakePbs) -> dict[int, dict]:
    rows = fake.request("GET", "/api2/json/admin/datastore/nas-a/snapshots", {})
    return {r["backup-time"]: r for r in rows}


def test_verify_filter_applies_to_a_named_snapshot_too(fake: FakePbs) -> None:
    stamp = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1), verified="ok")
    first_upid = snapshot_rows(fake)[stamp]["verification"]["upid"]
    upid = verify(fake, **{"backup-time": str(stamp)})  # default ignore-verified
    fake.finish(upid)
    assert snapshot_rows(fake)[stamp]["verification"]["upid"] == first_upid  # skipped silently, task OK
    upid = verify(fake, **{"backup-time": str(stamp), "ignore-verified": "0"})
    fake.finish(upid)
    assert snapshot_rows(fake)[stamp]["verification"]["upid"] == upid


def test_a_failed_snapshot_is_skipped_too_unless_ignore_verified_is_off(fake: FakePbs) -> None:
    stamp = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1), verified="failed")
    fake.finish(verify(fake, **{"backup-time": str(stamp)}))
    assert snapshot_rows(fake)[stamp]["verification"]["state"] == "failed"
    fake.finish(verify(fake, **{"backup-time": str(stamp), "ignore-verified": "0"}))
    assert snapshot_rows(fake)[stamp]["verification"]["state"] == "ok"


def test_outdated_after_decides_by_the_age_of_the_last_verify(fake: FakePbs) -> None:
    old = fake.add_snapshot(
        "nas-a", "vm", "100", T0 - timedelta(days=20), verified="ok", verified_at=T0 - timedelta(days=10)
    )
    new = fake.add_snapshot(
        "nas-a", "vm", "100", T0 - timedelta(days=2), verified="ok", verified_at=T0 - timedelta(days=2)
    )
    fake.finish(verify(fake, **{"outdated-after": "7"}))
    rows = snapshot_rows(fake)
    assert rows[old]["verification"]["upid"] != ""  # re-verified: older than 7 days
    assert rows[new]["verification"]["upid"] == ""  # still fresh
    assert not any(k.startswith("_") for k in rows[old])


def test_a_failing_task_marks_only_the_failed_snapshots_and_an_abort_keeps_written_states(fake: FakePbs) -> None:
    a = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=3))
    b = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=2))
    c = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1))
    fake.finish(verify(fake), ok=False, failed={b})
    assert {t: r["verification"]["state"] for t, r in snapshot_rows(fake).items()} == {a: "ok", b: "failed", c: "ok"}
    fake.add_snapshot("nas-a", "vm", "100", T0, verified=None)
    upid = verify(fake, **{"ignore-verified": "0"})
    fake.progress(upid, [a], "ok")
    fake.request("DELETE", f"/api2/json/nodes/localhost/tasks/{upid}")
    rows = snapshot_rows(fake)
    assert rows[a]["verification"]["upid"] == upid  # written before the abort
    assert rows[c]["verification"]["upid"] != upid  # not reached


@pytest.mark.parametrize(
    ("path", "method", "params"),
    [
        ("/admin/datastore/nas-a/verify", "POST", {"max-depth": "8"}),
        ("/admin/datastore/nas-a/verify", "POST", {"read-threads": "0"}),
        ("/admin/datastore/nas-a/verify", "POST", {"verify-threads": "33"}),
        ("/config/verify", "POST", {"id": "vv1", "store": "nas-a", "read-threads": "33"}),
        ("/config/verify", "POST", {"id": "vv1", "store": "nas-a", "max-depth": "9"}),
        ("/config/verify", "POST", {"id": "vv1", "store": "nas-a", "schedule": ""}),
        ("/config/verify", "POST", {"id": "vv1", "store": "nas-a", "schedule": "whenever"}),
        ("/config/verify", "POST", {"id": "ab", "store": "nas-a"}),
        ("/config/verify", "POST", {"id": "x" * 33, "store": "nas-a"}),
        ("/config/verify", "POST", {"id": "-bad", "store": "nas-a"}),
        ("/config/prune", "POST", {"id": "pp1", "store": "nas-a", "schedule": "daily", "max-depth": "-1"}),
        ("/config/datastore/nas-a", "PUT", {"gc-schedule": ""}),
        ("/config/datastore/nas-a", "PUT", {"prune-schedule": "not a schedule"}),
        ("/config/datastore/nas-a", "PUT", {"digest": "xyz"}),
        ("/config/datastore/nas-a", "PUT", {"digest": "A" * 64}),
    ],
)
def test_the_fake_validates_what_the_schema_validates(fake: FakePbs, path: str, method: str, params: dict) -> None:
    with pytest.raises(APIError) as caught:
        fake.request(method, "/api2/json" + path, params)
    assert caught.value.status == 400


def test_valid_schedules_and_digests_pass(fake: FakePbs) -> None:
    for text in (
        "daily",
        "sat 03:00",
        "mon..fri 02:00",
        "*-*-* 02:00",
        "2026-12-03 02:00",
        "Sat *-1..7 15:00",
        "*:00/5",
    ):
        fake.request(
            "PUT", "/api2/json/config/datastore/nas-a", {"gc-schedule": text.lower() if text[0] == "S" else text}
        )
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"digest": fake.digest("datastore")})
    with pytest.raises(APIError, match="does not match the regex"):
        fake.request("PUT", "/api2/json/config/datastore/nas-a", {"digest": "nothex"})
    fake.request(
        "POST", "/api2/json/config/verify", {"id": "vv1", "store": "nas-a", "read-threads": "32", "max-depth": "0"}
    )


def test_prune_rows_carry_ns_only_on_a_dry_run_of_a_nested_namespace(fake: FakePbs) -> None:
    for day in range(3):
        fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=day), ns="site1")
    base = {"backup-type": "vm", "backup-id": "100", "ns": "site1", "keep-last": "1"}
    dry = fake.request("POST", "/api2/json/admin/datastore/nas-a/prune", {**base, "dry-run": "1"})
    assert all(r["ns"] == "site1" for r in dry)
    real = fake.request("POST", "/api2/json/admin/datastore/nas-a/prune", base)
    assert len(real) == 3 and all("ns" not in r for r in real)
    root = fake.request(
        "POST", "/api2/json/admin/datastore/nas-a/prune", {"backup-type": "vm", "backup-id": "9", "dry-run": "1"}
    )
    assert root == []


def test_gc_already_running_has_the_bare_text(fake: FakePbs) -> None:
    fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    with pytest.raises(APIError) as caught:
        fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    assert str(caught.value).endswith(": garbage collection already running")


def test_offline_maintenance_refuses_reads_but_not_the_config(fake: FakePbs) -> None:
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"maintenance-mode": "offline"})
    for path in ("gc", "snapshots", "groups"):
        with pytest.raises(APIError) as caught:
            fake.request("GET", f"/api2/json/admin/datastore/nas-a/{path}")
        assert caught.value.status == 400
    assert fake.request("GET", "/api2/json/config/datastore/nas-a")["maintenance-mode"] == "offline"
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"delete": "maintenance-mode"})
    fake.request("GET", "/api2/json/admin/datastore/nas-a/gc")
    # read-only still reads
    fake.request("PUT", "/api2/json/config/datastore/nas-a", {"maintenance-mode": "read-only"})
    fake.request("GET", "/api2/json/admin/datastore/nas-a/snapshots")


def test_upid_escapes_the_worker_id_systemd_style_while_the_task_row_keeps_it_plain(fake: FakePbs) -> None:
    fake.add_datastore("nas-off")
    fake.add_snapshot("nas-off", "vm", "111", T0 - timedelta(days=1))
    upid = fake.request(
        "POST", "/api2/json/admin/datastore/nas-off/prune", {"backup-type": "vm", "backup-id": "111", "use-task": "1"}
    )
    assert upid.split(":")[6:8] == ["prune", "nas\\x2doff\\x3a\\x3avm-111"]
    row = running(fake)[0]
    assert row["worker_id"] == "nas-off::vm/111" and row["node"] == "pbs-frankfurt"
    fake.add_datastore("site-a-1")
    other = fake.request("POST", "/api2/json/admin/datastore/site-a-1/gc")
    assert other.split(":")[7] == "site\\x2da\\x2d1"


def test_a_percent_encoded_upid_addresses_the_task(fake: FakePbs) -> None:
    from urllib.parse import quote

    upid = fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
    path = f"/api2/json/nodes/localhost/tasks/{quote(upid, safe='')}"
    assert fake.request("GET", path + "/status")["status"] == "running"
    fake.request("DELETE", path)
    assert fake.request("GET", path + "/status")["status"] == "stopped"


def test_job_runs_have_the_live_worker_types_and_ids(fake: FakePbs) -> None:
    fake.add_job("prune", "s-1234abcd-0001", store="nas-a", schedule="daily")
    fake.add_job("verify", "v-1234abcd-0001", store="nas-a", schedule="daily")
    fake.run_job("prune", "s-1234abcd-0001")
    fake.run_job("verify", "v-1234abcd-0001")
    rows = {r["worker_type"]: r["worker_id"] for r in running(fake)}
    assert rows == {"prunejob": "nas-a", "verificationjob": "nas-a:v-1234abcd-0001"}
    # the app's reader attributes a prune job run to the store, never to a group
    assert {(t["kind"], t["store"], t["group"]) for t in pbs.fetch_running_tasks(CONN)} == {
        ("prune", "nas-a", ""),
        ("verify", "nas-a", ""),
    }


def test_the_verify_worker_id_in_the_root_namespace_has_no_empty_part_and_the_time_is_upper_case_hex(
    fake: FakePbs,
) -> None:
    stamp = fake.add_snapshot("nas-a", "vm", "21411", 0x6AF74984)
    fake.request(
        "POST",
        "/api2/json/admin/datastore/nas-a/verify",
        {"backup-type": "vm", "backup-id": "21411", "backup-time": str(stamp), "ignore-verified": "0"},
    )
    assert running(fake)[0]["worker_id"] == "nas-a:vm/21411/6AF74984"
    assert [(t["kind"], t["store"], t["group"]) for t in pbs.fetch_running_tasks(CONN)] == [
        ("verify", "nas-a", "vm/21411")
    ]


def test_single_digit_hours_are_calendar_events(fake: FakePbs) -> None:
    for text in ("0:30", "8:00", "00:01", "23:00", "sat 1:00", "sat 18:15", "sun 0:15", "mon 08:00", "fri 22:15"):
        fake.request("PUT", "/api2/json/config/datastore/nas-a", {"gc-schedule": text})
        assert fake.datastores["nas-a"]["gc-schedule"] == text


def test_a_snapshot_may_carry_a_verification_of_another_node_or_none(fake: FakePbs) -> None:
    carried = fake.add_snapshot(
        "nas-a", "vm", "100", T0 - timedelta(days=3), verified="ok", verified_upid="UPID:pbs-source:0:0:0:0:verify:x:y:"
    )
    plain = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1))
    rows = snapshot_rows(fake)
    assert rows[carried]["verification"]["upid"].startswith("UPID:pbs-source:")
    assert "verification" not in rows[plain]


def test_outdated_after_is_floor_of_elapsed_days_greater_than_n(fake: FakePbs) -> None:
    exactly = fake.add_snapshot(
        "nas-a", "vm", "100", T0 - timedelta(days=20), verified="ok", verified_at=T0 - timedelta(days=7, hours=20)
    )
    older = fake.add_snapshot(
        "nas-a", "vm", "100", T0 - timedelta(days=19), verified="ok", verified_at=T0 - timedelta(days=8, minutes=1)
    )
    fake.finish(verify(fake, **{"outdated-after": "7"}))
    rows = snapshot_rows(fake)
    assert rows[exactly]["verification"]["upid"] == ""  # 7.8 days: floor 7, not > 7
    assert rows[older]["verification"]["upid"] != ""  # 8.0 days: floor 8 > 7


def test_protection_put_and_get_follow_the_source(fake: FakePbs) -> None:
    stamp = fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=1))
    params = {"backup-type": "vm", "backup-id": "100", "backup-time": str(stamp)}
    assert fake.request("GET", "/api2/json/admin/datastore/nas-a/protected", params) is False
    fake.request("PUT", "/api2/json/admin/datastore/nas-a/protected", {**params, "protected": "1"})
    assert fake.request("GET", "/api2/json/admin/datastore/nas-a/protected", params) is True
    assert snapshot_rows(fake)[stamp]["protected"] is True
    with pytest.raises(APIError):  # protected is required
        fake.request("PUT", "/api2/json/admin/datastore/nas-a/protected", params)


def test_config_answers_carry_a_top_level_digest_that_changes_with_the_file(fake: FakePbs) -> None:
    fake.add_job("prune", "s-1234abcd-0001", store="nas-a", schedule="daily")
    path = "/api2/json/config/prune/s-1234abcd-0001"
    first = pbs._pbs_get_payload(CONN, path)
    assert set(first) == {"data", "digest"} and len(first["digest"]) == 64
    fake.request("PUT", path, {"disable": "1"})
    assert pbs._pbs_get_payload(CONN, path)["digest"] != first["digest"]
    assert pbs._pbs_get_payload(CONN, "/api2/json/config/datastore/nas-a")["digest"] == fake.digest("datastore")


def test_a_stale_digest_is_refused_with_the_sources_text_on_put_and_delete(fake: FakePbs) -> None:
    fake.add_job("prune", "s-1234abcd-0001", store="nas-a", schedule="daily")
    old = fake.digest("prune")
    fake.request("PUT", "/api2/json/config/prune/s-1234abcd-0001", {"comment": "x", "digest": old})
    for call in (
        lambda: fake.request("PUT", "/api2/json/config/prune/s-1234abcd-0001", {"disable": "1", "digest": old}),
        lambda: fake.request("DELETE", f"/api2/json/config/prune/s-1234abcd-0001?digest={old}"),
        lambda: fake.request("PUT", "/api2/json/config/datastore/nas-a", {"comment": "y", "digest": "0" * 64}),
    ):
        with pytest.raises(APIError, match="detected modified configuration") as caught:
            call()
        assert caught.value.status == 400
    assert "disable" not in fake.jobs["prune"]["s-1234abcd-0001"]


def test_a_missing_job_is_a_400_like_a_plain_config_error(fake: FakePbs) -> None:
    with pytest.raises(APIError) as caught:
        fake.request("GET", "/api2/json/config/prune/s-1234abcd-0009")
    assert caught.value.status == 400


def _job_fixture(fake: FakePbs, **job) -> dict[str, list[int]]:
    found = {}
    for ns in ("", "berlin", "berlin/web"):
        found[ns] = [fake.add_snapshot("nas-a", "vm", "100", T0 - timedelta(days=d), ns=ns) for d in (1, 2, 3)]
    fake.add_job("prune", "s-1234abcd-0001", store="nas-a", schedule="daily", **job)
    return found


def _remaining(fake: FakePbs) -> dict[str, int]:
    out: dict[str, int] = {}
    for snap in fake.datastores["nas-a"]["snapshots"]:
        out[snap["ns"]] = out.get(snap["ns"], 0) + 1
    return out


def test_a_prune_job_run_prunes_its_namespace_and_below_down_to_max_depth(fake: FakePbs) -> None:
    _job_fixture(fake, **{"keep-last": 1, "max-depth": 0})
    fake.finish(fake.run_job("prune", "s-1234abcd-0001"))
    assert _remaining(fake) == {"": 1, "berlin": 3, "berlin/web": 3}  # depth 0: the root namespace only


def test_a_prune_job_without_max_depth_covers_every_namespace_and_one_with_ns_only_its_subtree(fake: FakePbs) -> None:
    _job_fixture(fake, **{"keep-last": 1})
    fake.finish(fake.run_job("prune", "s-1234abcd-0001"))
    assert _remaining(fake) == {"": 1, "berlin": 1, "berlin/web": 1}


def test_a_prune_job_with_ns_and_depth_one(fake: FakePbs) -> None:
    _job_fixture(fake, **{"keep-last": 1, "ns": "berlin", "max-depth": 1})
    fake.finish(fake.run_job("prune", "s-1234abcd-0001"))
    assert _remaining(fake) == {"": 3, "berlin": 1, "berlin/web": 1}


def test_a_prune_job_without_keep_prunes_nothing_and_protected_snapshots_stay(fake: FakePbs) -> None:
    found = _job_fixture(fake)
    fake.finish(fake.run_job("prune", "s-1234abcd-0001"))
    assert _remaining(fake) == {"": 3, "berlin": 3, "berlin/web": 3}
    fake.jobs["prune"]["s-1234abcd-0001"]["keep-last"] = 1
    old = found[""][2]
    fake.request(
        "PUT",
        "/api2/json/admin/datastore/nas-a/protected",
        {"backup-type": "vm", "backup-id": "100", "backup-time": str(old), "protected": "1"},
    )
    fake.finish(fake.run_job("prune", "s-1234abcd-0001"))
    assert _remaining(fake) == {"": 2, "berlin": 1, "berlin/web": 1}
