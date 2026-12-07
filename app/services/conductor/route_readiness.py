"""The checklist of an offsite route before it is switched to `active` (stage 4), and its drift guard once
it is. Reads only (GET); the takeover (`route_takeover`) refuses while a row is ✗ or ? (a confirmable ✗ only
with the admin's explicit confirmation, D7).

Rows (keys): `route_pbs` (the pulling PBS reachable, PBS ≥ MIN_PULL_PBS, may list all tasks), `route_rights`
(the token of `executor.connection_for`: Datastore.Backup + Modify + Audit on the offsite datastore/namespace,
Remote.Read on `/remote/<remote>/<source store>`), `route_owner` (per offsite group its owner; ✗ when a pull
would fail PBS's exact owner check), `route_remote`, `route_source`, `route_dry_run` (in Dry-Run, no minimum time), `route_jobs`
(✗ on a job that overlaps the route; lists the exact ones that lose their schedule), `route_coverage` (✗
confirmable when Backup Sentinel would copy less than today), `route_protection` (info), and for an active route
`route_drift`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.i18n import t
from app.services.conductor import emergency_sync, engine, executor, guest_names, offsite_ids, readiness
from app.services.conductor.model import Copy, Guest
from app.services.conductor.readiness import Check
from app.services.conductor.settings import MARK
from app.services.pbs import fetch_sync_job_configs, may_list_all_tasks

logger = logging.getLogger(__name__)

MIN_PULL_PBS = (4, 1)  # D3: verified-only/encrypted-only before transfer-last (LF 1: 4.2 seen live)
ROOT_OWNER = "root@pam"
KEYS = (
    "route_pbs", "route_rights", "route_owner", "route_remote", "route_source", "route_dry_run", "route_jobs",
    "route_coverage", "route_protection", "route_drift",
)  # fmt: skip
UNCOVERED_WHY = ("no_guest", "cluster_off", "offsite_elsewhere", "unencrypted")
_DATASTORE_RIGHTS = ("Datastore.Backup", "Datastore.Modify", "Datastore.Audit")


# --- pure parts ---


def _own(job: Mapping[str, Any]) -> bool:
    return str(job.get("comment") or "").startswith(MARK) and str(job.get("id") or "").startswith("bs-")


def _push(job: Mapping[str, Any]) -> bool:
    return str(job.get("sync-direction") or "pull") == "push"


def _host_of(job: Mapping[str, Any], hosts: Mapping[int, str]) -> str:
    return str(job.get("host") or hosts.get(job.get("pbs_id"), ""))


def _ns_meet(a: str, b: str) -> bool:
    """Two namespace ranges meet: one lies in or below the other."""
    return a == b or a == "" or b == "" or a.startswith(b + "/") or b.startswith(a + "/")


def exact_for(route: Mapping[str, Any], job: Mapping[str, Any], host: str) -> bool:
    return (
        not _own(job)
        and not _push(job)
        and host == route["dst_host"]
        and str(job.get("store") or "") == route["dst_store"]
        and str(job.get("ns") or "") == (route["dst_ns"] or "")
        and str(job.get("remote") or "") == (route["remote_name"] or "")
        and str(job.get("remote-store") or "") == route["src_store"]
        and str(job.get("remote-ns") or "") == (route["src_ns"] or "")
    )


def matching_jobs(
    route: Mapping[str, Any], jobs: Iterable[Mapping[str, Any]], hosts: Mapping[int, str]
) -> tuple[list[dict], list[dict]]:
    """(exact, overlapping) sync jobs of a route. Exact: pull jobs on the offsite PBS with the route's store, ns,
    remote, remote-store and remote-ns. Overlapping: other pull jobs into the same store whose namespace range
    meets the route's, and push jobs on the source PBS towards the offsite store. Backup Sentinel's own jobs are
    neither. Each job dict carries `host` (or `pbs_id`, resolved through `hosts`)."""
    exact, overlapping = [], []
    for job in jobs:
        if _own(job):
            continue
        host = _host_of(job, hosts)
        if exact_for(route, job, host):
            exact.append(dict(job))
        elif (
            not _push(job)
            and host == route["dst_host"]
            and str(job.get("store") or "") == route["dst_store"]
            and _ns_meet(str(job.get("ns") or ""), route["dst_ns"] or "")
        ) or (_push(job) and host == route["src_host"] and str(job.get("remote-store") or "") == route["dst_store"]):
            overlapping.append(dict(job))
    return exact, overlapping


def apply_filters(filters: Iterable[str] | None, group: str) -> bool:
    """PBS's `apply_filters` (pbs-api-types): no include filter = every group; an `exclude:` always wins."""
    rules = [str(f) for f in (filters or [])]
    if not rules:
        return True
    btype = group.split("/", 1)[0]

    def hit(rule: str) -> bool:
        kind, _, value = rule.partition(":")
        if kind == "type":
            return value == btype
        if kind == "group":
            return value == group
        if kind == "regex":
            try:
                return re.search(value, group) is not None
            except re.error:
                return False
        return False

    includes = [r for r in rules if not r.startswith("exclude:")]
    excludes = [r.removeprefix("exclude:") for r in rules if r.startswith("exclude:")]
    if any(hit(r) for r in excludes):
        return False
    return not includes or any(hit(r) for r in includes)


