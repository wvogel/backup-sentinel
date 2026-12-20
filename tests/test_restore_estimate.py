"""Restore progress and finish time count the data a disk holds, not its full size."""

import hashlib
from datetime import UTC, datetime, timedelta

from app.services import restore_estimate as est
from app.services.pbs_space import FIDX_MAGIC

CHUNK = 4 * 1024 * 1024
ZERO = hashlib.sha256(bytes(CHUNK)).digest()


def _index(chunks: list[bytes], size: int | None = None) -> bytes:
    header = bytearray(4096)
    header[:8] = FIDX_MAGIC
    header[64:72] = (size if size is not None else len(chunks) * CHUNK).to_bytes(8, "little")
    header[72:80] = CHUNK.to_bytes(8, "little")
    return bytes(header) + b"".join(chunks)


def _data(i: int) -> bytes:
    return hashlib.sha256(f"chunk {i}".encode()).digest()


def test_a_disk_a_quarter_full_has_its_data_where_the_index_says():
    # 400 chunks: the first 100 hold data, the rest is empty
    disk = est.disk_profile(_index([_data(i) for i in range(100)] + [ZERO] * 300))
    assert (disk["size"], disk["data"], disk["zero"]) == (400 * CHUNK, 100 * CHUNK, "plain")
    assert len(disk["marks"]) == 256 and disk["marks"][-1] == 100 * CHUNK
    assert est.data_at(disk, 50 * CHUNK) == 50 * CHUNK  # half way through the data
    assert est.data_at(disk, 100 * CHUNK) == 100 * CHUNK
    assert est.data_at(disk, 399 * CHUNK) == 100 * CHUNK  # the empty rest adds nothing


def test_in_an_encrypted_backup_the_most_repeated_digest_is_the_empty_chunk():
    keyed_zero = hashlib.sha256(b"keyed zero").digest()
    disk = est.disk_profile(_index([_data(1), keyed_zero, keyed_zero, _data(2), keyed_zero, _data(3)]))
    assert (disk["data"], disk["zero"]) == (3 * CHUNK, "most frequent")
    assert disk["marks"] == [CHUNK, CHUNK, CHUNK, 2 * CHUNK, 2 * CHUNK, 3 * CHUNK]
    # no digest twice: nothing is taken for empty
    full = est.disk_profile(_index([_data(i) for i in range(5)]))
    assert (full["data"], full["zero"]) == (5 * CHUNK, "none")


def test_a_file_that_is_no_fixed_index_or_does_not_add_up_gives_no_profile():
    good = _index([ZERO] * 4)
    assert est.disk_profile(good[:100]) is None
    assert est.disk_profile(b"x" * 8 + good[8:]) is None
    assert est.disk_profile(_index([ZERO] * 4, size=9 * CHUNK)) is None  # size and chunk count disagree
    assert est.disk_profile(good + b"\0") is None


def test_work_done_counts_data_over_all_disks():
    profile = {
        "scsi0": est.disk_profile(_index([_data(i) for i in range(30)] + [ZERO] * 70)),
        "scsi1": est.disk_profile(_index([ZERO] * 50 + [_data(i) for i in range(100, 170)])),
    }
    assert est.data_total(profile) == 100 * CHUNK
    assert est.work_done(profile, set(), "scsi0", 15 * CHUNK) == 0.15
    # at 28 % of the first disk nearly all of its data is done; the empty 70 % adds nothing
    assert est.work_done(profile, set(), "scsi0", 99 * CHUNK) == 0.30
    assert est.work_done(profile, {"scsi0"}, "scsi1", 50 * CHUNK) == 0.30
    assert est.work_done(profile, {"scsi0"}, "scsi1", 85 * CHUNK) == 0.65
    assert est.work_done({"scsi0": {"size": CHUNK, "data": 0, "marks": [0]}}, set(), "scsi0", 0) is None


def test_the_restores_zero_count_confirms_or_refutes_the_profile():
    disk = est.disk_profile(_index([_data(i) for i in range(100)] + [ZERO] * 300))
    assert est.zeroes_agree(disk, 200 * CHUNK, 100 * CHUNK)
    assert not est.zeroes_agree(disk, 200 * CHUNK, 0)  # the restore skipped nothing: not this disk's profile


def test_fetch_profile_reads_each_disk_index_of_the_snapshot(monkeypatch):
    when = datetime(2026, 12, 20, 1, 0, 5, tzinfo=UTC)
    calls = []

    def payload(conn, path, **kw):
        calls.append((path, kw["query"]))
        return {
            "data": [
                {
                    "backup-type": "vm",
                    "backup-id": "102",
                    "backup-time": int((when - timedelta(days=1)).timestamp()),
                    "files": [],
                },
                {
                    "backup-type": "vm",
                    "backup-id": "102",
                    "backup-time": int(when.timestamp()),
                    "files": [
                        {"filename": "qemu-server.conf.blob"},
                        {"filename": "drive-scsi0.img.fidx"},
                        {"filename": "index.json.blob"},
                    ],
                },
            ]
        }

    def download(conn, path, **kw):
        calls.append((path, kw["query"]))
        return _index([_data(1), ZERO, ZERO, ZERO])

    monkeypatch.setattr(est, "_pbs_get_payload", payload)
    monkeypatch.setattr(est, "_pbs_get_bytes", download)
    profile = est.fetch_profile({}, "store1", "prod", "pbs1:backup/vm/102/2026-12-20T01:00:05Z")
    assert list(profile) == ["scsi0"] and profile["scsi0"]["data"] == CHUNK
    assert calls[0] == (
        "/api2/json/admin/datastore/store1/snapshots",
        {"backup-type": "vm", "backup-id": "102", "ns": "prod"},
    )
    assert calls[1][1]["file-name"] == "drive-scsi0.img.fidx" and calls[1][1]["backup-time"] == str(
        int(when.timestamp())
    )
    # a container has no disk image to profile
    assert est.fetch_profile({}, "store1", "", "pbs1:backup/ct/200/2026-12-20T01:00:05Z") is None


def test_the_finish_time_counts_from_the_start_of_the_copy():
    from app.web.common import restore_eta_text

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    run = {
        "phase": "restoring",
        "percent": 50,
        "started_at": now - timedelta(minutes=40),  # 30 minutes went into the helper
        "phase_marks": [["helper", "2026-12-20T11:20:00+00:00"], ["restoring", "2026-12-20T11:50:00+00:00"]],
    }
    assert "13:10" in restore_eta_text(run, now)  # 10 minutes for half: 10 more (UTC+1)
    assert "13:40" in restore_eta_text(run | {"phase_marks": None}, now)  # no mark: from the run's start


def test_the_progress_line_tells_the_data_restored_of_the_data_in_use():
    from app.web.common import restore_used_text

    profile = {"scsi0": {"data": 40 * 1024**3}, "scsi1": {"data": 0}}
    copying = restore_used_text({"data_profile": profile, "phase": "restoring", "percent": 96})
    assert copying.startswith("38") and "40" in copying  # 96 % of 40 GB, not the 48 GB position on the disk
    done = restore_used_text({"data_profile": profile, "phase": "booting", "percent": 99})
    assert done.count("40") == 2
    assert restore_used_text({"data_profile": None}) == ""
