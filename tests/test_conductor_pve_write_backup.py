"""The PVE writer's stage-3 calls (backups): a vzdump per guest with exactly the agreed parameters, the abort of
an own backup, a backup job switched on/off, Sentinel's own emergency jobs created, changed and deleted - each
validated and refused before anything is sent. Against tests/fake_pve.py."""

import logging

import pytest
from fake_pve import FakePve

from app.services.api_client import APIError
from app.services.conductor import pve_write
from app.services.conductor.pve_write import VzdumpOptions

HOST = "pve-berlin.example.com"
CLUSTER = {
    "id": 1,
    "name": "pve-berlin",
    "api_url": f"https://{HOST}:8006",
    "api_user": "backup-sentinel@pve",
    "token_id": "sentinel",
    "token_secret": "s3cret-token",
}
COMMENT = "backup-sentinel emergency backup — do not edit"


@pytest.fixture
def fake(monkeypatch):
    pve = FakePve(HOST)
    pve.add_node("pve-node-1", version="9.2.18")
    pve.add_node("pve-node-2", version="9.2.18")
    pve.add_guest(100, "pve-node-1")
    pve.add_guest(101, "pve-node-2")
    pve.add_storage("pbs-a", "pbs", datastore="nas-a", **{"prune-backups": "keep-daily=7"})
    pve.add_job("backup-1", storage="pbs-a", schedule="21:00", all="1", exclude="101", comment="nightly")
    pve.patch(monkeypatch)
    return pve


FULL = VzdumpOptions(notes_template="{{guestname}}", performance="max-workers=4", fleecing="1,storage=local-lvm")


def test_start_vzdump_sends_exactly_these_parameters(fake):
    upid = pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", FULL, notify_none=True)
    assert fake.writes() == [
        (
            "POST",
            "/nodes/pve-node-1/vzdump",
            {"vmid": "100", "storage": "pbs-a", "mode": "snapshot", "remove": "0", "lockwait": "1",
             "fleecing": "1,storage=local-lvm", "notes-template": "{{guestname}}", "performance": "max-workers=4",
             "notification-mode": "none"},
        )
    ]  # fmt: skip
    assert upid in fake.running("pve-node-1")
    assert fake.prunes == []  # remove=0: PVE does not prune
    assert fake.last_timeout == 20.0


def test_start_vzdump_sends_remove_0_even_with_empty_options(fake):
    pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=True)
    ((_m, _p, params),) = fake.writes()
    assert params["remove"] == "0" and params["mode"] == "snapshot" and fake.prunes == []


@pytest.mark.parametrize(
    "options",
    [
        VzdumpOptions(mode="suspend\n"),
        VzdumpOptions(mode="all"),
        VzdumpOptions(notes_template="a\nb"),
        VzdumpOptions(notes_template="x" * 1025),
        VzdumpOptions(performance="x=1"),
        VzdumpOptions(performance="max-workers=4,ionice=7"),
        VzdumpOptions(bwlimit=-1),
        VzdumpOptions(fleecing="1,storage=Bad Id"),
        VzdumpOptions(fleecing="yes"),
    ],
)
def test_start_vzdump_refuses_bad_options(fake, options):
    with pytest.raises(ValueError):
        pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", options, notify_none=True)
    assert fake.calls == []


def test_start_vzdump_without_fleecing_and_below_pve_9_sends_neither(fake):
    pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=False)
    ((_m, _p, params),) = fake.writes()
    assert "fleecing" not in params and "notification-mode" not in params
    pve_write.start_vzdump(CLUSTER, "pve-node-2", 101, "pbs-a", VzdumpOptions(fleecing="0"), notify_none=False)
    assert fake.writes()[-1][2]["fleecing"] == "0"


def test_an_ok_answer_is_not_started(fake):
    fake.move_guest(100, "pve-node-2")
    with pytest.raises(pve_write.NotStarted) as info:
        pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=True)
    assert info.value.detail == "OK" and fake.tasks == {}


