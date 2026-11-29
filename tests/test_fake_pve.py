"""The fake PVE grows strictly for stage 3 (docs/conductor-pve-api.md, section "Stage 3"): what it answers and
what it refuses. No database."""

from datetime import UTC, datetime

import pytest
from fake_pve import FakePve

from app.services.api_client import APIError

HOST = "pve-berlin.example.com"


@pytest.fixture
def fake() -> FakePve:
    f = FakePve(HOST)
    f.add_node("pve-node-1")
    f.add_node("pve-node-2")
    f.add_guest(100, "pve-node-1")
    f.add_guest(101, "pve-node-2")
    f.add_storage("pbs-a", "pbs", **{"prune-backups": "keep-daily=7"})
    return f


def vzdump(fake: FakePve, node: str = "pve-node-1", **params: str):
    return fake.request("POST", f"/api2/json/nodes/{node}/vzdump", {"vmid": "100", "storage": "pbs-a", "remove": "0",
                                                                     **params})  # fmt: skip


def refused(call) -> APIError:
    with pytest.raises(APIError) as info:
        call()
    return info.value


def test_vzdump_returns_a_upid_and_lists_it_running(fake: FakePve) -> None:
    upid = vzdump(fake)
    assert upid.startswith("UPID:pve-node-1:") and ":vzdump:100:backup-sentinel@pve!sentinel:" in upid
    (row,) = fake.request("GET", "/api2/json/nodes/pve-node-1/tasks", {"source": "active", "typefilter": "vzdump"})
    assert row["upid"] == upid and row["id"] == "100" and "endtime" not in row
    status = fake.request("GET", f"/api2/json/nodes/pve-node-1/tasks/{upid}/status")
    assert status["status"] == "running" and "exitstatus" not in status
    fake.finish(upid)
    assert fake.request("GET", f"/api2/json/nodes/pve-node-1/tasks/{upid}/status")["exitstatus"] == "OK"
    assert fake.request("GET", "/api2/json/nodes/pve-node-1/tasks", {"source": "active"}) == []


def test_vzdump_for_a_guest_on_another_node_answers_ok_and_starts_nothing(fake: FakePve) -> None:
    assert vzdump(fake, vmid="101") == "OK"
    assert fake.tasks == {}


@pytest.mark.parametrize("extra", [{"job-id": "backup-1"}, {"ionice": "7"}, {"prune-backups": "keep-last=1"},
                                   {"all": "1"}, {"stop": "1"}])  # fmt: skip
def test_vzdump_rejects_an_unknown_parameter(fake: FakePve, extra: dict) -> None:
    assert refused(lambda: vzdump(fake, **extra)).status == 400
    assert fake.tasks == {}


def test_notification_mode_none_is_refused_as_on_a_real_pve(fake: FakePve) -> None:
    # seen live on PVE 9.2: vzdump's enumeration is auto, legacy-sendmail, notification-system
    assert refused(lambda: vzdump(fake, **{"notification-mode": "none"})).status == 400
    assert refused(lambda: vzdump(fake, vmid="101", **{"notification-mode": "silent"})).status == 400
    assert vzdump(fake, **{"notification-mode": "notification-system"}).startswith("UPID:")


def test_a_second_vzdump_on_a_busy_node_ends_with_the_lock_timeout(fake: FakePve) -> None:
    foreign = fake.start_foreign_vzdump("pve-node-1", None)
    assert ":vzdump::root@pam:" in foreign
    upid = vzdump(fake)
    fake.finish(upid)
    status = fake.request("GET", f"/api2/json/nodes/pve-node-1/tasks/{upid}/status")
    assert status["exitstatus"] == "can't acquire lock '/var/run/vzdump.lock' - got timeout"


def test_a_locked_guest_ends_with_job_errors(fake: FakePve) -> None:
    fake.add_guest(102, "pve-node-1", lock="backup")
    upid = vzdump(fake, vmid="102")
    fake.finish(upid)
    assert fake.tasks[upid]["status"] == "job errors"


def test_vzdump_without_remove_prunes_by_the_storage_rule(fake: FakePve) -> None:
    fake.request("POST", "/api2/json/nodes/pve-node-1/vzdump", {"vmid": "100", "storage": "pbs-a"})
    assert fake.prunes == [("pbs-a", 100, "keep-daily=7")]
    vzdump(fake, "pve-node-2", vmid="101")
    assert len(fake.prunes) == 1