def _group_name(item: str | Mapping[str, Any], default_ns: str) -> tuple[str, str, bool | None]:
    """(namespace, group, newest snapshot encrypted) of a source group (a string: in the route's namespace)."""
    if isinstance(item, Mapping):
        return str(item.get("ns", default_ns) or ""), str(item["group"]), item.get("encrypted")
    return default_ns, str(item), None


def _under(ns: str, parent: str) -> bool:
    return parent == "" or ns == parent or ns.startswith(parent + "/")


def _depth_below(ns: str, parent: str) -> int:
    rest = ns[len(parent) :].strip("/") if parent else ns
    return len(rest.split("/")) if rest else 0


def job_depth(job: Mapping[str, Any]) -> int:
    """A sync job's `max-depth`: absent = recursive (PBS's maximum namespace depth, 7)."""
    raw = job.get("max-depth")
    try:
        return 7 if raw in (None, "") else int(raw)
    except TypeError, ValueError:
        return 7


def _copies_today(job: Mapping[str, Any], ns: str, group: str) -> bool:
    """Whether today's job copies the source group `ns/group`: in or below its remote-ns down to its depth, and
    through its group filters."""
    remote_ns = str(job.get("remote-ns") or "")
    return (
        _under(ns, remote_ns)
        and _depth_below(ns, remote_ns) <= job_depth(job)
        and apply_filters(job.get("group-filter"), group)
    )


def _pulls(route: Mapping[str, Any], ns: str, group: str, guests: Iterable[Guest]) -> list[Guest]:
    src = (route["src_host"], route["src_store"])
    return [g for g in guests if g.target is not None and g.target[:2] == src and g.target[2:] == (ns, group)]


def copies_more(job: Mapping[str, Any]) -> bool:
    """Today's job copies snapshots Backup Sentinel will not: not exactly `transfer-last=1`, or without `encrypted-only`
    or `verified-only`."""
    try:
        last = int(job.get("transfer-last") or 0)
    except TypeError, ValueError:
        last = 0
    return last != 1 or not job.get("encrypted-only") or not job.get("verified-only")


def uncovered(
    route: Mapping[str, Any],
    jobs: list[dict],
    source_groups: Iterable[str | Mapping[str, Any]],
    guests: Iterable[Guest],
    copies: Iterable[Copy],
) -> list[tuple[str, str]]:
    """(group, why) of every source group today's exact jobs copy (namespaces below theirs down to their
    `max-depth`, their filters applied as PBS does) that Backup Sentinel would not pull: `no_guest`, `cluster_off` (a
    guest whose cluster is not observed), `offsite_elsewhere` (its guest's offsite route is another one, or none),
    `unencrypted` (today's job copies it without encrypted-only; Backup Sentinel pulls encrypted snapshots only). Plus
    ("*", "copies_more") when an exact job copies more snapshots than Backup Sentinel will (`copies_more`). A group in a
    sub-namespace is named `ns/group` relative to the route's source namespace."""
    guests, copies = list(guests), list(copies)
    out: list[tuple[str, str]] = []
    if any(copies_more(job) for job in jobs):
        out.append(("*", "copies_more"))
    base = route["src_ns"] or ""
    src = (route["src_host"], route["src_store"])
    for ns, group, encrypted in (_group_name(item, base) for item in source_groups):
        if not any(_copies_today(job, ns, group) for job in jobs):
            continue  # today's job does not copy it either
        label = group if ns == base else f"{ns[len(base) :].strip('/')}/{group}"
        mine = _pulls(route, ns, group, guests)
        if not mine:
            known = any(c.target[:2] == src and c.target[2:] == (ns, group) for c in copies)
            out.append((label, "cluster_off" if known else "no_guest"))
            continue
        if not any(g.route_id == route["id"] and g.offsite is not None for g in mine):
            out.append((label, "offsite_elsewhere"))
            continue
        if encrypted is False and any(not job.get("encrypted-only") for job in jobs):
            out.append((label, "unencrypted"))
    return out


