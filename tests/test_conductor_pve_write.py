"""The conductor's one PVE writer (task 9d): exactly two calls (`PUT /storage/{id}`, `PUT /cluster/backup/{id}`),
exactly one parameter (`prune-backups`: keep-all=1, or the remembered original / `delete=prune-backups`), each
after a read of the object, with the digest where PVE has one. Against tests/fake_pve.py."""

import logging
import unittest
from unittest import mock

import pytest
from fake_pve import FakePve

from app.services.api_client import APIError
from app.services.conductor import pve_write

HOST = "pve-berlin.example.com"
CLUSTER = {
    "id": 1,
    "name": "pve-berlin",
    "api_url": f"https://{HOST}:8006",
    "api_user": "backup-sentinel@pve",
    "token_id": "pve-berlin-collector",
    "token_secret": "s3cret-token",
}


@pytest.fixture
def fake(monkeypatch):
    pve = FakePve(HOST)
    pve.add_storage("pbs-a", "pbs", datastore="nas-a", server="pbs-frankfurt.example.com",
                    **{"prune-backups": "keep-daily=7,keep-last=3"})  # fmt: skip
    pve.add_storage("local", "dir", path="/var/lib/vz", **{"prune-backups": "keep-last=2"})
    pve.add_storage("pbs-old", "pbs", datastore="nas-b", maxfiles="3")
    pve.add_job("backup-1", storage="pbs-a", schedule="21:00", vmid="100,101", mode="snapshot",
                comment="nightly", **{"prune-backups": "keep-weekly=4"})  # fmt: skip
    pve.patch(monkeypatch)
    return pve


def test_storage_keep_all_reads_sends_one_parameter_with_the_digest_and_reads_back(fake):
    digest = fake.digest()
    change = pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert fake.calls == [
        ("GET", "/storage/pbs-a", {}),
        ("PUT", "/storage/pbs-a", {"prune-backups": "keep-all=1", "digest": digest}),
        ("GET", "/storage/pbs-a", {}),
    ]
    assert change.before_raw == "keep-daily=7,keep-last=3"  # as PVE answered it
    assert (change.before, change.after, change.read_back, change.sent) == (
        "keep-last=3,keep-daily=7",  # canonical: PVE's option order
        "keep-all=1",
        True,
        True,
    )
    assert fake.storages["pbs-a"]["datastore"] == "nas-a"  # nothing else touched
    assert fake.last_auth == "PVEAPIToken=backup-sentinel@pve!pve-berlin-collector=s3cret-token"
    assert fake.last_timeout == 20.0


def test_job_keep_all_sends_only_prune_backups_and_leaves_the_job_as_it_was(fake):
    before = dict(fake.jobs["backup-1"])
    change = pve_write.job_keep_all(CLUSTER, "backup-1")
    assert fake.calls == [
        ("GET", "/cluster/backup/backup-1", {}),
        ("PUT", "/cluster/backup/backup-1", {"prune-backups": "keep-all=1"}),  # PVE has no digest for a job
        ("GET", "/cluster/backup/backup-1", {}),
    ]
    assert (change.before, change.after) == ("keep-weekly=4", "keep-all=1")
    assert fake.jobs["backup-1"] == {**before, "prune-backups": "keep-all=1"}


def test_a_job_answered_as_an_object_with_string_values_is_read_as_its_canonical_string(fake):
    fake.jobs["backup-1"]["prune-backups"] = "keep-yearly=10,keep-daily=30,keep-hourly=24"
    assert fake.request("GET", "/cluster/backup/backup-1")["prune-backups"] == {
        "keep-yearly": "10",
        "keep-daily": "30",
        "keep-hourly": "24",
    }  # fmt: skip  (the shape seen live on PVE 9)
    change = pve_write.job_keep_all(CLUSTER, "backup-1")
    assert change.before == "keep-hourly=24,keep-daily=30,keep-yearly=10"
    assert change.before_raw == {"keep-yearly": "10", "keep-daily": "30", "keep-hourly": "24"}
    # what is SENT is always the property string, and restore sends the canonical string back
    assert fake.writes()[-1][2] == {"prune-backups": "keep-all=1"}
    fake.calls.clear()
    pve_write.restore_job(CLUSTER, "backup-1", change.before)
    assert fake.writes() == [("PUT", "/cluster/backup/backup-1", {"prune-backups": change.before})]
    assert fake.jobs["backup-1"]["prune-backups"] == "keep-hourly=24,keep-daily=30,keep-yearly=10"


