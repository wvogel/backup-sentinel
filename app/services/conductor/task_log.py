"""The task log of an own task: its excerpt when it ends failed, the whole log on request. Read-only (GETs).

- `pbs_excerpt(conn, upid)`: when an own PBS task (verify, GC, pull) ended failed or with warnings, the excerpt
  of its log (`task_log_excerpt.excerpt`) - one read of the last READ_LINES lines (one GET for the line count, one
  for the window), SHORT_TIMEOUT, no retries. Any failure: None, logged at INFO; it never fails the settle.
- `verify_data(conn, upid)`: what a verify read per archive of its first snapshot, from its log.
- `full_log(row)`: the end of an own task's log (at most FULL_LINES lines), read live through the connection
  recorded with it (a PBS task: `pbs_connection_id`; an own backup: its cluster) - never a UPID or host from the
  client. {"lines", "truncated", "first"} or {"error": "gone"} when the PBS/PVE does not have it any more or does
  not answer.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app import db
from app.services import pve_tasks, task_log_excerpt
from app.services.pbs import task_log_window
from app.services.pbs import verify_data as _parse_verify_data
from app.services.pbs import verify_result as _parse_verify_result

logger = logging.getLogger(__name__)

READ_LINES = 2000  # read for an excerpt: a verify of one group logs far fewer
FULL_LINES = 2000  # "Ganzes Log": the last this many lines
SHORT_TIMEOUT = 5.0


def pbs_excerpt(conn: Mapping[str, Any], upid: str) -> str | None:
    try:
        texts, _first, _finished = task_log_window(dict(conn), upid, before=None, lines=READ_LINES,
                                                   timeout=SHORT_TIMEOUT)  # fmt: skip
    except Exception as exc:
        logger.info("Conductor: log of own task %s unreadable (%s); no excerpt kept", upid, exc)
        return None
    return task_log_excerpt.excerpt(texts) or None


def verify_end(conn: Mapping[str, Any], upid: str) -> tuple[dict[str, int], dict[str, Any]] | None:
    """(`pbs.verify_data`, `pbs.verify_result`) of an ended verify from one read of its log, short timeout.
    None when the log is unreadable or longer than the window (its start is then not in it)."""
    try:
        texts, first, _finished = task_log_window(dict(conn), upid, before=None, lines=READ_LINES,
                                                  timeout=SHORT_TIMEOUT)  # fmt: skip
    except Exception as exc:
        logger.info("Conductor: log of verify %s unreadable (%s); what it read is not kept", upid, exc)
        return None
    return (_parse_verify_data(texts), _parse_verify_result(texts)) if first == 0 else None


def verify_data(conn: Mapping[str, Any], upid: str) -> dict[str, int] | None:
    """What a verify read per archive of its first snapshot (`pbs.verify_data`), from its log. One read, short
    timeout. None when the log is unreadable or longer than the window (its start, with the first snapshot,
    is then not in it); {} when it names no archive."""
    try:
        texts, first, _finished = task_log_window(dict(conn), upid, before=None, lines=READ_LINES,
                                                  timeout=SHORT_TIMEOUT)  # fmt: skip
    except Exception as exc:
        logger.info("Conductor: log of verify %s unreadable (%s); the data it read is not kept", upid, exc)
        return None
    return _parse_verify_data(texts) if first == 0 else None


def _pbs_connection(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for conn in db.list_pbs_connections():
        if conn["id"] == row.get("pbs_connection_id") and conn.get("api_token_id") and conn.get("api_token_secret"):
            return conn
    return None


def full_log(row: Mapping[str, Any]) -> dict[str, Any]:
    """The end of an own task's log, read live (see the module docstring)."""
    upid = str(row.get("upid") or "")
    if not upid:
        return {"error": "gone"}
    try:
        if row["kind"] == "backup":  # stage 3: an own backup's log is PVE's
            cluster = next((c for c in db.list_clusters() if c["id"] == row.get("cluster_id")), None)
            if cluster is None:
                return {"error": "gone"}
            node = row.get("node") or pve_tasks.upid_node(upid) or ""
            lines, first = pve_tasks.task_log_tail(cluster, node, upid, FULL_LINES)
        else:
            conn = _pbs_connection(row)
            if conn is None:
                return {"error": "gone"}
            lines, first, _finished = task_log_window(dict(conn), upid, before=None, lines=FULL_LINES)
    except Exception as exc:
        logger.info("Conductor: log of own task %s unreadable (%s)", upid, exc)
        return {"error": "gone"}
    if not lines:
        return {"error": "gone"}
    return {"lines": lines, "truncated": first > 0, "first": first}