def newly_pulled(route: Mapping[str, Any], jobs: list[dict], guests: Iterable[Guest]) -> list[str]:
    """Groups Backup Sentinel will pull (a guest's offsite route is this one) that today's exact jobs exclude: the
    preview shows the difference (live: jobs carry `exclude:group:vm/N`)."""
    if not jobs:
        return []
    src = (route["src_host"], route["src_store"])
    out = set()
    for g in guests:
        if g.target is None or g.target[:2] != src or g.route_id != route["id"] or g.offsite is None:
            continue
        if not _under(g.target[2], route["src_ns"] or ""):
            continue
        if not any(_copies_today(job, g.target[2], g.target[3]) for job in jobs):
            out.add(g.target[3])
    return sorted(out)


# --- the checklist ---


def _row(key: str, ok: bool | None, detail: str = "", fix: str = "", *, info: bool = False, confirm: str = "",
         raw: str = "") -> Check:  # fmt: skip
    return Check(key, ok, t(f"conductor_offsite.check.{key}"), detail, fix, raw=raw, info=info, confirm=confirm)


OBSERVATION_MAX_AGE = timedelta(minutes=10)


def _observed_at() -> datetime | None:
    last = engine.last()
    return last[0].state.now if last else None


def _observed() -> tuple[list[Guest], list[Copy]]:
    last = engine.last()
    if not last:
        return [], []
    return list(last[0].state.guests), list(last[0].state.copies)


def _groups(conn: Mapping[str, Any], store: str, ns: str) -> list[dict[str, Any]]:
    data = readiness._pbs_get(conn, f"/admin/datastore/{store}/groups", {"ns": ns} if ns else None)
    if not isinstance(data, list):
        raise ValueError("groups unreadable")
    return [r for r in data if isinstance(r, dict)]


def _namespaces(conn: Mapping[str, Any], store: str, ns: str, depth: int) -> list[str]:
    """`ns` and the namespaces below it down to `depth` levels (GET /admin/datastore/{store}/namespace)."""
    query = {"parent": ns} if ns else {}
    data = readiness._pbs_get(conn, f"/admin/datastore/{store}/namespace", query or None)
    found = {ns} | {str(r.get("ns") or "") for r in data or [] if isinstance(r, dict)}
    return sorted(n for n in found if _under(n, ns) and _depth_below(n, ns) <= depth)


def _groups_below(conn: Mapping[str, Any], store: str, ns: str, depth: int) -> list[tuple[str, dict[str, Any]]]:
    return [(n, g) for n in _namespaces(conn, store, ns, depth) for g in _groups(conn, store, n)]


def _source_groups(conn: Mapping[str, Any], route: Mapping[str, Any], depth: int) -> list[dict[str, Any]]:
    """The source namespace's groups, and those of the namespaces below it down to `depth` (today's jobs copy
    recursively without max-depth), with whether their newest finished snapshot is encrypted (from the last
    observation; None: unknown)."""
    last = engine.last()
    snaps = last[0].state.snaps if last else {}
    rows = []
    for ns, g in _groups_below(conn, route["src_store"], route["src_ns"] or "", depth):
        group = f"{g.get('backup-type')}/{g.get('backup-id')}"
        key = (route["src_host"], route["src_store"], ns, group)
        done = [s for s in snaps.get(key, ()) if s.ended is not None]
        rows.append({"ns": ns, "group": group,
                     "encrypted": max(done, key=lambda s: s.time).encrypted if done else None})  # fmt: skip
    return rows