def test_both_shapes_read_the_same():
    assert pve_write.canonical("keep-daily=7,keep-last=3") == pve_write.canonical({"keep-last": "3", "keep-daily": "7"})
    assert pve_write.canonical("keep-all=1") == "keep-all=1"
    assert pve_write.canonical({}) is None and pve_write.canonical("") is None and pve_write.canonical(None) is None


@pytest.mark.parametrize(
    ("call", "args", "words"),
    [
        (pve_write.storage_keep_all, ("local",), "not a PBS storage"),
        (pve_write.storage_keep_all, ("pbs-old",), "maxfiles"),
        (pve_write.restore_storage, ("pbs-a", "keep-last=3"), "not as Backup Sentinel left it"),
        (pve_write.restore_job, ("backup-1", None), "not as Backup Sentinel left it"),
    ],
)
def test_refusals_after_the_read_send_nothing(fake, call, args, words):
    with pytest.raises(ValueError, match=words):
        call(CLUSTER, *args)
    assert fake.writes() == []


def test_an_object_that_keeps_everything_already_is_refused(fake):
    fake.storages["pbs-a"]["prune-backups"] = "keep-all=1"
    with pytest.raises(ValueError, match="keeps everything already"):
        pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert fake.writes() == []


@pytest.mark.parametrize(
    ("call", "args"),
    [
        (pve_write.storage_keep_all, ("../nodes",)),
        (pve_write.storage_keep_all, ("PBS A",)),
        (pve_write.job_keep_all, ("a/b",)),
        (pve_write.job_keep_all, ("",)),
        (pve_write.restore_storage, ("pbs-a", "keep-all=1,keep-last=3")),
        (pve_write.restore_storage, ("pbs-a", "maxfiles=3")),
        (pve_write.restore_storage, ("pbs-a", "keep-last=3&delete=content")),
        (pve_write.restore_job, ("backup-1", "keep-daily=-1")),
        (pve_write.restore_job, ("backup-1", "")),
    ],
)
def test_bad_input_is_refused_before_anything_goes_out(fake, call, args):
    with pytest.raises(ValueError):
        call(CLUSTER, *args)
    assert fake.calls == []


def test_an_unknown_job_or_storage_is_not_sent(fake):
    with pytest.raises(pve_write.NotSent, match="No such job"):
        pve_write.job_keep_all(CLUSTER, "backup-9")
    with pytest.raises(pve_write.NotSent, match="does not exist"):
        pve_write.storage_keep_all(CLUSTER, "pbs-z")
    assert fake.writes() == []


def test_a_digest_conflict_is_pves_refusal_with_its_status(fake):
    digests = iter(["a" * 40, "b" * 40, "b" * 40])
    with mock.patch.object(fake, "digest", side_effect=lambda: next(digests)):
        with pytest.raises(APIError) as caught:
            pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert caught.value.status == 400
    assert not isinstance(caught.value, pve_write.NotSent)
    assert "modified configuration" in str(caught.value)
    assert fake.storages["pbs-a"]["prune-backups"] == "keep-daily=7,keep-last=3"


def test_a_denied_read_is_not_sent_a_denied_write_has_its_status(fake):
    fake.deny("/storage/pbs-a", "GET")
    with pytest.raises(pve_write.NotSent):
        pve_write.storage_keep_all(CLUSTER, "pbs-a")
    fake._denied.clear()
    fake.deny("/cluster/backup", "PUT")
    with pytest.raises(APIError) as caught:
        pve_write.job_keep_all(CLUSTER, "backup-1")
    assert caught.value.status == 403


def test_a_timeout_of_the_write_is_an_unknown_outcome(fake):
    fake.fail_next["PUT"] = APIError("PVE API request failed for PUT /storage/pbs-a: timed out")
    with pytest.raises(APIError) as caught:
        pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert caught.value.status is None and not isinstance(caught.value, pve_write.NotSent)


def test_a_failed_read_back_leaves_the_after_value_unknown(fake):
    real = fake.request

    def request(method, path, data=None):
        if method == "GET" and any(c[0] == "PUT" for c in fake.calls):
            fake.calls.append((method, path, {}))
            raise APIError("PVE API request failed: timed out")
        return real(method, path, data)

    with mock.patch.object(fake, "request", side_effect=request):
        change = pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert (change.sent, change.read_back, change.after) == (True, False, None)


def test_remember_is_called_with_the_read_value_before_the_write_and_can_stop_it(fake):
    seen = []

    def remember(original, raw):
        seen.append((original, raw, [c[0] for c in fake.calls]))

    pve_write.job_keep_all(CLUSTER, "backup-1", remember)
    assert seen == [("keep-weekly=4", {"keep-weekly": "4"}, ["GET"])]  # read, remembered, then written
    fake.calls.clear()

    def refuse(original, raw):
        raise RuntimeError("the database is gone")

    with pytest.raises(RuntimeError):
        pve_write.storage_keep_all(CLUSTER, "pbs-a", refuse)
    assert fake.writes() == []


