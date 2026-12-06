"""A fleecing storage that preallocates (v4.20.0): the settings warn about it and one click sets
`preallocation=off` on that ONE PVE storage. Against tests/fake_pve.py."""

import pytest
from fake_pve import FakePve

from app.services import proxmox
from app.services.api_client import APIError
from app.services.conductor import fleecing_storage, pve_retention, pve_write

HOST = "pve-berlin.example.com"
CLUSTER = {"id": 1, "name": "pve-berlin", "api_url": f"https://{HOST}:8006", "api_user": "backup-sentinel@pve",
           "token_id": "pve-berlin-collector", "token_secret": "s3cret-token"}  # fmt: skip


@pytest.fixture
def fake(monkeypatch):
    pve = FakePve(HOST)
    pve.add_storage("nas-fleece", "nfs", content="images", server="nas.example.com", export="/fleece")
    pve.add_storage("nas-off", "nfs", content="images", preallocation="off")
    pve.add_storage("thin", "lvmthin", content="images")
    pve.add_storage("pbs-a", "pbs", datastore="nas-a")
    pve.patch(monkeypatch)
    pve_retention.reset_rights()
    return pve


def rows(fake):
    return proxmox.pve_storages(fake.request("GET", "/storage"))


def test_the_storage_list_carries_the_preallocation(fake):
    found = {r["storage_id"]: r["preallocation"] for r in rows(fake)}
    assert found == {"nas-fleece": "", "nas-off": "off", "thin": "", "pbs-a": ""}  # "": not set, PVE's default


def test_only_a_used_file_based_storage_that_preallocates_is_warned_about(fake):
    used = fleecing_storage.used("nas-fleece", {"n1": None, "n2": "off", "n3": "nas-off"}, ["default", "thin", None])
    assert used == {"nas-fleece", "nas-off", "thin"}
    # nas-off is off, thin is no file-based storage (its images are there at once)
    assert fleecing_storage.warnings(rows(fake), used) == [{"storage": "nas-fleece", "value": "metadata"}]
    assert fleecing_storage.warnings(rows(fake), {"nas-off"}) == []
    assert fleecing_storage.warnings(rows(fake), set()) == []  # not used for fleecing: no business of ours
    # stored before the column existed: nothing is claimed until the next sync
    assert fleecing_storage.warnings([{"storage_id": "x", "type": "nfs", "preallocation": "?"}], {"x"}) == []
    assert fleecing_storage.warnings([{"storage_id": "x", "type": "nfs", "preallocation": "falloc"}], {"x"}) == [
        {"storage": "x", "value": "falloc"}
    ]


def test_the_write_is_one_parameter_with_the_digest_after_a_read_and_is_read_back(fake):
    digest = fake.digest()
    change = pve_write.storage_preallocation_off(CLUSTER, "nas-fleece")
    assert fake.calls == [
        ("GET", "/storage/nas-fleece", {}),
        ("PUT", "/storage/nas-fleece", {"preallocation": "off", "digest": digest}),
        ("GET", "/storage/nas-fleece", {}),
    ]
    assert (change.before, change.after, change.read_back) == (None, "off", True)
    assert fake.storages["nas-fleece"]["export"] == "/fleece"  # nothing else touched


def test_the_write_refuses_what_it_is_not_for_and_sends_nothing(fake):
    with pytest.raises(pve_write.AlreadyOff):
        pve_write.storage_preallocation_off(CLUSTER, "nas-off")
    for storage in ("thin", "pbs-a"):
        with pytest.raises(ValueError):
            pve_write.storage_preallocation_off(CLUSTER, storage)
    with pytest.raises(pve_write.NotSent):
        pve_write.storage_preallocation_off(CLUSTER, "gone")
    assert not [c for c in fake.calls if c[0] != "GET"]


def test_the_click_checks_the_right_writes_stores_and_audits(fake, monkeypatch):
    stored, audits = [], []
    listed = [dict(r) for r in rows(fake)]
    monkeypatch.setattr(fleecing_storage.db, "list_pve_storages", lambda cid: listed)
    monkeypatch.setattr(fleecing_storage.db, "set_pve_storage_preallocation", lambda *a: stored.append(a))
    monkeypatch.setattr(pve_retention, "_audit", lambda *a: audits.append(a))
    assert fleecing_storage.switch_off(CLUSTER, "nas-fleece", "admin").code == "off"
    assert stored == [(1, "nas-fleece", "off")] and fake.storages["nas-fleece"]["preallocation"] == "off"
    assert audits[0][1:3] == ("conductor.fleecing_preallocation_off", "pve-berlin · nas-fleece")
    assert "preallocation (default: metadata) -> off; read back: off" in audits[0][3]
    # again: PVE has it off already, the stored value just follows
    assert fleecing_storage.switch_off(CLUSTER, "nas-fleece", "admin").code == "already"
    # not a storage the warning can offer
    for storage in ("thin", "pbs-a", "unknown"):
        assert fleecing_storage.switch_off(CLUSTER, storage, "admin").code == "refused"
    assert len([c for c in fake.calls if c[0] == "PUT"]) == 1


def test_without_the_right_nothing_is_sent(fake, monkeypatch):
    fake.storages["nas-fleece"].pop("preallocation", None)
    fake.permissions["/storage"] = {"Datastore.Audit": 1}
    pve_retention.reset_rights()
    monkeypatch.setattr(fleecing_storage.db, "list_pve_storages", lambda cid: [dict(r) for r in rows(fake)])
    outcome = fleecing_storage.switch_off(CLUSTER, "nas-fleece", "admin")
    assert outcome.code == "denied" and not [c for c in fake.calls if c[0] == "PUT"]


def test_a_refusal_of_pve_is_said_and_audited(fake, monkeypatch):
    audits = []
    monkeypatch.setattr(fleecing_storage.db, "list_pve_storages", lambda cid: [dict(r) for r in rows(fake)])
    monkeypatch.setattr(pve_retention, "_audit", lambda *a: audits.append(a))

    def refuse(*a, **k):
        error = APIError("PVE returned HTTP 403")
        error.status = 403
        raise error

    monkeypatch.setattr(pve_write, "_send", refuse)
    assert fleecing_storage.switch_off(CLUSTER, "nas-fleece", "admin").code == "failed"
    assert "NOT changed" in audits[0][3]


def test_the_notice_names_the_storage_and_ignores_anything_else():
    from app.i18n import DEFAULT_LANGUAGE, set_language

    set_language("en")
    try:
        ok = fleecing_storage.notice({"fleecing_pre": "off", "fleecing_storage": "nas-fleece"})
        assert ok == {"ok": True, "title": "Fleecing | nas-fleece", "msg": "Preallocation is off."}
        assert fleecing_storage.notice({"fleecing_pre": "denied", "fleecing_storage": "<b>"})["title"] == "Fleecing | ?"
        assert fleecing_storage.notice({"fleecing_pre": "nonsense"}) is None and fleecing_storage.notice({}) is None
    finally:
        set_language(DEFAULT_LANGUAGE)
