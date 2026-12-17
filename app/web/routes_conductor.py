"""Settings of the backup conductor, edited where they are shown (admin only:
state-changing requests default to admin, see app.web.auth).

Nothing here starts anything by itself: the operator says what they want, the dry run shows what would
happen. A cluster's `mode` knows only `off` and `dry_run`; a datastore reaches `active` only through the
checked takeover (`/conductor/datastore/activate`, app.services.conductor.takeover) and leaves it only
through the hand-back - the ordinary datastore form can do neither.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette import status
from starlette.datastructures import FormData

from app import db
from app.i18n import t
from app.services.conductor import app_defaults, page, proposal_store, switch_view, takeover, takeover_view, validate
from app.services.conductor import settings as chain
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.storages import fleecing_candidates
from app.services.conductor.validate import Invalid
from app.web.common import common_context, settings_actor, templates

router = APIRouter()
logger = logging.getLogger(__name__)

_FLEECING_DEFAULT, _FLEECING_OFF = "default", "off"
_INFERRED = "inferred"  # cadence choice: as the backup jobs say
_HOURLY = "hourly"  # stage 3 (D1): every N hours within the cluster's daytime window
_KINDS = ("daily", "weekly")  # what monitoring's expected kind knows
_NODE_FLEECING = "node_fleecing."


def _bad(error: Invalid) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


def _cluster(slug: str) -> dict[str, Any]:
    cluster = db.get_cluster_by_slug(slug)
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return cluster


def _audit(request: Request, event: str, target: str, details: str) -> None:
    try:
        db.append_audit_event(settings_actor(request), event, target, details)
    except Exception:
        logger.exception("Audit entry %s for %s could not be written", event, target)


def _text(form: FormData, key: str) -> str:
    value = form.get(key)
    return value.strip() if isinstance(value, str) else ""


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _fleecing_value(value: str, allowed: Collection[str], current: Collection[str | None], name: str) -> str | None:
    """What a posted fleecing choice stores: None = "default", "" = "off", else
    a storage of `allowed`. A value that is stored right now (it may have left
    the cluster since) stays acceptable."""
    if value == _FLEECING_DEFAULT:
        return None
    if value in ("", _FLEECING_OFF):
        return ""
    if value not in allowed and not (current and all(value == c for c in current)):
        raise Invalid(f"{name}: {value!r} is not a storage for fleecing here")
    return validate.storage_name(value, name)


def _optional(value: str, parse: Callable[..., Any], name: str) -> Any:
    """The checked value, or None for an empty field (= inherit)."""
    return parse(value, name) if value else None


def _optional_number(form: FormData, name: str, low: int, high: int) -> int | None:
    return validate.number(_text(form, name), low, high, name) if _text(form, name) else None


def _cycle(day: str, time: str) -> list | None:
    """The route's own cycle start; a day without a time (or a time without a day) takes the missing half
    from what the route would inherit, both empty inherit altogether."""
    if not day and not time:
        return None
    inherited = chain.resolve_route_value("cycle_start", None, app_defaults.load()).value
    return validate.cycle_start(day or str(inherited[0]), time or str(inherited[1]))


async def _run(handler: Callable[[], Any]) -> Any:
    """The handlers talk to the database: not on the event loop."""
    try:
        return await run_in_threadpool(handler)
    except Invalid as error:
        raise _bad(error) from error


@router.post("/clusters/{cluster_slug}/conductor/cluster")
async def update_cluster(request: Request, cluster_slug: str) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        storages = {t["storage_id"] for t in db.list_pve_pbs_targets(cluster["id"])}
        cluster_row = db.get_conductor_cluster(cluster["id"])
        fields: dict[str, Any] = {}
        if "mode" in form:
            # stage 3: an active cluster's mode is changed only by the hand-back (and never set active here)
            if cluster_row.get("mode") == "active":
                if _text(form, "mode") != "active":
                    raise Invalid("mode: the cluster is active - hand it back first")
            else:
                fields["mode"] = validate.choice(_text(form, "mode"), validate.MODES, "mode")
        # Empty = inherit (the app defaults, then the built-in constant): stored as NULL.
        if "start_time" in form:
            fields["start_time"] = _optional(_text(form, "start_time"), validate.hhmm, "start_time")
        if "night_end" in form:
            fields["night_end"] = _optional(_text(form, "night_end"), validate.hhmm, "night_end")
        if "weekly_day" in form:
            fields["weekly_day"] = _optional(_text(form, "weekly_day"), validate.weekday, "weekly_day")
        if "hourly_start" in form or "hourly_end" in form:  # D1: the daytime window; empty = the built-in
            start = _optional(_text(form, "hourly_start"), validate.hhmm, "hourly_start")
            end = _optional(_text(form, "hourly_end"), validate.hhmm, "hourly_end")
            app = app_defaults.load()
            validate.hourly_window(
                start or chain.resolve_cluster_value("hourly_start", None, app).value,
                end or chain.resolve_cluster_value("hourly_end", None, app).value,
            )
            fields["hourly_start"], fields["hourly_end"] = start, end
        if "default_storage" in form:
            value = _text(form, "default_storage")
            # An unchanged stale value (no longer a PBS storage) may stay; a new one must exist.
            if value and value != cluster_row.get("default_storage"):
                validate.choice(value, storages, "default_storage")
            fields["default_storage"] = value or None
        if "default_route" in form:
            value = _text(form, "default_route")
            if value:
                route_id = validate.number(value, 1, 2**62, "default_route")
                in_use = {cluster_row.get("default_offsite_route")}
                if route_id not in {r["id"] for r in proposal_store.cluster_routes(cluster["id"], in_use)}:
                    raise Invalid("default_route: no such route for this cluster")
                fields["default_offsite_route"] = route_id
            else:
                fields["default_offsite_route"] = None
        pve_storages = db.list_pve_storages(cluster["id"])
        if "default_fleecing" in form:
            stored = cluster_row.get("default_fleecing")
            value = _fleecing_value(
                _text(form, "default_fleecing"),
                fleecing_candidates(pve_storages),
                [stored] if stored else [],
                "default_fleecing",
            )
            fields["default_fleecing"] = value or ""
        node_fleecing: dict[str, str | None] = {}
        nodes = {n["name"]: n["id"] for n in db.list_nodes(cluster["id"])}
        stored_nodes = db.get_conductor_node_fleecing(cluster["id"])
        for key in form:
            if not key.startswith(_NODE_FLEECING):
                continue
            node = key.removeprefix(_NODE_FLEECING)
            if node not in nodes:
                raise Invalid(f"{key}: no such node")
            if not isinstance(form.get(key), str):
                raise Invalid(f"{key}: not a text value")
            node_fleecing[node] = _fleecing_value(
                _text(form, key),
                fleecing_candidates(pve_storages, node),
                [stored_nodes.get(node)] if stored_nodes.get(node) is not None else [],
                key,
            )
        db.set_conductor_cluster(cluster["id"], **fields)
        for node, value in node_fleecing.items():
            db.set_conductor_node(nodes[node], value)
        shown = {
            **fields,
            **{f"{_NODE_FLEECING}{n}": "default" if v is None else v or "off" for n, v in node_fleecing.items()},
        }
        _audit(request, "conductor.cluster", cluster_slug, ", ".join(f"{k}={v}" for k, v in shown.items()))
        return _redirect(f"/clusters/{cluster_slug}#run-settings")

    return await _run(handle)


@router.post("/clusters/{cluster_slug}/conductor/guests")
async def update_guests(request: Request, cluster_slug: str) -> RedirectResponse:
    """The fields posted (not empty) are set on exactly the posted guests: one guest from its
    expanded row (`open` names it: back to that row), several from the selection bar.

    The cadence and "no backup" are one setting for the conductor and for monitoring: they are
    written to the guest's expected backup kind (`backup_policy_override`) as well."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        storages = {t["storage_id"] for t in db.list_pve_pbs_targets(cluster["id"])}
        ids = [validate.number(v, 1, 2**62, "vm_ids") for v in [*form.getlist("vm_ids"), *form.getlist("vm_ids[]")]]
        if not ids:
            raise Invalid("vm_ids: no guest selected")
        guests = db.list_cluster_guests(cluster["id"])
        own = {g["id"]: g["vmid"] for g in guests}
        nodes_of = {g["id"]: g["node_name"] for g in guests}
        detected = {g["id"]: "weekly" if g["backup_kind"] == "weekly" else "daily" for g in guests}
        # The form offers the cluster's storages for a guest whose node is unknown or offline.
        online = {n["name"] for n in db.list_nodes(cluster["id"]) if n.get("status") == "online"}
        if any(i not in own for i in ids):
            raise HTTPException(status_code=404, detail="VM not found")

        fields: dict[str, Any] = {}
        policies = db.list_guest_conductor(cluster["id"])
        cluster_default_route = db.get_conductor_cluster(cluster["id"]).get("default_offsite_route")
        target = _text(form, "target")
        if target:
            if target in ("default", "none"):
                fields["c_backup"] = target
            else:
                kind, _, name = target.partition(":")
                if kind != "storage":
                    raise Invalid("target: not default, none or storage:<name>")
                current = [(policies.get(own[i]) or {}).get("c_storage") for i in ids]
                if name not in storages and not all(name == c for c in current):
                    raise Invalid(f"target: {name!r} is not a PBS storage of this cluster")
                fields |= {"c_backup": "storage", "c_storage": validate.storage_name(name, "target")}
        cadence = _text(form, "cadence")
        if cadence:
            validate.choice(cadence, validate.CADENCE_CHOICES, "cadence")
        if cadence == _HOURLY:  # D1/D2: N (1..12) and whether the nightly backup stays (the box; on by default)
            fields["c_hourly_every"] = validate.hourly_every(_text(form, "hourly_every") or str(chain.HOURLY_EVERY))
            fields["c_hourly_nightly"] = bool(_text(form, "hourly_nightly"))
        offsite = _text(form, "offsite")
        if offsite:
            if offsite in ("default", "none"):
                fields |= {"c_offsite": offsite, "c_route_id": None}
            else:
                kind, _, raw_id = offsite.partition(":")
                if kind != "route":
                    raise Invalid("offsite: not default, none or route:<id>")
                route_id = validate.number(raw_id or "0", 1, 2**62, "offsite")
                in_use = {cluster_default_route} | {(policies.get(own[i]) or {}).get("c_route_id") for i in ids}
                if route_id not in {r["id"] for r in proposal_store.cluster_routes(cluster["id"], in_use)}:
                    raise Invalid("offsite: no such route for this cluster")
                fields |= {"c_offsite": "route", "c_route_id": route_id}
        fleecing = _text(form, "fleecing")
        if fleecing:
            # Each guest's storage must be usable on its own node.
            pve_storages = db.list_pve_storages(cluster["id"])
            value = None
            for i in ids:
                stored = (policies.get(own[i]) or {}).get("c_fleecing")
                value = _fleecing_value(
                    fleecing,
                    fleecing_candidates(pve_storages, nodes_of[i] if nodes_of[i] in online else None),
                    [stored] if stored else [],
                    "fleecing",
                )
            fields["c_fleecing"] = value
        if _text(form, "retention_change"):
            fields["c_retention"] = validate.retention({k: _text(form, k) for k in KEEP_KEYS})
        # One guest's form only: its own retention of the offsite copy (all empty, or no offsite copy: none).
        if _text(form, "retention_offsite_change"):
            fields["c_retention_offsite"] = (
                None if offsite == "none" else validate.retention({k: _text(form, f"offsite.{k}") for k in KEEP_KEYS})
            )

        # The guest whose row the form came from (it has to be one of the posted guests).
        open_raw = _text(form, "open")
        open_id = validate.number(open_raw, 1, 2**62, "open") if open_raw else None
        if open_id is not None and open_id not in ids:
            raise Invalid("open: not one of the posted guests")

        # What each guest gets besides the common fields. The expected backup kind (monitoring) and the
        # conductor's cadence change only where the form changed something about them relative to the
        # STORED state (the cadence shown, "no backup" switched on or off): saving anything else never
        # touches them.
        per_guest: dict[int, dict[str, Any]] = {}
        for i in ids:
            stored = policies.get(own[i]) or {}
            override = stored.get("backup_policy_override")
            # an hourly guest shows its own cadence; monitoring expects it daily (it has no hourly kind)
            shown_cadence = (
                _HOURLY if stored.get("c_cadence") == _HOURLY else override if override in _KINDS else _INFERRED
            )
            stored_none = (stored.get("c_backup") or "default") == "none"
            switched = bool(target) and (target == "none") != stored_none
            changed = bool(cadence) and cadence != shown_cadence
            extra: dict[str, Any] = {}
            if changed or switched:
                if (target == "none") if target else stored_none:
                    extra["backup_policy_override"] = "none"
                else:
                    extra["backup_policy_override"] = (
                        None if cadence in ("", _INFERRED) else "daily" if cadence == _HOURLY else cadence
                    )
            if cadence and (changed or switched or (cadence != _INFERRED and cadence != stored.get("c_cadence"))):
                extra["c_cadence"] = detected[i] if cadence == _INFERRED else cadence
            per_guest[i] = extra
        expected = {i: e["backup_policy_override"] for i, e in per_guest.items() if "backup_policy_override" in e}
        if not fields and not any(per_guest.values()):
            raise Invalid("nothing to change")
        _refuse_hourly_without_keep(cluster, ids, own, policies, fields, per_guest, storages)

        for vm_id in ids:
            db.upsert_guest_conductor(vm_id, **fields, **per_guest[vm_id])
        shown = ", ".join(f"{k}={v}" for k, v in fields.items())
        if expected:
            shown += ("; " if shown else "") + "expected_kind=" + ",".join(sorted({str(v) for v in expected.values()}))
        _audit(request, "conductor.guests", cluster_slug, f"vmids={','.join(str(own[i]) for i in ids)}; {shown}")
        if open_id is not None:
            return _redirect(f"/clusters/{cluster_slug}?vm={open_id}&saved=1#overview")
        return _redirect(f"/clusters/{cluster_slug}#overview")

    return await _run(handle)


