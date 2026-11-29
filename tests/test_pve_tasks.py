"""The PVE read helpers of stage 3 against the fake PVE (GET only, `retries=0`)."""

from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from fake_pve import FakePve

from app.services import pve_tasks
from app.services.api_client import APIError

HOST = "pve-berlin.example.com"
CLUSTER = {"api_url": f"https://{HOST}:8006", "api_user": "backup-sentinel@pve", "token_id": "sentinel",
           "token_secret": "s"}  # fmt: skip
UPID = "UPID:pve-node-1:0000ABCD:00112233:6745A1B2:vzdump:100:backup-sentinel@pve!sentinel:"


@pytest.fixture
def fake(monkeypatch) -> FakePve:
    f = FakePve(HOST)
    f.add_node("pve-node-1", timezone="Europe/Berlin", version="9.2.18")
    f.add_guest(100, "pve-node-1", name="web")
    f.add_guest(101, "pve-node-1", template=True)
    f.add_guest(102, "pve-node-1", lock="backup")
    f.add_storage("pbs-a")
    f.patch(monkeypatch)
    return f


def test_upid_parsers() -> None:
    assert pve_tasks.upid_user(UPID) == "backup-sentinel@pve!sentinel"
    assert pve_tasks.upid_node(UPID) == "pve-node-1"
    assert pve_tasks.upid_type(UPID) == "vzdump"
    assert pve_tasks.upid_id(UPID) == "100"
    assert pve_tasks.upid_started(UPID) == datetime.fromtimestamp(0x6745A1B2, UTC)
    job_run = "UPID:pve-node-1:0000ABCD:00112233:6745A1B2:vzdump::root@pam:"
    assert pve_tasks.upid_id(job_run) == "" and pve_tasks.upid_user(job_run) == "root@pam"
    for bad in ("", "UPID:x", None, "UPID:pve-node-1:zz:00112233:6745A1B2:vzdump:100:u@pam:"):
        assert pve_tasks.upid_user(bad) is None and pve_tasks.upid_node(bad) is None


def test_node_tasks_running_and_finished(fake: FakePve) -> None:
    upid = fake.request(
        "POST", "/api2/json/nodes/pve-node-1/vzdump", {"vmid": "100", "storage": "pbs-a", "remove": "0"}
    )
    (row,) = pve_tasks.node_tasks(CLUSTER, "pve-node-1", running=True)
    assert row["upid"] == upid and row["id"] == "100"
    assert pve_tasks.node_tasks(CLUSTER, "pve-node-1", running=False) == []
    fake.finish(upid, "WARNINGS: 2")
    (done,) = pve_tasks.node_tasks(CLUSTER, "pve-node-1", running=False, since=fake.now - timedelta(hours=3))
    assert done["status"] == "WARNINGS: 2" and "endtime" in done
    assert pve_tasks.node_tasks(CLUSTER, "pve-node-1", running=False, vmid=101) == []
    method, path, params = fake.calls[-1]
    assert (method, path) == ("GET", "/nodes/pve-node-1/tasks") and params["source"] == "archive"


def test_task_status(fake: FakePve) -> None:
    upid = fake.request(
        "POST", "/api2/json/nodes/pve-node-1/vzdump", {"vmid": "100", "storage": "pbs-a", "remove": "0"}
    )
    assert pve_tasks.task_status(CLUSTER, "pve-node-1", upid)["status"] == "running"
    fake.finish(upid, "job errors")
    status = pve_tasks.task_status(CLUSTER, "pve-node-1", upid)
    assert (status["status"], status["exitstatus"], status["id"]) == ("stopped", "job errors", "100")
    with pytest.raises(APIError):
        pve_tasks.task_status(CLUSTER, "pve-node-1", UPID)


def test_vm_resources_time_version_jobs(fake: FakePve) -> None:
    rows = pve_tasks.vm_resources(CLUSTER)
    assert rows[100]["node"] == "pve-node-1" and "template" not in rows[100] and "lock" not in rows[100]
    assert rows[101]["template"] == 1 and rows[102]["lock"] == "backup"
    assert pve_tasks.node_timezone(CLUSTER, "pve-node-1") == "Europe/Berlin"
    assert pve_tasks.pve_version(CLUSTER) == (9, 2)
    fake.add_job("backup-1", storage="pbs-a", schedule="21:00", vmid="100")
    assert [j["id"] for j in pve_tasks.backup_jobs(CLUSTER)] == ["backup-1"]


def test_schedule_events(fake: FakePve) -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    events = pve_tasks.schedule_events(CLUSTER, "2026-12-07 03:00", start, iterations=3)
    assert events == [datetime(2026, 12, 7, 2, 0, tzinfo=UTC)]


def test_every_read_asks_once(fake: FakePve) -> None:
    with mock.patch.object(pve_tasks, "api_get", wraps=pve_tasks.api_get) as spy:
        pve_tasks.vm_resources(CLUSTER)
        pve_tasks.node_tasks(CLUSTER, "pve-node-1", running=True)
        pve_tasks.pve_version(CLUSTER)
    assert spy.call_count == 3
    assert all(
        call.kwargs["retries"] == 0 and call.kwargs["timeout"] == pve_tasks.TIMEOUT for call in spy.call_args_list
    )
    assert not fake.writes()
