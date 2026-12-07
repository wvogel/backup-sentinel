"""One replication line per route in the cluster diagram (pure).

The stored PBS sync jobs (`pbs_sync_jobs`) include Backup Sentinel's own: the schedule-less pull slot jobs
(`bs-pull-…`) and the route's emergency sync job (`bs-esync-…`). They are not replications of their own: they
copy what the route copies. So the diagram's job list is reduced to one line per place (offsite PBS, store,
namespace, remote, remote store, remote namespace, direction):

- a job is Backup Sentinel's own by its id prefix AND its comment mark (`own`, set when the job list is read,
  `pbs._own_sync_job`), or - for a row stored before that flag existed - by its id prefix AND Backup Sentinel's own
  record of exactly that job on that PBS (a pull slot or the route's emergency sync job). An id alone never;
- an own job never gets a line of its own beside a foreign (taken-over) job of the same place; a place with
  own jobs only keeps ONE line (a pull slot job first, else the emergency job);
- the line of a route Backup Sentinel pulls (mode active) shows the LATEST of the job's last run and Backup Sentinel's own
  last successful pull on that route (from the own-task table); an own pull that failed after both is shown
  failed with its time; an own pull still open shows the line running. `sentinel` marks such a line (its
  tooltip names the route only: Backup Sentinel pulling is the norm);
- the line of a route Backup Sentinel knows but does not pull (mode dry run or off) carries `not_sentinel` = that mode
  (the exception: the tooltip says "Nicht von Backup Sentinel gezogen (Dry-Run)" / "(aus)").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.services.conductor import offsite_ids

Place = tuple[Any, ...]


def _place(job: Mapping[str, Any]) -> Place:
    return (
        job["pbs_id"],
        job["store"],
        job.get("ns") or "",
        job.get("remote_name") or "",
        job.get("remote_store") or "",
        job.get("remote_ns") or "",
        job.get("direction") or "pull",
    )


def _coarse(job: Mapping[str, Any]) -> Place:
    """The place without its namespaces (PBS, datastore, remote, remote datastore, direction)."""
    return (
        job["pbs_id"],
        job["store"],
        job.get("remote_name") or "",
        job.get("remote_store") or "",
        job.get("direction") or "pull",
    )


def is_own(job: Mapping[str, Any], hosts: Mapping[int, str], recorded: set[tuple[str, str]]) -> bool:
    job_id = str(job.get("job_id") or "")
    if not (offsite_ids.is_own_pull_job(job_id) or offsite_ids.is_emergency_sync_job(job_id)):
        return False
    return bool(job.get("own")) or (hosts.get(job["pbs_id"], ""), job_id) in recorded


def _route_of(job: Mapping[str, Any], hosts: Mapping[int, str], routes: Iterable[Mapping[str, Any]]) -> Any:
    if (job.get("direction") or "pull") != "pull":
        return None
    here = hosts.get(job["pbs_id"])
    for r in routes:
        if (
            (r["dst_host"], r["dst_store"], r.get("dst_ns") or "") == (here, job["store"], job.get("ns") or "")
            and (r.get("remote_name") or "") == (job.get("remote_name") or "")
            and (r["src_store"], r.get("src_ns") or "") == (job.get("remote_store") or "", job.get("remote_ns") or "")
        ):
            return r
    return None


def _latest(*moments: datetime | None) -> datetime | None:
    present = [m for m in moments if m is not None]
    return max(present) if present else None


def _overlay(line: dict[str, Any], pulls: Mapping[str, Any]) -> None:
    ok, failed = pulls.get("last_ok"), pulls.get("last_failed")
    job_at = line.get("last_run_at")
    if ok is not None and (job_at is None or ok > job_at):
        line["last_run_at"], line["last_run_state"] = ok, "OK"
    newest = _latest(line.get("last_run_at"), ok)
    if failed is not None and (newest is None or failed > newest):
        line["last_run_at"], line["last_run_state"] = failed, "error"
    if pulls.get("open_since") is not None and not line.get("running_since"):
        line["running_since"] = pulls["open_since"]
        line["running_upid"] = pulls.get("open_upid") or line.get("running_upid")


def one_line_per_route(
    jobs: Iterable[Mapping[str, Any]],
    hosts: Mapping[int, str],
    recorded: set[tuple[str, str]],
    routes: Iterable[Mapping[str, Any]],
    pulls: Mapping[int, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The stored sync jobs as the diagram draws them (see the module docstring). `hosts`: PBS connection id ->
    PBS host; `recorded`: (PBS host, job id) of Backup Sentinel's pull slots and open emergency sync jobs; `routes`:
    `conductor_route` rows; `pulls`: route id -> {"last_ok", "last_failed", "open_since", "open_upid"}."""
    rows = [dict(j) for j in jobs]
    routes = list(routes)
    own = [j for j in rows if is_own(j, hosts, recorded)]
    out = [j for j in rows if not is_own(j, hosts, recorded)]
    # An own job is compared by where it copies from and to WITHOUT the namespaces: an idle pull slot job
    # carries none (they are set per pull), so by the full place it never met the taken-over job of its route
    # and drew a "never" line of its own (seen live, v4.0.0).
    taken = {_coarse(j) for j in out}
    keep: dict[Place, dict[str, Any]] = {}
    for j in sorted(own, key=lambda j: (not offsite_ids.is_own_pull_job(j["job_id"]), j["job_id"])):
        if _coarse(j) not in taken:
            keep.setdefault(_coarse(j), j)
    out += list(keep.values())
    for line in out:
        route = _route_of(line, hosts, routes)
        if route is None:
            continue
        if route.get("mode") != "active":  # the exception: a route Backup Sentinel knows but does not pull
            line["not_sentinel"] = route.get("mode") or "off"
            continue
        line["sentinel"] = True
        _overlay(line, pulls.get(route["id"], {}))
    return sorted(out, key=lambda j: (j["pbs_id"], j["job_id"]))