def _refuse_hourly_without_keep(
    cluster: dict[str, Any],
    ids: list[int],
    own: dict[int, int],
    policies: dict[int, dict[str, Any]],
    fields: dict[str, Any],
    per_guest: dict[int, dict[str, Any]],
    storages: set[str],
) -> None:
    """D3: a guest that is hourly after this save must keep hourly snapshots - its resolved retention (its own,
    else its namespace's chain) contains keep-hourly >= 1; otherwise the prune after the next snapshot would leave
    one of the day's runs. Refused as a whole (nothing is stored)."""
    resolve = None
    missing = []
    cluster_row = db.get_conductor_cluster(cluster["id"])
    for i in ids:
        merged = {**(policies.get(own[i]) or {}), **fields, **per_guest[i]}
        if merged.get("c_cadence") != _HOURLY:
            continue
        plan = chain.resolve_guest({}, merged, cluster_row, None, storages)
        if not plan.backup:
            continue
        resolve = resolve or page.keep_resolver(cluster["id"])
        if int(resolve(plan.storage, merged.get("c_retention")).get("keep-hourly") or 0) < 1:
            missing.append(str(own[i]))
    if missing:
        raise Invalid(
            "cadence hourly: the retention of guest(s) " + ", ".join(missing) + " keeps no hourly snapshots"
            " (keep-hourly) - set keep-hourly in the guest's or the namespace's retention first"
        )


