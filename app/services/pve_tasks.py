"""Read helpers for the conductor's backups on Proxmox VE (stage 3). GET requests only.

Each takes the cluster row (`api_url`, `api_user`, `token_id`, `token_secret`), asks once (`retries=0`: the
executor re-checks right before a start and must not wait through retries) with a short timeout, and raises
`APIError` when PVE cannot be asked. Shapes: docs/conductor-pve-api.md, section "Stage 3".
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib import parse

from app.services.api_client import APIError, api_get, api_get_payload
from app.services.proxmox import build_token_header

TIMEOUT = 8.0
_API = "/api2/json"
# UPID:<node>:<pid>:<pstart>:<start>:<type>:<id>:<user>: (the id may be empty: a scheduled job's run)
_UPID = re.compile(r"UPID:([^:]+):([0-9A-Fa-f]{8}):([0-9A-Fa-f]{8,9}):([0-9A-Fa-f]{8}):([^:]+):([^:]*):([^:]+):")


def _base(cluster: Mapping[str, Any]) -> str:
    return str(cluster["api_url"]).rstrip("/")


def _auth(cluster: Mapping[str, Any]) -> str:
    return build_token_header(str(cluster["api_user"]), str(cluster["token_id"]), str(cluster["token_secret"]))


def _get(cluster: Mapping[str, Any], path: str, query: dict[str, str] | None = None, timeout: float = TIMEOUT) -> Any:
    return api_get(_base(cluster), _API + path, _auth(cluster), query=query, timeout=timeout, label="PVE", retries=0)


def _node(node: str) -> str:
    return parse.quote(str(node), safe="")


def node_tasks(
    cluster: Mapping[str, Any],
    node: str,
    *,
    running: bool,
    typefilter: str = "vzdump",
    vmid: int | None = None,
    since: datetime | None = None,
    timeout: float = TIMEOUT,
) -> list[dict[str, Any]]:
    """The node's tasks of `typefilter`: running ones (`source=active`) or finished ones (`source=archive`)."""
    query = {"source": "active" if running else "archive", "typefilter": typefilter, "limit": "500"}
    if vmid is not None:
        query["vmid"] = str(int(vmid))
    if since is not None:
        query["since"] = str(int(since.timestamp()))
    rows = _get(cluster, f"/nodes/{_node(node)}/tasks", query, timeout)
    if not isinstance(rows, list):
        raise APIError(f"PVE answered the task list of {node} with something that is no list")
    return [dict(r) for r in rows if isinstance(r, dict)]


def task_status(cluster: Mapping[str, Any], node: str, upid: str, timeout: float = TIMEOUT) -> dict[str, Any]:
    """`{status: running|stopped, exitstatus (when stopped), id, type, node, user, starttime, ...}`."""
    data = _get(cluster, f"/nodes/{_node(node)}/tasks/{parse.quote(upid, safe='')}/status", None, timeout)
    if not isinstance(data, dict) or data.get("status") not in ("running", "stopped"):
        raise APIError(f"PVE answered the status of {upid} with something unexpected")
    return dict(data)


def task_log(cluster: Mapping[str, Any], node: str, upid: str, timeout: float = TIMEOUT) -> list[str]:
    """The task's log lines (`[{n, t}]` seen live), at most 500."""
    rows = _get(cluster, f"/nodes/{_node(node)}/tasks/{parse.quote(upid, safe='')}/log", {"limit": "500"}, timeout)
    if not isinstance(rows, list):
        raise APIError(f"PVE answered the log of {upid} with something that is no list")
    return [str(r.get("t") or "") for r in rows if isinstance(r, dict)]


def task_log_tail(
    cluster: Mapping[str, Any], node: str, upid: str, lines: int, timeout: float = TIMEOUT
) -> tuple[list[str], int]:
    """(the last `lines` log lines of a task, the index of the first of them). PVE answers the line count as
    `total` next to `data`; without it the first `lines` lines are read (index 0)."""
    path = f"{_API}/nodes/{_node(node)}/tasks/{parse.quote(upid, safe='')}/log"

    def page(start: int, limit: int) -> dict[str, Any]:
        query = {"start": str(start), "limit": str(limit)}
        return api_get_payload(
            _base(cluster), path, _auth(cluster), query=query, timeout=timeout, label="PVE", retries=0
        )

    head = page(0, 1)
    total = head.get("total")
    start = max(0, total - lines) if isinstance(total, int) else 0
    rows = page(start, lines).get("data")
    if not isinstance(rows, list):
        raise APIError(f"PVE answered the log of {upid} with something that is no list")
    return [str(r.get("t") or "") for r in rows if isinstance(r, dict)], start