@pytest.mark.parametrize(("node", "vmid", "storage"), [("../x", 100, "pbs-a"), ("pve-node-1", 0, "pbs-a"),
                                                       ("pve-node-1", 100, "Bad Id"), ("pve-node-1", True, "pbs-a")])  # fmt: skip
def test_start_vzdump_refuses_bad_ids_and_sends_nothing(fake, node, vmid, storage):
    with pytest.raises(ValueError):
        pve_write.start_vzdump(CLUSTER, node, vmid, storage, VzdumpOptions(), notify_none=True)
    assert fake.calls == []


def test_abort_refuses_a_task_of_another_user_or_node_or_type(fake):
    fake.token_user = "backup-sentinel@pve!sentinel"
    own = pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=True)
    foreign = fake.start_foreign_vzdump("pve-node-2", 101)
    other_token = own.replace("!sentinel:", "!collector:")
    not_vzdump = own.replace(":vzdump:", ":qmrestore:")
    bare_user = own.replace("!sentinel:", ":")
    for node, upid in (("pve-node-2", foreign), ("pve-node-2", own), ("pve-node-1", other_token),
                       ("pve-node-1", not_vzdump), ("pve-node-1", "UPID:garbage"), ("pve-node-1", bare_user)):  # fmt: skip
        with pytest.raises(ValueError):
            pve_write.abort_backup(CLUSTER, node, upid, auth_user="backup-sentinel@pve", token_id="sentinel")
    assert fake.writes()[1:] == []
    pve_write.abort_backup(CLUSTER, "pve-node-1", own, auth_user="backup-sentinel@pve", token_id="sentinel")
    assert fake.writes()[-1][0] == "DELETE" and fake.tasks[own]["status"] == "interrupted by signal"


def test_disable_remembers_nothing_itself_and_sends_only_enabled(fake):
    switch = pve_write.set_backup_job_enabled(CLUSTER, "backup-1", False)
    assert fake.writes() == [("PUT", "/cluster/backup/backup-1", {"enabled": "0"})]
    assert (switch.before, switch.after, switch.read_back, switch.sent) == (True, False, True, True)
    assert switch.config["exclude"] == "101" and fake.jobs["backup-1"]["comment"] == "nightly"
    again = pve_write.set_backup_job_enabled(CLUSTER, "backup-1", True)
    assert (again.before, again.after) == (False, True)


def test_disable_refuses_an_own_and_a_legacy_job(fake):
    fake.add_job("bs-emg-d-0123456789", storage="pbs-a", schedule="21:00", comment=COMMENT)
    fake.add_job("look-alike", storage="pbs-a", schedule="21:00", comment=COMMENT)
    fake.add_legacy_job("legacy-1", storage="pbs-a", schedule="21:00")
    for job, error in (("bs-emg-d-0123456789", pve_write.OwnJob), ("legacy-1", pve_write.LegacyJob)):
        with pytest.raises(error):
            pve_write.set_backup_job_enabled(CLUSTER, job, False)
    assert fake.writes() == []
    pve_write.set_backup_job_enabled(CLUSTER, "look-alike", False)  # the mark without the prefix: foreign
    assert fake.writes() == [("PUT", "/cluster/backup/look-alike", {"enabled": "0"})]


def test_enabling_an_enabled_job_sends_nothing(fake):
    switch = pve_write.set_backup_job_enabled(CLUSTER, "backup-1", True)
    assert not switch.sent and fake.writes() == []


SPEC = {"storage": "pbs-a", "schedule": "2026-12-07..31 20:30", "all": "1", "exclude": "101", "mode": "snapshot",
        "remove": "0", "repeat-missed": "0", "notification-mode": "notification-system", "comment": COMMENT}  # fmt: skip


def test_create_an_own_job(fake):
    pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-0123456789", SPEC)
    assert fake.writes() == [("POST", "/cluster/backup", {"id": "bs-emg-d-0123456789", **SPEC})]
    assert fake.calls[0] == ("GET", "/cluster/backup", {})  # the list is read first: existence never from an error