@router.post("/clusters/{cluster_slug}/conductor/apply-proposal")
async def apply_proposal(request: Request, cluster_slug: str) -> RedirectResponse:
    def handle() -> RedirectResponse:
        cluster = _cluster(cluster_slug)
        result = proposal_store.apply(cluster["id"])
        _audit(
            request,
            "conductor.apply_proposal",
            cluster_slug,
            f"applied={result.applied}, conflicts={result.conflicts}, kept={result.kept}",
        )
        query = urlencode({"applied": result.applied, "conflicts": result.conflicts, "kept": result.kept})
        return _redirect(f"/clusters/{cluster_slug}?{query}#run-settings")

    return await _run(handle)


_NAMESPACE_KINDS = ("daily", "weekly", "offsite")


def _known_fields(form: FormData, prefix: str, kinds: Collection[str], rows: int | None = None) -> None:
    """Every posted `<prefix>.[<index>.]<kind>.<keep-*>` field names a known kind and keep-* key (and,
    with `rows`, an index below it): a typo in a form is refused, not ignored."""
    for field in form:
        if not field.startswith(prefix):
            continue
        parts = field.split(".")[1:]
        if rows is not None:
            if not parts or not parts[0].isdigit() or int(parts[0]) >= rows:
                raise Invalid(f"{field}: unknown field")
            parts = parts[1:]
            if parts in (["no_prune"], ["no_prune_field"]):  # a namespace's "do not prune" box and its marker
                continue
        if len(parts) != 2 or parts[0] not in kinds or parts[1] not in KEEP_KEYS:
            raise Invalid(f"{field}: unknown field")