def test_performance_without_sys_modify_is_403(fake: FakePve) -> None:
    fake.permissions["/"] = {"Sys.Audit": 1}
    assert refused(lambda: vzdump(fake, performance="max-workers=4")).status == 403
    assert refused(lambda: vzdump(fake, bwlimit="1000")).status == 403
    assert vzdump(fake).startswith("UPID:")


def test_abort_of_a_foreign_task_without_sys_modify_is_403(fake: FakePve) -> None:
    fake.permissions["/"] = {"Sys.Audit": 1}
    foreign = fake.start_foreign_vzdump("pve-node-2", 101)
    assert refused(lambda: fake.request("DELETE", f"/api2/json/nodes/pve-node-2/tasks/{foreign}")).status == 403
    own = vzdump(fake)
    fake.request("DELETE", f"/api2/json/nodes/pve-node-1/tasks/{own}")
    assert fake.tasks[own]["status"] == "interrupted by signal"


def test_backup_job_create_list_delete(fake: FakePve) -> None:
    spec = {"storage": "pbs-a", "schedule": "21:00", "vmid": "100", "fleecing": "1,storage=local-lvm"}
    assert refused(lambda: fake.request("POST", "/api2/json/cluster/backup", spec)).status == 400  # no id
    fake.request("POST", "/api2/json/cluster/backup", {"id": "bs-emg-d-1", **spec})
    assert (
        refused(lambda: fake.request("POST", "/api2/json/cluster/backup", {"id": "bs-emg-d-1", **spec})).status == 500
    )
    (job,) = fake.request("GET", "/api2/json/cluster/backup")
    assert job["id"] == "bs-emg-d-1" and job["fleecing"] == {"enabled": 1, "storage": "local-lvm"}
    assert refused(lambda: fake.request("POST", "/api2/json/cluster/backup", {"id": "x", "bogus": "1"})).status == 400
    fake.request("DELETE", "/api2/json/cluster/backup/bs-emg-d-1")
    assert fake.request("GET", "/api2/json/cluster/backup") == []
    assert refused(lambda: fake.request("DELETE", "/api2/json/cluster/backup/bs-emg-d-1")).status == 500


def test_a_job_answers_enabled_and_its_objects_as_seen_live(fake: FakePve) -> None:
    fake.add_job("backup-1", storage="pbs-a", schedule="21:00", all="1", exclude="101", performance="max-workers=4")
    fake.request("PUT", "/api2/json/cluster/backup/backup-1", {"enabled": "0"})
    job = fake.request("GET", "/api2/json/cluster/backup/backup-1")
    assert job["enabled"] == 0 and job["performance"] == {"max-workers": "4"}


def test_schedule_analyze_evaluates_a_day_range_in_the_node_zone(fake: FakePve) -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    rows = fake.request("GET", "/api2/json/cluster/jobs/schedule-analyze",
                        {"schedule": "2026-12-07..31 20:30", "starttime": str(int(start.timestamp())), "iterations": "5"})  # fmt: skip
    times = [datetime.fromtimestamp(r["timestamp"], UTC) for r in rows]
    assert times == [datetime(2026, 12, d, 19, 30, tzinfo=UTC) for d in range(7, 12)]
    weekly = fake.request("GET", "/api2/json/cluster/jobs/schedule-analyze",
                          {"schedule": "fri 2026-12-07..31 20:30", "starttime": str(int(start.timestamp())), "iterations": "5"})  # fmt: skip
    assert [datetime.fromtimestamp(r["timestamp"], UTC).day for r in weekly] == [11, 18, 25]


def test_schedule_analyze_refuses_an_unknown_form(fake: FakePve) -> None:
    for text in ("every day", "2026-12-07..2027-01-15 20:30", "*-*-* 20:30"):
        error = refused(
            lambda text=text: fake.request("GET", "/api2/json/cluster/jobs/schedule-analyze", {"schedule": text})
        )
        assert error.status == 400 and "regex" in str(error)


def test_unknown_parameters_and_paths_are_errors(fake: FakePve) -> None:
    assert refused(lambda: fake.request("GET", "/api2/json/nodes/pve-node-1/tasks", {"bogus": "1"})).status == 400
    assert refused(lambda: fake.request("GET", "/api2/json/nodes/pve-node-1/qemu")).status == 501