def route_jobs_live(route: Mapping[str, Any]) -> tuple[list[dict], list[dict], list[dict]] | None:
    """(exact, overlapping, all jobs of the offsite PBS) read now; None when unreadable."""
    conn = executor.connection_for(route["dst_host"])
    if conn is None:
        return None
    jobs = [{**j, "host": route["dst_host"]} for j in fetch_sync_job_configs(dict(conn))]
    src_conn = executor.connection_for(route["src_host"])
    if src_conn is not None and route["src_host"] != route["dst_host"]:
        try:
            jobs += [{**j, "host": route["src_host"]} for j in fetch_sync_job_configs(dict(src_conn))]
        except Exception as exc:
            logger.info("Conductor: sync jobs of the source PBS %s unreadable: %s", route["src_host"], exc)
    exact, overlapping = matching_jobs(route, jobs, {})
    return exact, overlapping, jobs


def _exact_for_another_route(job: Mapping[str, Any], route_id: int) -> bool:
    """A job that is the exact job of another registered route (live: two source stores feed one namespace)."""
    return any(
        r["id"] != route_id and exact_for(r, job, str(job.get("host") or "")) for r in db.list_conductor_routes()
    )


def check_route(route_id: int, *, now: datetime | None = None) -> list[Check]:
    """The route's checklist, read now (GET only)."""
    now = now or datetime.now(UTC)
    route = db.get_conductor_route(route_id)
    if route is None:
        return [_row("route_pbs", False, t("conductor_offsite.detail.no_route"))]
    checks: list[Check] = []
    conn = executor.connection_for(route["dst_host"])
    if conn is None:
        return [_row("route_pbs", False, t("conductor_offsite.detail.no_connection", host=route["dst_host"]))]
    token = str(conn["api_token_id"])
    # route_pbs
    try:
        release = readiness._release(readiness._pbs_get(conn, "/version"))
        all_tasks = may_list_all_tasks(dict(conn))
        if release is None:
            checks.append(_row("route_pbs", None, t("conductor_offsite.detail.version_unknown")))
        elif release < MIN_PULL_PBS or not all_tasks:
            why = (t("conductor_offsite.detail.version_low", have=f"{release[0]}.{release[1]}")
                   if release < MIN_PULL_PBS else t("conductor_offsite.detail.no_task_list"))  # fmt: skip
            checks.append(_row("route_pbs", False, why))
        else:
            checks.append(_row("route_pbs", True, f"PBS {release[0]}.{release[1]}"))
    except Exception as exc:
        checks.append(_row("route_pbs", None, t("conductor_offsite.detail.unreachable"), raw=str(exc)[:200]))
    # route_rights
    ds_path = f"/datastore/{route['dst_store']}" + (f"/{route['dst_ns']}" if route["dst_ns"] else "")
    remote_path = f"/remote/{route['remote_name']}/{route['src_store']}"
    has_modify: bool | None = None
    try:
        missing = readiness._missing_rights(
            [(ds_path, _DATASTORE_RIGHTS), (remote_path, ("Remote.Read",))],
            lambda path: readiness._pbs_get(conn, "/access/permissions", {"path": path}),
        )
        has_modify = ("Datastore.Modify", ds_path) not in missing
        command = (f"pbs-bootstrap.sh --conductor {route['dst_store']} --conductor-remote"
                   f" {route['remote_name']}/{route['src_store']} --cluster-slug {token_slug(token)}")  # fmt: skip
        fix = t("conductor_offsite.fix.rights", command=command)
        checks.append(_row("route_rights", not missing, readiness._list_missing(missing) if missing else token,
                           fix if missing else ""))  # fmt: skip
    except Exception as exc:
        checks.append(_row("route_rights", None, t("conductor_offsite.detail.unreadable"), raw=str(exc)[:200]))
    # jobs (also the owner of new groups)
    live = None
    try:
        live = route_jobs_live(route)
    except Exception as exc:
        checks.append(_row("route_jobs", None, t("conductor_offsite.detail.unreadable"), raw=str(exc)[:200]))
    exact = live[0] if live else []
    taken_owner = str(exact[0].get("owner") or ROOT_OWNER) if exact else None
    remembered = [r for r in db.list_route_jobs(route_id) if r["kind"] in ("sync_job", "emergency_sync")]
    new_owner = (
        str((remembered[0].get("original") or {}).get("owner") or ROOT_OWNER) if remembered else taken_owner or token
    )
    # route_owner
    try:
        depth = max((job_depth(j) for j in exact), default=0)
        groups = list(_groups_below(conn, route["dst_store"], route["dst_ns"] or "", depth))
        owners: dict[str, int] = {}
        failing, differing = [], []
        label = guest_names.labeller()  # a group never without its guest's name
        for ns, g in groups:
            name, owner = f"{g.get('backup-type')}/{g.get('backup-id')}", g.get("owner")
            name = label((route["dst_host"], route["dst_store"], ns or "", name))
            if not isinstance(owner, str) or not owner:
                failing.append(name)
                continue
            owners[owner] = owners.get(owner, 0) + 1
            if has_modify is not True and owner != token:
                failing.append(name)
            if taken_owner is not None and owner != taken_owner:
                differing.append(f"{name} ({owner})")
        detail = t("conductor_offsite.detail.owners", owners=", ".join(f"{o} ({n})" for o, n in sorted(owners.items()))
                   or "-", new=new_owner)  # fmt: skip
        if differing:
            detail += " " + t("conductor_offsite.detail.owner_differs", groups=readiness._names(differing))
        if failing:
            detail += " " + t("conductor_offsite.detail.owner_fails", groups=readiness._names(failing))
        checks.append(_row("route_owner", None if has_modify is None and failing else not failing, detail))
    except Exception as exc:
        checks.append(_row("route_owner", None, t("conductor_offsite.detail.unreadable"), raw=str(exc)[:200]))
    # route_remote
    try:
        remotes = readiness._pbs_get(conn, "/config/remote") or []
        names = {str(r.get("name")) for r in remotes if isinstance(r, dict)}
        checks.append(_row("route_remote", route["remote_name"] in names, route["remote_name"] or "-"))
    except Exception as exc:
        checks.append(_row("route_remote", None, t("conductor_offsite.detail.unreadable"), raw=str(exc)[:200]))
    # route_source
    source_groups: list[dict[str, Any]] | None = None
    src_conn = executor.connection_for(route["src_host"])
    if src_conn is None:
        checks.append(_row("route_source", False, t("conductor_offsite.detail.no_connection", host=route["src_host"])))
    else:
        try:
            depth = max((job_depth(j) for j in exact), default=0)
            source_groups = _source_groups(src_conn, route, depth)
            checks.append(_row("route_source", True, t("conductor_offsite.detail.groups", n=len(source_groups))))
        except Exception as exc:
            checks.append(_row("route_source", None, t("conductor_offsite.detail.unreadable"), raw=str(exc)[:200]))
    # route_dry_run
    mode = route.get("mode") or "off"
    since = route.get("dry_run_since")
    if mode == "active":
        checks.append(_row("route_dry_run", True, t("conductor_offsite.mode.active")))
    elif mode != "dry_run" or since is None:
        checks.append(_row("route_dry_run", False, t("conductor_offsite.detail.not_dry_run")))
    else:
        # No time gate (operator decision 2026-11-29): looking at the Dry-Run first is advice, not a rule.
        hours = int((now - since) // timedelta(hours=1))
        checks.append(_row("route_dry_run", True, t("conductor_offsite.detail.dry_run_hours", hours=hours)))
    # route_jobs, route_coverage
    if live is not None:
        _exact, overlapping, _all = live
        blocking = [j for j in overlapping if not _exact_for_another_route(j, route_id)]
        parallel = [j for j in overlapping if j not in blocking]
        detail = t("conductor_offsite.detail.exact", jobs=", ".join(str(j["id"]) for j in exact) or "-")
        if parallel:
            detail += " " + t("conductor_offsite.detail.other_route", jobs=", ".join(str(j["id"]) for j in parallel))
        if blocking:
            detail += " " + t("conductor_offsite.detail.overlapping", jobs=", ".join(str(j["id"]) for j in blocking))
        checks.append(_row("route_jobs", not blocking, detail))
        guests, copies = _observed()
        observed_at = _observed_at()
        if observed_at is None or now - observed_at > OBSERVATION_MAX_AGE:
            # without a recent observation every group would look like one of no guest (a spurious ✗)
            checks.append(_row("route_coverage", None, t("conductor_offsite.detail.no_observation")))
        elif source_groups is None:
            checks.append(_row("route_coverage", None, t("conductor_offsite.detail.unreadable")))
        else:
            missing = uncovered(route, exact, source_groups, guests, copies)
            more = newly_pulled(route, exact, guests)
            label = guest_names.labeller()
            src, base = (route["src_host"], route["src_store"]), route["src_ns"] or ""

            def named(group: str) -> str:  # "sub/vm/100" (relative to the route's source namespace) with its guest
                sub, _, tail = group.rpartition("/")
                sub, _, kind = sub.rpartition("/")
                found = label((*src, "/".join(p for p in (base, sub) if p), f"{kind}/{tail}"))
                return f"{sub}/{found}" if sub else found

            def pulled(group: str) -> str:  # a group this route pulls: its guest by the route, whatever its namespace
                mine = {g.target for g in guests if g.target and g.route_id == route["id"] and g.target[3] == group}
                return label(next(iter(mine))) if len(mine) == 1 else group

            text = "; ".join(f"{named(g) if g != '*' else ''} {t(f'conductor_offsite.why.{why}')}".strip()
                             for g, why in missing[:20])  # fmt: skip
            if more:
                shown = ", ".join(pulled(g) for g in more[:20])
                text = (text + " " if text else "") + t("conductor_offsite.detail.more", groups=shown)
            checks.append(_row("route_coverage", not missing, text or t("conductor_offsite.detail.covered"),
                               t("conductor_offsite.fix.coverage") if missing else "",
                               confirm=f"route:{route_id}" if missing else ""))  # fmt: skip
    checks.append(_row("route_protection", None, t("conductor_offsite.detail.protection"), info=True))
    if mode == "active":
        checks.append(drift(route, live, now))
    return checks


def drift(route: Mapping[str, Any], live: tuple[list[dict], list[dict], list[dict]] | None, now: datetime) -> Check:
    """For an active route: an exact job with a schedule again, an own job with a schedule, the emergency job
    missing, stale or with other filters than remembered → ✗ (LF 12)."""
    if live is None:
        return _row("route_drift", None, t("conductor_offsite.detail.unreadable"))
    exact, _overlapping, jobs = live
    problems = [t("conductor_offsite.drift.scheduled", job=j["id"]) for j in exact if str(j.get("schedule") or "")]
    by_id = {str(j["id"]): j for j in jobs}
    for slot in db.list_pull_slots(route["id"]):
        job = by_id.get(slot["job_id"])
        if job is not None and str(job.get("schedule") or "").strip():
            problems.append(t("conductor_offsite.drift.scheduled", job=slot["job_id"]))
    rows = db.list_route_jobs(route["id"], kind="emergency_sync")
    if not rows:
        problems.append(t("conductor_offsite.drift.no_emergency"))
    for row in rows:
        job = by_id.get(row["job_id"])
        wanted = list((row.get("original") or {}).get("filters") or [])
        if job is None or not offsite_ids.is_emergency_sync_job(row["job_id"]):
            problems.append(t("conductor_offsite.drift.no_emergency"))
        elif [str(f) for f in (job.get("group-filter") or [])] != wanted:
            problems.append(t("conductor_offsite.drift.filters", job=row["job_id"]))
        if emergency_sync.stale(route["id"], now):
            problems.append(t("conductor_offsite.drift.stale", job=row["job_id"]))
    if problems:
        subject = "/".join(p for p in (route["dst_host"], route["dst_store"], route["dst_ns"]) if p)
        executor._notify("offsite_foreign_job", subject, "; ".join(problems)[:400])
    return _row("route_drift", not problems, "; ".join(problems) or t("conductor_offsite.detail.no_drift"))


def token_slug(token_id: str) -> str:
    """The cluster slug in Backup Sentinel's token id `backup-sentinel@pbs!<slug>-collector` (`<slug>` when another
    form): the bootstrap command names exactly the token the check used."""
    name = token_id.rpartition("!")[2]
    return name.removesuffix("-collector") if name.endswith("-collector") and name != "-collector" else "<slug>"


def blocking(checks: Iterable[Check], confirmed: bool) -> list[Check]:
    """The rows that refuse a takeover: ✗ or ?, a confirmable ✗ unless confirmed; info rows and the drift guard
    (an active route's) never."""
    return [
        c
        for c in checks
        if not c.info
        and c.kind != "route_drift"
        and (c.ok is None or (c.ok is False and not (c.confirm and confirmed)))
    ]