# host, store, ns, {kind posted: keep}, "do not prune" (None: the box was not in the form)
_Grid = tuple[str, str, str, dict[str, dict | None], bool | None]


def _grids(form: FormData, only: tuple[str, str] | None = None) -> list[_Grid]:
    """(pbs host, store, namespace, {kind: keep}) of every retention grid of the form: the parallel
    lists `ns_host`, `ns_store`, `ns` and the `ret.<index>.<daily|weekly|offsite>.<keep-*>` fields
    (templates/_conductor_retention.html, one macro for the Run tab and the datastore dialog). Only the
    kinds posted are in the dict. An offsite row (a namespace a sync writes into) is the retention of
    every copy there: it is stored as both. The box "do not prune" (`ret.<index>.no_prune`, with its
    marker `ret.<index>.no_prune_field` so an unticked box is told from an absent one) is the fifth part.
    `only` = the one (host, store) the form may name."""
    columns = [form.getlist(k) for k in ("ns_host", "ns_store", "ns")]
    if only is not None and not columns[0] and not columns[1]:  # a datastore form may leave out the obvious
        columns[0], columns[1] = [only[0]] * len(columns[2]), [only[1]] * len(columns[2])
    if len({len(c) for c in columns}) != 1:
        raise Invalid("ns: incomplete rows")
    _known_fields(form, "ret.", _NAMESPACE_KINDS, rows=len(columns[2]))
    registered = set(proposal_store.pbs_hosts().values())
    rows: list[_Grid] = []
    for index, (raw_host, raw_store, raw_ns) in enumerate(zip(*columns, strict=True)):
        host, store = str(raw_host).strip().lower(), validate.storage_name(str(raw_store), "store")
        if host not in registered:
            raise HTTPException(status_code=404, detail="PBS not found")
        if only is not None and (host, store) != only:
            raise Invalid("ns: not a namespace of this datastore")
        ns = validate.namespace(str(raw_ns))
        keep = {
            kind: validate.retention({k: _text(form, f"ret.{index}.{kind}.{k}") for k in KEEP_KEYS})
            for kind in _NAMESPACE_KINDS
            if any(f.startswith(f"ret.{index}.{kind}.") for f in form)
        }
        no_prune = bool(_text(form, f"ret.{index}.no_prune")) if f"ret.{index}.no_prune_field" in form else None
        if not keep and no_prune is None:
            continue
        if "offsite" in keep:
            keep["daily"] = keep["weekly"] = keep["offsite"]
        rows.append((host, store, ns, keep, no_prune))
    return rows


def _save_grids(rows: list[_Grid]) -> list[str]:
    """The one place retention of a namespace is written (Run tab and datastore dialog). A kind that was
    not posted keeps its stored value. Returns what was written, one text per namespace, for the audit."""
    written = []
    for host, store, ns, keep, no_prune in rows:
        stored = db.get_conductor_namespace(host, store, ns)
        daily = keep["daily"] if "daily" in keep else (stored or {}).get("retention_daily")
        weekly = keep["weekly"] if "weekly" in keep else (stored or {}).get("retention_weekly")
        # No row of nothing: it would keep apply-proposal from filling the namespace in.
        if daily or weekly or no_prune or stored is not None:
            db.set_conductor_namespace(host, store, ns, daily, weekly, no_prune=no_prune)
        place = f"{host}/{store}" + (f"/{ns}" if ns else "")
        text = f"{place}: daily={daily or '-'}, weekly={weekly or '-'}"
        if no_prune is not None:
            text += f", no_prune={no_prune}"
        written.append(text)
    return written


