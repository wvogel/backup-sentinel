"""The running restore's disk bar names the storage a disk is restored to, not the production one."""

from app.web.common import restore_target_disks, templates

DISKS = [
    {"dev": "scsi0", "storage": "prod-ssd", "size_bytes": 32 * 1024**3},
    {"dev": "scsi1", "storage": "prod-hdd", "size_bytes": 64 * 1024**3},
]


def test_each_disk_shows_the_runs_target_storage():
    shown = restore_target_disks({"disks": DISKS, "target_storages": ["restore-test"]})
    assert [d["storage"] for d in shown] == ["restore-test", "restore-test"]
    assert [d["dev"] for d in shown] == ["scsi0", "scsi1"] and shown[1]["size_bytes"] == 64 * 1024**3
    assert DISKS[0]["storage"] == "prod-ssd"  # the guest's own list is left alone


def test_a_spread_guest_shows_each_disks_own_target():
    run = {"disks": DISKS, "target_storages": ["fast", "big"], "disk_targets": {"scsi1": "big"}}
    assert [d["storage"] for d in restore_target_disks(run)] == ["fast", "big"]


def test_without_a_known_target_no_storage_is_named():
    shown = restore_target_disks({"disks": DISKS, "target_storages": []})
    assert [d["storage"] for d in shown] == ["", ""]
    bar = templates.env.get_template("_volume_bar.html").module.bar(shown, legend=True)
    assert "prod-ssd" not in str(bar) and "()" not in str(bar)
    named = templates.env.get_template("_volume_bar.html").module.bar(
        restore_target_disks({"disks": DISKS, "target_storages": ["restore-test"]}), legend=True
    )
    assert str(named).count("restore-test</span>") == 1  # one legend entry