def failure_reason(lines: list[str]) -> str:
    """The reason of a guest's failure in a vzdump log (`ERROR: Backup of VM <id> failed - <reason>`, seen live)."""
    for line in lines:
        found = re.search(r"ERROR: Backup of VM \d+ failed - (.+)", line)
        if found:
            return found.group(1).strip()
    return ""


def vm_resources(cluster: Mapping[str, Any], timeout: float = TIMEOUT) -> dict[int, dict[str, Any]]:
    """vmid -> the guest's row of `/cluster/resources?type=vm` (`node`, `type`, `template` 1 or absent,
    `lock` only while set, `status`, `name`)."""
    rows = _get(cluster, "/cluster/resources", {"type": "vm"}, timeout)
    if not isinstance(rows, list):
        raise APIError("PVE answered /cluster/resources with something that is no list")
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and str(row.get("vmid", "")).isdigit():
            out[int(row["vmid"])] = dict(row)
    return out


def node_timezone(cluster: Mapping[str, Any], node: str, timeout: float = TIMEOUT) -> str | None:
    data = _get(cluster, f"/nodes/{_node(node)}/time", None, timeout)
    zone = data.get("timezone") if isinstance(data, dict) else None
    return str(zone) if zone else None


def pve_version(cluster: Mapping[str, Any], timeout: float = TIMEOUT) -> tuple[int, int] | None:
    """(major, minor) of the PVE answering, None when its answer cannot be read as a version."""
    data = _get(cluster, "/version", None, timeout)
    text = str(data.get("version") or "") if isinstance(data, dict) else ""
    found = re.match(r"(\d+)\.(\d+)", text)
    return (int(found.group(1)), int(found.group(2))) if found else None


def schedule_events(
    cluster: Mapping[str, Any], schedule: str, start: datetime, iterations: int = 3, timeout: float = TIMEOUT
) -> list[datetime]:
    """The next `iterations` events of a calendar text after `start`, as PVE computes them (UTC)."""
    query = {"schedule": schedule, "starttime": str(int(start.timestamp())), "iterations": str(int(iterations))}
    rows = _get(cluster, "/cluster/jobs/schedule-analyze", query, timeout)
    if not isinstance(rows, list):
        raise APIError("PVE answered schedule-analyze with something that is no list")
    return [datetime.fromtimestamp(int(r["timestamp"]), UTC) for r in rows if isinstance(r, dict) and "timestamp" in r]


def backup_jobs(cluster: Mapping[str, Any], timeout: float = TIMEOUT) -> list[dict[str, Any]]:
    """The cluster's backup jobs as PVE lists them (`GET /cluster/backup`)."""
    rows = _get(cluster, "/cluster/backup", None, timeout)
    if not isinstance(rows, list):
        raise APIError("PVE answered /cluster/backup with something that is no list")
    return [dict(r) for r in rows if isinstance(r, dict)]


def _upid(upid: str | None) -> re.Match[str] | None:
    return _UPID.fullmatch(upid) if isinstance(upid, str) else None


def upid_user(upid: str | None) -> str | None:
    """The user of a PVE UPID (field 7: `user@realm` or `user@realm!token`)."""
    found = _upid(upid)
    return found.group(7) if found else None


def upid_node(upid: str | None) -> str | None:
    found = _upid(upid)
    return found.group(1) if found else None


def upid_type(upid: str | None) -> str | None:
    found = _upid(upid)
    return found.group(5) if found else None


def upid_id(upid: str | None) -> str | None:
    """The task's id: a VMID for a single guest, "" for a job's run."""
    found = _upid(upid)
    return found.group(6) if found else None


def upid_started(upid: str | None) -> datetime | None:
    found = _upid(upid)
    return datetime.fromtimestamp(int(found.group(4), 16), UTC) if found else None