@router.post("/conductor/datastore")
async def update_datastore(request: Request) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _text(form, "pbs_host").lower(), _text(form, "store")
        validate.storage_name(store, "store")
        if host not in proposal_store.pbs_hosts().values():
            raise HTTPException(status_code=404, detail="PBS not found")
        fields: dict[str, Any] = {}
        # An unticked checkbox posts nothing: the hidden marker says the form carried the field at all,
        # so a partial POST leaves `slow` as it is.
        if "slow_field" in form or "slow" in form:
            fields["slow"] = bool(_text(form, "slow"))
        if "mode" in form:
            fields["mode"] = validate.choice(_text(form, "mode"), validate.MODES, "mode")
            # Active is left only by the hand-back (it restores the jobs the takeover disabled).
            if db.get_conductor_datastore(host, store).get("mode") == "active":
                raise Invalid("mode: an active datastore is switched back by handing it back")
        # Empty = inherit (PBS, app defaults, built-in constant): stored as NULL.
        if "gc_interval_days" in form:
            fields["gc_interval_days"] = _optional_number(form, "gc_interval_days", 1, chain.GC_INTERVAL_MAX_DAYS)
        if "verify_recheck_days" in form:
            fields["verify_recheck_days"] = _optional_number(form, "verify_recheck_days", 1, 365)
        if "verify_every_days" in form:
            fields["verify_every_days"] = _optional_number(form, "verify_every_days", 1, 90)
        if "verify_read_threads" in form:  # empty = one on a slow datastore, else the PBS's own setting
            fields["verify_read_threads"] = _optional_number(form, "verify_read_threads", 1, 32)
        grids = _grids(form, only=(host, store))
        pulled = proposal_store.pull_targets()
        for g_host, g_store, g_ns, keep, _no_prune in grids:
            if "offsite" in keep and (g_host, g_store, g_ns) not in pulled:
                raise Invalid("ns: an offsite row needs a namespace a sync writes into")
        db.set_conductor_datastore(host, store, **fields)
        written = _save_grids(grids)
        _audit(
            request,
            "conductor.datastore",
            f"{host}/{store}",
            ", ".join(f"{k}={v}" for k, v in fields.items())
            + f", namespaces={len(grids)}"
            + "".join(f"; {w}" for w in written),
        )
        return _redirect(validate.relative_path(_text(form, "next")))

    return await _run(handle)


@router.post("/conductor/retention")
async def update_retention(request: Request) -> RedirectResponse:
    """The retention grids of the Run tab (`cluster` = its slug): the same rows the datastore dialog edits,
    saved the same way. Only namespaces the cluster shows there may be written, an offsite row only for
    a namespace a sync writes into."""
    form = await request.form()

    def handle() -> RedirectResponse:
        cluster = _cluster(_text(form, "cluster"))
        grids = _grids(form)
        if not grids:
            raise Invalid("nothing to change")
        places = page.retention_places(cluster["id"])
        pulled = proposal_store.pull_targets()
        for host, store, ns, keep, _no_prune in grids:
            if (host, store, ns) not in places:
                raise Invalid(f"ns: {host}/{store}/{ns} is not a namespace of this cluster")
            if "offsite" in keep and (host, store, ns) not in pulled:
                raise Invalid("ns: an offsite row needs a namespace a sync writes into")
        written = _save_grids(grids)
        _audit(
            request,
            "conductor.retention",
            cluster["slug"],
            f"namespaces={len(grids)}" + "".join(f"; {w}" for w in written),
        )
        return _redirect(validate.relative_path(_text(form, "next"), "/#run"))

    return await _run(handle)


_PBS_RETENTION = ("daily", "weekly", "offsite")