def test_create_refuses_a_foreign_id_a_comment_without_the_mark_and_an_existing_id(fake):
    with pytest.raises(pve_write.NotOwn):
        pve_write.create_own_backup_job(CLUSTER, "backup-2", SPEC)
    with pytest.raises(ValueError):
        pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", {**SPEC, "comment": "emergency"})
    with pytest.raises(ValueError):
        pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", {**SPEC, "prune-backups": "keep-last=1"})
    with pytest.raises(ValueError):
        pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", {**SPEC, "remove": "1"})
    fake.add_job("bs-emg-d-1", storage="pbs-a", schedule="21:00", comment=COMMENT)
    with pytest.raises(ValueError):
        pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", SPEC)
    assert fake.writes() == []


def test_update_and_delete_an_own_job(fake):
    pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", SPEC)
    pve_write.update_own_backup_job(CLUSTER, "bs-emg-d-1", {"schedule": "2026-12-08..31 20:30"}, delete=["exclude"])
    assert fake.writes()[-1] == ("PUT", "/cluster/backup/bs-emg-d-1",
                                 {"schedule": "2026-12-08..31 20:30", "delete": "exclude"})  # fmt: skip
    with pytest.raises(ValueError):
        pve_write.update_own_backup_job(CLUSTER, "bs-emg-d-1", {"enabled": "0"})
    pve_write.delete_own_backup_job(CLUSTER, "bs-emg-d-1")
    assert fake.writes()[-1] == ("DELETE", "/cluster/backup/bs-emg-d-1", {}) and "bs-emg-d-1" not in fake.jobs


def test_update_and_delete_refuse_a_job_that_is_not_own(fake):
    fake.add_job("bs-emg-d-2", storage="pbs-a", schedule="21:00", comment="a human's job")
    for call in (
        lambda: pve_write.update_own_backup_job(CLUSTER, "bs-emg-d-2", {"schedule": "22:00"}),
        lambda: pve_write.delete_own_backup_job(CLUSTER, "bs-emg-d-2"),
        lambda: pve_write.delete_own_backup_job(CLUSTER, "backup-1"),
    ):
        with pytest.raises(pve_write.NotOwn):
            call()
    assert fake.writes() == []


def test_one_info_line_per_write_and_never_the_token(fake, caplog):
    caplog.set_level(logging.INFO, logger="app.services.conductor.pve_write")
    pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=True)
    pve_write.set_backup_job_enabled(CLUSTER, "backup-1", False)
    pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", SPEC)
    lines = [r.getMessage() for r in caplog.records if r.name == "app.services.conductor.pve_write"]
    assert len(lines) == 3 and all(line.startswith("conductor write: PVE ") for line in lines)
    assert not any("s3cret" in line for line in caplog.messages)


def test_a_timeout_is_an_apierror_without_status(fake):
    fake.fail_next["POST"] = APIError("PVE API request failed for POST: timed out")
    with pytest.raises(APIError) as info:
        pve_write.start_vzdump(CLUSTER, "pve-node-1", 100, "pbs-a", VzdumpOptions(), notify_none=True)
    assert info.value.status is None and not isinstance(info.value, pve_write.NotStarted)
    assert fake.tasks == {}


def test_an_unknown_job_reads_as_pve_answers_it(fake):
    with pytest.raises(APIError) as info:
        fake.request("GET", "/api2/json/cluster/backup/bs-emg-d-nope")
    assert info.value.status == 400 and "No such job 'bs-emg-d-nope'" in str(info.value)
    pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-nope", SPEC)  # created: absence comes from the list
    assert "bs-emg-d-nope" in fake.jobs


def test_create_with_an_unreadable_list_sends_nothing(fake):
    fake.fail_next["GET"] = APIError("timed out")
    with pytest.raises(pve_write.NotSent):
        pve_write.create_own_backup_job(CLUSTER, "bs-emg-d-1", SPEC)
    assert fake.writes() == []