def test_restore_variants(fake):
    pve_write.storage_keep_all(CLUSTER, "pbs-a")
    pve_write.job_keep_all(CLUSTER, "backup-1")
    fake.calls.clear()
    digest = fake.digest()
    change = pve_write.restore_storage(CLUSTER, "pbs-a", "keep-daily=7,keep-last=3")
    assert fake.writes() == [("PUT", "/storage/pbs-a", {"prune-backups": "keep-last=3,keep-daily=7", "digest": digest})]
    assert change.after == "keep-last=3,keep-daily=7"
    fake.calls.clear()
    change = pve_write.restore_job(CLUSTER, "backup-1", None)  # it had none: the storage's rule applies again
    assert fake.writes() == [("PUT", "/cluster/backup/backup-1", {"delete": "prune-backups"})]
    assert change.after is None and "prune-backups" not in fake.jobs["backup-1"]
    # a storage that had none: delete, with the digest
    pve_write.storage_keep_all(CLUSTER, "pbs-a")
    fake.calls.clear()
    digest = fake.digest()
    pve_write.restore_storage(CLUSTER, "pbs-a", None)
    assert fake.writes() == [("PUT", "/storage/pbs-a", {"delete": "prune-backups", "digest": digest})]


def test_restore_of_what_is_there_already_sends_nothing(fake):
    change = pve_write.restore_storage(CLUSTER, "pbs-a", "keep-daily=7,keep-last=3")
    assert change.sent is False and fake.writes() == []


def test_one_info_line_per_write_without_the_token(fake, caplog):
    with caplog.at_level(logging.INFO, logger="app.services.conductor.pve_write"):
        pve_write.storage_keep_all(CLUSTER, "pbs-a")
    lines = [r.getMessage() for r in caplog.records if r.name == "app.services.conductor.pve_write"]
    assert len(lines) == 1
    assert lines[0].startswith("conductor write: PVE ")
    assert "pbs-a" in lines[0] and HOST in lines[0]
    assert "s3cret" not in caplog.text


class OnlyTheseCalls(unittest.TestCase):
    def test_the_module_sends_only_put_to_the_two_paths(self):
        import ast
        from pathlib import Path

        source = Path(pve_write.__file__).read_text(encoding="utf-8")
        calls = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "api_send"
        ]
        self.assertEqual(len(calls), 1, "one place sends")
        # Stage 3: that one place takes the method of `_send`'s callers - PUT (stage 2's two calls and a job's
        # enabled), POST (a vzdump, an own job) and DELETE (an own backup's abort, an own job) only.
        self.assertEqual(calls[0].args[0].id, "method")
        methods = {
            kw.value.value
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_send"
            for kw in node.keywords
            if kw.arg == "method"
        }
        self.assertEqual(methods, {"POST", "DELETE"})  # every other `_send` is a PUT (the default)


# ----- task 9d fix round 1 ------------------------------------------------------------------


def test_a_storage_read_without_a_valid_digest_is_not_changed(fake):
    with mock.patch.object(fake, "digest", return_value="not-a-digest"):
        with pytest.raises(ValueError, match="digest"):
            pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert fake.writes() == []


def test_a_legacy_cron_job_is_refused(fake):
    fake.add_legacy_job("cron-1", storage="pbs-a", vmid="100", **{"prune-backups": "keep-last=2"})
    assert "type" not in fake.request("GET", "/cluster/backup/cron-1")  # a vzdump.cron job has no type
    assert fake.request("GET", "/cluster/backup/backup-1")["type"] == "vzdump"
    with pytest.raises(pve_write.LegacyJob):
        pve_write.job_keep_all(CLUSTER, "cron-1")
    assert fake.writes() == []


def test_a_job_with_dumpdir_is_refused(fake):
    fake.jobs["backup-1"]["dumpdir"] = "/mnt/dump"
    with pytest.raises(ValueError, match="dumpdir"):
        pve_write.job_keep_all(CLUSTER, "backup-1")
    assert fake.writes() == []


def test_an_answer_to_the_put_that_is_no_json_is_an_unknown_outcome(fake):
    def odd(*args, **kwargs):
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    with mock.patch.object(pve_write, "api_send", side_effect=odd):
        with pytest.raises(APIError) as caught:
            pve_write.storage_keep_all(CLUSTER, "pbs-a")
    assert caught.value.status is None  # the write may have happened: never "refused"