@router.post("/conductor/pbs")
async def update_pbs(request: Request) -> RedirectResponse:
    """A PBS's defaults for all its datastores; an empty field inherits from the app defaults."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host = _text(form, "pbs_host").lower()
        if host not in proposal_store.pbs_hosts().values():
            raise HTTPException(status_code=404, detail="PBS not found")
        _known_fields(form, "pbs.", _PBS_RETENTION)
        fields: dict[str, Any] = {}
        for name, low, high in (
            ("pulls_per_direction", 1, 8),
            ("pulls_per_link", 1, 8),
            ("line_mbit", 1, chain.LINE_MBIT_MAX),
            ("gc_interval_days", 1, chain.GC_INTERVAL_MAX_DAYS),
            ("verify_recheck_days", 1, 365),
            ("verify_every_days", 1, 90),
        ):
            if name in form:
                fields[name] = _optional_number(form, name, low, high)
        for kind in _PBS_RETENTION:
            if any(f.startswith(f"pbs.{kind}.") for f in form):
                fields[f"retention_{kind}"] = validate.retention({k: _text(form, f"pbs.{kind}.{k}") for k in KEEP_KEYS})
        if not fields:
            raise Invalid("nothing to change")
        db.set_conductor_pbs(host, **fields)
        _audit(request, "conductor.pbs", host, ", ".join(f"{k}={v}" for k, v in fields.items()))
        return _redirect(validate.relative_path(_text(form, "next")))

    return await _run(handle)


@router.post("/conductor/route/{route_id}")
async def update_route(request: Request, route_id: int) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        if route_id not in {r["id"] for r in db.list_conductor_routes()}:
            raise HTTPException(status_code=404, detail="Route not found")
        lists = [form.getlist(k) for k in ("win_from_day", "win_from_time", "win_to_day", "win_to_time")]
        rows = list(zip(*lists, strict=False)) if len({len(x) for x in lists}) == 1 else []
        if not rows and any(lists):
            raise Invalid("windows: incomplete rows")
        # Inherit = no windows of its own (the app defaults, then the built-in ones); an empty cycle likewise.
        fields = {
            "windows": None if _text(form, "inherit_windows") else validate.windows(rows),
            "cycle_start": _cycle(_text(form, "cycle_day"), _text(form, "cycle_time")),
            "rate_in": validate.rate_in(_text(form, "rate_in")),
        }
        db.update_conductor_route(route_id, **fields)
        shown = "inherit" if fields["windows"] is None else len(fields["windows"])
        _audit(
            request,
            "conductor.route",
            str(route_id),
            f"windows={shown}, cycle_start={fields['cycle_start'] or 'inherit'}, rate_in={fields['rate_in']}",
        )
        return _redirect(validate.relative_path(_text(form, "next")))

    return await _run(handle)


# --- takeover: switching a datastore to active, and handing it back ---------------------------------


def _datastore_of(host: str, store: str) -> tuple[str, str]:
    host = host.strip().lower()
    validate.storage_name(store, "store")
    if host not in proposal_store.pbs_hosts().values():
        raise HTTPException(status_code=404, detail="PBS not found")
    return host, store


def _with_query(url: str, **params: str) -> str:
    path, _, fragment = url.partition("#")
    joiner = "&" if "?" in path else "?"
    return f"{path}{joiner}{urlencode(params)}" + (f"#{fragment}" if fragment else "")


@router.get("/conductor/datastore/activate-preview", response_class=HTMLResponse)
def activate_preview(request: Request, pbs: str = "", store: str = "", next: str = "") -> HTMLResponse:
    """The confirm box of a takeover (admins only; GET requests to the PBS only): the fresh checklist, the
    jobs and the schedule that will be switched off, and the retention per namespace, today vs Backup Sentinel."""
    if getattr(request.state, "role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        host, store = _datastore_of(pbs, store)
        back = validate.relative_path(next)
    except Invalid as error:
        raise _bad(error) from error
    view = takeover_view.preview(host, store)
    return templates.TemplateResponse(
        request, "_conductor_takeover.html", common_context(request) | {"tv": view, "next": back}
    )


@router.post("/conductor/datastore/activate")
async def activate_datastore(request: Request) -> RedirectResponse:
    """The checked takeover (app.services.conductor.takeover.take). `confirm_stricter` lists the namespaces
    ("store/ns") whose stricter retention the admin accepted explicitly."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        confirmed = [str(v) for v in form.getlist("confirm_stricter") if isinstance(v, str)]
        result = takeover.take(host, store, settings_actor(request), datetime.now(UTC), confirmed=confirmed)
        if result.busy:
            raise HTTPException(status_code=409, detail=t("takeover.busy"))
        outcome = "ok" if result.ok else ("stopped" if result.failed else "refused")
        if result.ok and result.emergency_pending:
            outcome = "ok_emergency_later"
        return _redirect(_with_query(back, takeover=outcome, ds=f"{host}/{store}"))

    return await _run(handle)


