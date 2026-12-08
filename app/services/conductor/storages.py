"""Which storages of the cluster can hold a fleecing image (pure: no DB, no network)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def usable_on(storage: Mapping[str, Any], node: str | None) -> bool:
    """Whether the storage is reachable from `node` (no restriction = every node;
    no node given = the storage is seen as a cluster-wide choice)."""
    nodes = storage.get("nodes") or []
    return not nodes or node is None or node in nodes


def labels(storages: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """{storage id: "id | pool"} for the storages whose id stands for a pool of another name
    (`backing`, app.services.proxmox.storage_backing); the others are shown by their id alone."""
    return {
        s["storage_id"]: f"{s['storage_id']} | {s['backing']}"
        for s in storages
        if s.get("backing") and s["backing"] != s["storage_id"]
    }


def fleecing_candidates(storages: Iterable[Mapping[str, Any]], node: str | None = None) -> list[str]:
    """Names of the enabled non-PBS storages that hold guest images, sorted;
    with `node`, only those usable on that node."""
    return sorted(
        s["storage_id"]
        for s in storages
        if "images" in (s.get("content") or [])
        and s.get("type") != "pbs"
        and not s.get("disabled")
        and usable_on(s, node)
    )
