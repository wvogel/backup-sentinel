"""PVE backup jobs as the scheduler sees them: which guests each one covers."""

from __future__ import annotations

from typing import Any

from app.services.proxmox import _parse_vmid_set, expand_job_vmids

_OFF = {"0", "false", "False"}


def normalise_pve_jobs(jobs: list[dict[str, Any]], vms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per PVE backup job: {"kind": "backup", "job_id", "storage",
    "schedule", "enabled", "comment", "node" ("" = all nodes), "vmids" (sorted,
    after all/exclude/pool expansion, only guests that exist), "raw"}.

    A job selects guests by `pool`, else by `vmid` (list/ranges), else all
    guests; `exclude` is taken off and `node` limits it to that node."""
    all_vmids = {vm["vmid"] for vm in vms}
    result = []
    for job in jobs:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if job.get("pool"):
            vmids = {vm["vmid"] for vm in vms if vm.get("pool") == job["pool"]}
        else:
            vmids = expand_job_vmids(str(job.get("vmid") or ""), all_vmids)
        if job.get("exclude"):
            vmids -= _parse_vmid_set(str(job["exclude"]))
        node = str(job.get("node") or "")
        if node:
            vmids &= {vm["vmid"] for vm in vms if vm.get("node_name") == node}
        result.append(
            {
                "kind": "backup",
                "job_id": str(job["id"]),
                "storage": str(job.get("storage") or ""),
                "schedule": str(job.get("schedule") or ""),
                "enabled": str(job.get("enabled", 1)) not in _OFF,
                "comment": str(job.get("comment") or ""),
                "node": node,
                "vmids": sorted(vmids & all_vmids),
                "raw": job,
            }
        )
    return result