@router.post("/conductor/datastore/gc-now")
async def gc_now(request: Request) -> RedirectResponse:
    """Ask for a GC of an active datastore ahead of its interval (`gc_request`): it is due at once and starts
    by the planner's rules. Refused (409) while Backup Sentinel does not conduct the datastore or a GC runs."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        if db.get_conductor_datastore(host, store).get("mode") != "active":
            raise HTTPException(status_code=409, detail=t("conductor.gc_now_not_active"))
        from app.services.conductor import engine  # imported here: it reaches the page, which this module uses

        state = engine.last_state()
        if state is not None and any(task.kind == "gc" and task.ds == (host, store) for task in state.tasks):
            raise HTTPException(status_code=409, detail=t("topology.gc_running"))
        db.set_conductor_datastore(host, store, gc_requested_at=datetime.now(UTC))
        _audit(request, "conductor.gc_now", f"{host}/{store}", "requested")
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/datastore/gc-now/withdraw")
async def gc_now_withdraw(request: Request) -> RedirectResponse:
    """Take the request for a GC back (a GC that already runs is never aborted)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        if db.get_conductor_datastore(host, store).get("gc_requested_at") is not None:
            db.set_conductor_datastore(host, store, gc_requested_at=None)
            _audit(request, "conductor.gc_now", f"{host}/{store}", "withdrawn")
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/datastore/hand-back")
async def hand_back_datastore(request: Request) -> RedirectResponse:
    """Hand the datastore back to its own jobs (app.services.conductor.takeover.hand_back)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        result = takeover.hand_back(host, store, settings_actor(request), datetime.now(UTC))
        if result.busy:
            raise HTTPException(status_code=409, detail=t("takeover.busy"))
        if result.tick_busy:
            raise HTTPException(status_code=409, detail=t("takeover.tick_busy"))
        outcome = "hand_back_partial" if not result.ok else ("handed_back_skipped" if result.changed else "handed_back")
        if result.ok and not result.changed and result.emergency_left:
            outcome = "emergency_left"
        return _redirect(_with_query(back, takeover=outcome, ds=f"{host}/{store}"))

    return await _run(handle)


@router.post("/conductor/datastore/takeover-dismiss")
async def dismiss_takeover_item(request: Request) -> RedirectResponse:
    """Mark ONE item a hand-back left off as done by hand (takeover.dismiss): nothing is sent to the PBS."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        row_id = validate.number(_text(form, "takeover_id"), 1, 2**62, "takeover_id")
        result = takeover.dismiss(host, store, row_id, settings_actor(request), datetime.now(UTC))
        if result.reason == "busy":
            raise HTTPException(status_code=409, detail=t("takeover.busy"))
        if not result.ok:
            raise Invalid("takeover_id: not an item left off on a datastore that is not active")
        if result.emergency_left:
            return _redirect(_with_query(back, takeover="emergency_left", ds=f"{host}/{store}"))
        return _redirect(back)

    return await _run(handle)


# --- the operator's switches: pause, stop, continue, prepare a PBS for maintenance ----------------------


def _switch_row(scope: str, key: str) -> dict[str, Any] | None:
    return next((r for r in db.list_switches() if r["scope"] == scope and r["key"] == key), None)


def _change_switch(request: Request, scope: str, key: str, state: str | None, until: datetime | None) -> None:
    """Set (`state`) or clear (None) a switch and write the audit entry old -> new; `until` None = no limit."""
    now = datetime.now(UTC)
    old = switch_view.describe(_switch_row(scope, key), now)
    actor = settings_actor(request)
    if state is None:
        db.clear_switch(scope, key)
        new = "running"
    else:
        db.set_switch(scope, key, state, until, actor)
        new = switch_view.describe({"state": state, "until": until}, now)
    _audit(request, "conductor.switch", key if scope == "pbs" else "global", f"{old} -> {new}")


def _minutes(form: FormData, low: int, high: int, default: int | None = None) -> int:
    """The posted duration; `minutes=custom` takes the number field `minutes_custom`."""
    value = _text(form, "minutes")
    if value == "custom":
        value = _text(form, "minutes_custom")
    if not value and default is not None:
        return default
    return validate.number(value, low, high, "minutes")


@router.post("/conductor/pause")
async def pause_all(request: Request) -> RedirectResponse:
    """Global pause for `minutes` (15-1440): nothing new starts anywhere, what runs finishes, the emergency
    jobs keep being pushed. Ends by itself; "continue" ends it earlier."""
    form = await request.form()

    def handle() -> RedirectResponse:
        minutes = _minutes(form, switch_view.PAUSE_MIN, switch_view.PAUSE_MAX)
        back = validate.relative_path(_text(form, "next"))
        held = switch_view.live(db.list_switches(), "global", "", datetime.now(UTC))
        if held is not None and held["state"] == "stop":  # a live stop is never replaced by a pause
            raise HTTPException(status_code=409, detail=t("switch.pause_while_stopped"))
        _change_switch(request, "global", "", "pause", datetime.now(UTC) + timedelta(minutes=minutes))
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/stop")
async def stop_all(request: Request) -> RedirectResponse:
    """Global stop until "continue": nothing new, own running verifies aborted (never a GC), the emergency
    jobs are no longer pushed (they take over after their time)."""
    form = await request.form()

    def handle() -> RedirectResponse:
        back = validate.relative_path(_text(form, "next"))
        row = switch_view.live(db.list_switches(), "global", "", datetime.now(UTC))
        if row is None or row["state"] != "stop":  # pressing Stop again keeps who stopped it, and since when
            _change_switch(request, "global", "", "stop", None)
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/continue")
async def continue_all(request: Request) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        back = validate.relative_path(_text(form, "next"))
        if _switch_row("global", "") is not None:
            _change_switch(request, "global", "", None, None)
        return _redirect(back)

    return await _run(handle)


def _pbs_host(form: FormData) -> str:
    host = _text(form, "pbs").lower()
    if host not in proposal_store.pbs_hosts().values():
        raise HTTPException(status_code=404, detail="PBS not found")
    return host


