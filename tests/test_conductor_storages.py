"""The cluster's storages and which of them can hold a fleecing image (pure)."""

from app.services import proxmox
from app.services.conductor.storages import fleecing_candidates, usable_on

CONFIG = [
    {"storage": "local-zfs", "type": "zfspool", "content": "images,rootdir"},
    {"storage": "ceph-vm", "type": "rbd", "content": "images", "shared": 1},
    {"storage": "nfs-fleece", "type": "nfs", "content": "images,iso", "nodes": "pve1,pve2"},
    {"storage": "local", "type": "dir", "content": "iso,backup,vztmpl"},
    {"storage": "pbs-a", "type": "pbs", "content": "backup", "datastore": "store-a"},
    {"storage": "pbs-images", "type": "pbs", "content": "images,backup"},
    {"storage": "old-nfs", "type": "nfs", "content": "images", "disable": 1},
    {"type": "dir", "content": "images"},
]


def rows():
    return proxmox.pve_storages(CONFIG)


def test_pve_storages_keeps_every_storage_with_its_facts():
    by_id = {s["storage_id"]: s for s in rows()}
    assert set(by_id) == {"local-zfs", "ceph-vm", "nfs-fleece", "local", "pbs-a", "pbs-images", "old-nfs"}
    assert by_id["local-zfs"] == {
        "storage_id": "local-zfs", "type": "zfspool", "content": ["images", "rootdir"], "nodes": [],
        "shared": False, "disabled": False, "prune_backups": "", "preallocation": "",
    }  # fmt: skip
    assert by_id["ceph-vm"]["shared"] is True
    assert by_id["nfs-fleece"]["nodes"] == ["pve1", "pve2"]
    assert by_id["old-nfs"]["disabled"] is True


def test_pve_storages_survives_odd_values():
    odd = [{"storage": "x", "type": None, "content": None, "nodes": " , a ,", "shared": "yes"}, "junk", None]
    assert proxmox.pve_storages(odd) == [
        {
            "storage_id": "x",
            "type": "",
            "content": [],
            "nodes": ["a"],
            "shared": False,
            "disabled": False,
            "prune_backups": "",
            "preallocation": "",
        }
    ]


def test_candidates_hold_images_and_are_no_pbs_and_not_disabled():
    assert fleecing_candidates(rows()) == ["ceph-vm", "local-zfs", "nfs-fleece"]


def test_candidates_for_a_node_respect_the_node_restriction():
    assert fleecing_candidates(rows(), "pve1") == ["ceph-vm", "local-zfs", "nfs-fleece"]
    assert fleecing_candidates(rows(), "pve3") == ["ceph-vm", "local-zfs"]


def test_usable_on_means_no_restriction_or_the_node_is_listed():
    assert usable_on({"nodes": []}, "pve9")
    assert usable_on({"nodes": ["pve1"]}, "pve1")
    assert not usable_on({"nodes": ["pve1"]}, "pve2")
    assert usable_on({"nodes": ["pve1"]}, None)