@router.post("/conductor/pbs/maintenance")
async def pbs_maintenance(request: Request) -> RedirectResponse:
    """Prepare a PBS for maintenance for `minutes` (default 120, at most 1440): nothing new starts on it (as
    source or target), what runs finishes, the emergency jobs keep being pushed."""
    form = await request.form()

    def handle() -> RedirectResponse:
        host = _pbs_host(form)
        minutes = _minutes(
            form, switch_view.MAINTENANCE_MIN, switch_view.MAINTENANCE_MAX, switch_view.MAINTENANCE_DEFAULT
        )
        back = validate.relative_path(_text(form, "next"))
        _change_switch(request, "pbs", host, "maintenance", datetime.now(UTC) + timedelta(minutes=minutes))
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/pbs/continue")
async def pbs_continue(request: Request) -> RedirectResponse:
    form = await request.form()

    def handle() -> RedirectResponse:
        host = _pbs_host(form)
        back = validate.relative_path(_text(form, "next"))
        if _switch_row("pbs", host) is not None:
            _change_switch(request, "pbs", host, None, None)
        return _redirect(back)

    return await _run(handle)


@router.post("/conductor/datastore/adopt-pve")
async def adopt_pve_retention(request: Request) -> RedirectResponse:
    """Adopt PVE's own retention for ONE namespace as Backup Sentinel's (its daily and weekly rows), from the takeover
    confirm box (task 9c): only when exactly one PVE rule prunes there. Writes Backup Sentinel's namespace rows only -
    nothing in PVE, nothing on the PBS. Audited."""
    form = await request.form()

    def handle() -> RedirectResponse:
        from app.services.conductor import pve_prune

        host, store = _datastore_of(_text(form, "pbs"), _text(form, "store"))
        back = validate.relative_path(_text(form, "next"))
        ns = validate.namespace(_text(form, "adopt_ns")) if _text(form, "adopt_ns") else ""
        keeps = {tuple(sorted(e.keep.items())) for e in pve_prune.for_datastore(host, store) if e.place[2] == ns}
        if len(keeps) != 1:
            raise Invalid("adopt_ns: the PVE retentions pruning in this namespace are not one and the same")
        keep = dict(next(iter(keeps)))
        keep = {k: keep[k] for k in KEEP_KEYS if k in keep}
        old = db.get_conductor_namespace(host, store, ns) or {}
        db.set_conductor_namespace(host, store, ns, keep, keep, no_prune=False)
        _audit(
            request,
            "conductor.adopt_pve",
            f"{host}/{store}" + (f"/{ns}" if ns else ""),
            f"daily {old.get('retention_daily') or '-'} -> {keep}, weekly {old.get('retention_weekly') or '-'} -> {keep},"
            f" no_prune {bool(old.get('no_prune'))} -> False (PVE's values; nothing changed in PVE)",
        )
        return _redirect(_with_query(back, takeover="pve_adopted", ds=f"{host}/{store}"))

    return await _run(handle)


@router.post("/conductor/pve-retention/off")
async def pve_retention_off(request: Request) -> RedirectResponse:
    """ "In PVE abstellen" (task 9d): set `prune-backups=keep-all=1` on ONE PVE storage or backup job the box "PVE
    prunt selbst" offers (app.services.conductor.pve_retention.switch_off: remembers the original first, then the
    one PVE write, audited old -> new). Admin only."""
    form = await request.form()

    def handle() -> RedirectResponse:
        from app.services.conductor import pve_retention

        cluster = _cluster(_text(form, "cluster"))
        back = validate.relative_path(_text(form, "next"))
        outcome = pve_retention.switch_off(cluster, _text(form, "kind"), _text(form, "id"), settings_actor(request))
        return _redirect(_with_query(back, pve=outcome.code, pve_what=outcome.what))

    return await _run(handle)


@router.post("/conductor/fleecing-preallocation/off")
async def fleecing_preallocation_off(request: Request) -> RedirectResponse:
    """The settings' warning "this fleecing storage preallocates": set `preallocation=off` on that ONE PVE
    storage (app.services.conductor.fleecing_storage.switch_off: rights check, one write, audited). Admin only."""
    form = await request.form()

    def handle() -> RedirectResponse:
        from app.services.conductor import fleecing_storage

        cluster = _cluster(_text(form, "cluster"))
        back = validate.relative_path(_text(form, "next"))
        outcome = fleecing_storage.switch_off(cluster, _text(form, "storage"), settings_actor(request))
        return _redirect(_with_query(back, fleecing_pre=outcome.code, fleecing_storage=outcome.storage))

    return await _run(handle)


@router.post("/conductor/pve-retention/restore")
async def pve_retention_restore(request: Request) -> RedirectResponse:
    """ "PVE-Aufbewahrung wiederherstellen" (task 9d): put back the remembered original of one pve_retention row
    (from the box or a datastore's hand-back dialog; never automatic). Admin only, audited."""
    form = await request.form()

    def handle() -> RedirectResponse:
        from app.services.conductor import pve_retention

        back = validate.relative_path(_text(form, "next"))
        try:
            takeover_id = int(_text(form, "takeover_id"))
        except ValueError as error:
            raise Invalid("takeover_id: not a number") from error
        outcome = pve_retention.restore(takeover_id, settings_actor(request))
        return _redirect(_with_query(back, pve=outcome.code, pve_what=outcome.what))

    return await _run(handle)
