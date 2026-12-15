"""The readiness checklist of the cluster page (tab "Bereitschaft"): what is ready, and what is missing,
before a cluster may be switched from dry run to active (stage 3) — and
what the dry run itself needs today.

Read-only by construction: only GET helpers are used (the AST scan of
tests/test_conductor_readonly.py covers this module), every remote read has a
short timeout and no retry, and every check is isolated: a read that fails
makes that one check "could not be determined", never an error for the list.
The result is computed on demand and not stored; it is cached in the process
for a minute so that opening the tab again does not ask the servers again.

`Check.ok`: True = ready, False = missing (title/detail/fix say what), None =
could not be determined (detail says why). Texts are translated here (the
language of the request, like the conductor's page model).
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
import time as _time
from collections.abc import Callable, Collection, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib import parse
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.i18n import get_language, t
from app.services import job_view, pbs_topology, topology_store
from app.services.api_client import APIError, quiet_reads
from app.services.conductor import app_defaults, guest_names, job_retention, page, proposal_store
from app.services.conductor import settings as chain
from app.services.conductor.settings import MARK
from app.services.pbs import _pbs_get_payload, may_list_all_tasks
from app.services.proxmox import _pve_get_payload, build_token_header, storage_retention
from app.services.proxmox_progress import running_backups

logger = logging.getLogger(__name__)

READ_TIMEOUT = 6.0  # seconds per remote read; asked once, never retried
CACHE_TTL = 60.0  # seconds a cluster's result is reused
MAX_NAMES = 10  # guests named before "+N"
MIN_PVE = (8, 2)  # fleecing
MIN_PBS = (3, 4)  # pulls with verified-only / encrypted-only
POOL = 6  # reads in parallel
DEADLINE = 20.0  # seconds for the whole run; what is not done by then is "could not be determined"
DS_DEADLINE = DEADLINE  # seconds for all reads of one datastore's takeover checklist (`inspect_datastore`)

# The checks (kinds) in the order they are shown, per group.
DRY_RUN = ("pbs_reachable", "pbs_tasks", "pve_running", "guest_targets", "modes", "verify_ready")
ACTIVE = (
    "versions",
    "pve_rights",
    "pbs_rights",
    "storage_keep",
    "offsite",
    "foreign_jobs",
    "foreign_duties",
    "emergency",
    "pve_prunes",
)
# Notes that belong to the dry-run group but are no check (not counted): PBS not registered in Backup Sentinel;
# a snapshot protected at the source without an offsite copy (a pull cannot fetch it, stage 4).
INFO = ("pbs_unregistered", "protected_copy", "shared_group")


@dataclass(frozen=True)
class Check:
    """One line of the checklist. `key` is "<kind>" or "<kind>:<what>"."""

    key: str
    ok: bool | None  # None = could not be determined
    title: str
    detail: str
    fix: str  # what to do when it is missing ("" when nothing)
    raw: str = ""  # the server's own words behind a translated reason (shown as a tooltip)
    info: bool = False  # informational: when not ready it is a note, never "missing"
    confirm: str = ""  # a missing row the admin may confirm explicitly ("store/ns" of a stricter retention)

    @property
    def kind(self) -> str:
        return self.key.split(":", 1)[0]


@dataclass(frozen=True)
class Pbs:
    """One physical PBS of the cluster's diagram (or of its offsite routes)."""

    host: str
    name: str  # as the diagram shows it
    conns: tuple[dict[str, Any], ...]  # registrations with a token (empty: none)
    stores: tuple[str, ...]  # datastores of the diagram on it


@dataclass(frozen=True)
class Context:
    """What the checks need from the database (read once per run)."""

    cluster: dict[str, Any]
    mode: str  # the cluster's switch
    nodes: tuple[str, ...]  # online nodes
    pbs: tuple[Pbs, ...]
    pbs_storages: tuple[str, ...]  # PVE storages that are PBS targets
    fleecing: tuple[str, ...]  # fleecing storages the guests use
    routes: tuple[dict[str, Any], ...]  # the cluster's offsite routes, each with a "label"
    ds_modes: Mapping[tuple[str, str], str]  # (host, store) of the diagram -> switch
    guests: int
    problems: tuple[tuple[str, str], ...]  # (guest label, problem) of guests without a target
    vmids: frozenset[int]
    jobs: tuple[dict[str, Any], ...]  # the stored job inventory
    not_ready: frozenset[tuple[str, str]]  # datastores whose verify state was not listed yet
    observed: bool = True  # whether the observer has finished a round for this cluster since the start
    # For "unset_retention": the stored namespace rows, the pull roots, the namespaces guests back up into.
    ns_rows: Mapping[tuple[str, str, str], Mapping[str, Any]] = field(default_factory=dict)
    roots: frozenset[tuple[str, str, str]] = frozenset()
    direct: frozenset[tuple[str, str, str]] = frozenset()
    # For "pve_prunes": the cluster's PVE storages/jobs that prune on a PBS (app.services.conductor.pve_prune):
    # {host, store, ns, what, keep}.
    pve: tuple[dict[str, str], ...] = ()
    # For "protected_copy", from the last tick's observation: per offsite group (guest label, number of
    # snapshots protected at the source without an offsite copy, the newest of them, the offsite datastore's
    # switch); offsite groups fed from more than one source; (guest label, copies protected by an own protect
    # of unknown outcome whose source is no longer protected).
    protected_no_copy: tuple[tuple[str, int, datetime, str], ...] = ()
    protection_ambiguous: tuple[tuple[str, str], ...] = ()
    protection_unknown: tuple[tuple[str, int], ...] = ()


# --- reading -------------------------------------------------------------------------------


def _pbs_get(conn: Mapping[str, Any], path: str, query: dict[str, str] | None = None) -> Any:
    payload = _pbs_get_payload(dict(conn), f"/api2/json{path}", query=query, retries=0, timeout=READ_TIMEOUT)
    return payload.get("data")


def _pve_get(cluster: Mapping[str, Any], path: str, query: dict[str, str] | None = None) -> Any:
    if not (cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret")):
        raise APIError(t("readiness.no_pve_token"))
    auth = build_token_header(cluster["api_user"], cluster["token_id"], cluster["token_secret"])
    payload = _pve_get_payload(
        cluster["api_url"].rstrip("/"), f"/api2/json{path}", auth, query=query, retries=0, timeout=READ_TIMEOUT
    )
    return payload.get("data")


def _host(conn: Mapping[str, Any]) -> str:
    return job_view.pbs_host(str(conn.get("api_url") or "")) or str(conn.get("id"))


class _Why(str):
    """A translated reason; `raw` holds the server's own words."""

    raw: str = ""


def _why(exc: BaseException) -> _Why:
    """A short translated reason for a failed read (the raw text goes beside it)."""
    raw = " ".join(str(exc).split()) or exc.__class__.__name__
    low = raw.lower()
    causes = (
        (("returned http 401", "returned http 403"), "readiness.why_auth"),
        (("name or service not known", "nodename nor servname", "name resolution", "getaddrinfo"), "readiness.why_dns"),
        (("connection refused",), "readiness.why_refused"),
        (("timed out", "timeout"), "readiness.why_timeout"),
        (("ssl", "certificate"), "readiness.why_tls"),
    )
    text = next((t(key) for needles, key in causes if any(n in low for n in needles)), _short(exc))
    why = _Why(text)
    why.raw = raw
    return why


class _Late(APIError):
    """A read not made: the run's deadline had passed (its row is "could not be determined")."""


class _Reader:
    """The reads of one run: an answer is asked once, a server that does not
    answer at all (per physical host, whatever registration) is not asked again
    (an HTTP error is an answer), and one server is asked by one thread at a time."""

    def __init__(self, deadline: float | None = None) -> None:
        self._deadline = deadline  # time.monotonic() after which nothing more is read (a ? row each)
        self._memo: dict[tuple, tuple[bool, Any]] = {}
        self._down: dict[Any, Exception] = {}
        self._locks: dict[Any, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, target: Any) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(target, threading.Lock())

    def _read(self, target: Any, fetch: Callable[..., Any], path: str, query: dict[str, str] | None) -> Any:
        key = (target, path, tuple(sorted((query or {}).items())))
        with self._lock(target):
            if key in self._memo:
                ok, value = self._memo[key]
                if ok:
                    return value
                raise value
            if target in self._down:
                raise self._down[target]
            if self._deadline is not None and _time.monotonic() >= self._deadline:
                raise _Late(t("readiness.why_deadline"))
            try:
                value = fetch(path, query)
            except APIError as exc:
                if "returned HTTP" not in str(exc):
                    self._down[target] = exc
                self._memo[key] = (False, exc)
                raise
            except ValueError as exc:  # an answer that is not JSON
                bad = APIError(f"{t('readiness.bad_answer')} ({path}): {exc}")
                self._memo[key] = (False, bad)
                raise bad from exc
            self._memo[key] = (True, value)
            return value

    def pbs(self, conn: Mapping[str, Any], path: str, query: dict[str, str] | None = None) -> Any:
        return self._read(("pbs", _host(conn)), lambda p, q: _pbs_get(conn, p, q), path, query or None)

    def pve(self, cluster: Mapping[str, Any], path: str, query: dict[str, str] | None = None) -> Any:
        return self._read(("pve", cluster["id"]), lambda p, q: _pve_get(cluster, p, q), path, query or None)

    def tasks_allowed(self, conn: Mapping[str, Any]) -> bool:
        """The observer's permission read (Sys.Audit on /system/tasks), once per registration."""
        return self._read(
            ("pbs", _host(conn)), lambda p, q: may_list_all_tasks(dict(conn)), f"tasks-allowed/{conn['id']}", None
        )

    def pbs_answering(self, pbs: Pbs) -> tuple[dict[str, Any] | None, Any, _Why]:
        """(the first registration that answers, its /version, the reasons it did not)."""
        reasons = []
        for conn in pbs.conns:
            try:
                return dict(conn), self.pbs(conn, "/version"), _Why("")
            except APIError as exc:
                reasons.append(_why(exc))
        why = _Why("; ".join(reasons) or t("readiness.no_pbs_token"))
        why.raw = "; ".join(r.raw for r in reasons)
        return None, None, why


def _short(exc: BaseException, limit: int = 200) -> str:
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _privileges(data: Any, path: str) -> set[str]:
    """The privileges `/access/permissions?path=…` grants at `path`."""
    entry = data.get(path) if isinstance(data, dict) else None
    # The values are propagate bits, not grant flags: a privilege that is listed is granted.
    return set(entry) if isinstance(entry, dict) else set()


def _release(info: Any) -> tuple[int, int] | None:
    match = re.match(r"(\d+)\.(\d+)", str(info.get("version") or "")) if isinstance(info, dict) else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def _join(items: Iterable[str]) -> str:
    return ", ".join(items)


def _names(items: list[str]) -> str:
    shown = items[:MAX_NAMES]
    more = len(items) - len(shown)
    return _join(shown) + (f" +{more}" if more > 0 else "")


def _label(ctx: Context, host: str, store: str) -> str:
    name = next((p.name for p in ctx.pbs if p.host == host), host)
    return f"{name} | {store}"


# --- the checks: each returns the rows of its kind ------------------------------------------


def _unk(key: str, title: str, why: str, fix: str = "") -> Check:
    return Check(key, None, title, t("readiness.unknown_because", reason=why), fix, getattr(why, "raw", ""))


def _unknown(kind: str, title: str, exc: BaseException, suffix: str = "") -> Check:
    return _unk(f"{kind}{suffix}", title, _why(exc))


def _each(items: Iterable[Any], fn: Callable[[Any], list[Check]]) -> list[Check]:
    """`fn` per item, in parallel (a few threads), the rows in the order of the items."""
    items = list(items)
    if len(items) < 2:
        return [row for item in items for row in fn(item)]
    with ThreadPoolExecutor(min(POOL, len(items))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, fn, item) for item in items]
        return [row for future in futures for row in future.result()]


def _registered(ctx: Context) -> list[Pbs]:
    """The PBS Backup Sentinel holds a token for; the others are only listed (pbs_unregistered)."""
    return [p for p in ctx.pbs if p.conns]


def _pbs_unregistered(ctx: Context, rd: _Reader) -> list[Check]:
    return [
        Check(
            f"pbs_unregistered:{p.host}",
            None,
            t("readiness.pbs_unregistered_title", name=p.name),
            t("readiness.pbs_unregistered"),
            "",
            info=True,
        )
        for p in ctx.pbs
        if not p.conns
    ]


def _pbs_reachable(ctx: Context, rd: _Reader) -> list[Check]:
    pbs_list = _registered(ctx)
    if not pbs_list:
        return [Check("pbs_reachable", None, t("readiness.kind_pbs_reachable"), t("readiness.no_pbs"), "", info=True)]

    def row(pbs: Pbs) -> list[Check]:
        title = t("readiness.pbs_reachable_title", name=pbs.name)
        key = f"pbs_reachable:{pbs.host}"
        conn, info, reasons = rd.pbs_answering(pbs)
        if conn is None:
            return [Check(key, False, title, str(reasons), t("readiness.fix_pbs_reach"), reasons.raw)]
        release = info.get("version") if isinstance(info, dict) else None
        detail = t("readiness.pbs_reachable_ok", version=release or "?", token=conn["api_token_id"])
        return [Check(key, True, title, detail, "")]

    return _each(pbs_list, row)


def _pbs_tasks(ctx: Context, rd: _Reader) -> list[Check]:
    def row(pbs: Pbs) -> list[Check]:
        title = t("readiness.pbs_tasks_title", name=pbs.name)
        key = f"pbs_tasks:{pbs.host}"
        verdicts: list[bool | BaseException] = []
        for conn in pbs.conns:
            try:
                allowed = rd.tasks_allowed(conn)
            except APIError as exc:
                verdicts.append(exc)
                continue
            verdicts.append(allowed)
            if allowed:
                break
        if any(v is True for v in verdicts):
            return [Check(key, True, title, t("readiness.pbs_tasks_ok"), "")]
        if any(v is False for v in verdicts):
            return [Check(key, False, title, t("readiness.pbs_tasks_missing"), t("readiness.fix_audit_role"))]
        errors = [v for v in verdicts if isinstance(v, BaseException)]
        return [_unk(key, title, _why(errors[0]))]

    rows = _each(_registered(ctx), row)
    return rows or [Check("pbs_tasks", None, t("readiness.kind_pbs_tasks"), t("readiness.no_pbs"), "", info=True)]


def _pve_running(ctx: Context, rd: _Reader) -> list[Check]:
    title = t("readiness.pve_running_title")
    if not ctx.nodes:
        return [Check("pve_running", None, title, t("readiness.no_online_node"), "")]
    try:
        _progress, failed = running_backups(dict(ctx.cluster), list(ctx.nodes))
    except (APIError, ValueError) as exc:
        return [_unknown("pve_running", title, exc)]
    if failed:
        bad = sorted(failed)
        return [
            Check(
                "pve_running",
                False,
                title,
                t("readiness.pve_running_failed", nodes=_join(bad)),
                t("readiness.fix_pve_token"),
            )
        ]
    return [Check("pve_running", True, title, t("readiness.pve_running_ok", count=len(ctx.nodes)), "")]


def _guest_targets(ctx: Context, rd: _Reader) -> list[Check]:
    title = t("readiness.guest_targets_title")
    if not ctx.guests:
        return [Check("guest_targets", None, title, t("readiness.no_data"), "")]
    if not ctx.problems:
        return [Check("guest_targets", True, title, t("readiness.guest_targets_ok", count=ctx.guests), "")]
    names = _names([name for name, _problem in ctx.problems])
    return [
        Check(
            "guest_targets",
            False,
            title,
            t("readiness.guest_targets_missing", count=len(ctx.problems), names=names),
            t("readiness.fix_guest_targets"),
        )
    ]


def _modes(ctx: Context, rd: _Reader) -> list[Check]:
    """Informational: how many datastores are off, in dry run or active (never "missing")."""
    title = t("readiness.modes_title")
    registered = {p.host for p in _registered(ctx)}
    modes = [m for (h, _s), m in ctx.ds_modes.items() if h in registered]
    if not modes:
        return [Check("modes", None, title, t("readiness.no_data"), "", info=True)]
    counts = {
        "dry": modes.count("dry_run"),
        "off": modes.count("off"),
        "active": len(modes) - modes.count("dry_run") - modes.count("off"),
    }
    detail = t("readiness.modes_counts", cluster=t("conductor.mode_" + ctx.mode), **counts)
    if ctx.mode == "dry_run":
        return [Check("modes", True, title, detail, "", info=True)]
    return [Check("modes", None, title, detail, t("readiness.fix_modes"), info=True)]


def _verify_ready(ctx: Context, rd: _Reader) -> list[Check]:
    title = t("readiness.verify_ready_title")
    registered = {p.host for p in _registered(ctx)}
    # Observed are the datastores of a cluster in dry run, else those in dry run themselves.
    watched = {k for k, m in ctx.ds_modes.items() if k[0] in registered and (ctx.mode == "dry_run" or m == "dry_run")}
    if not watched:
        return [Check("verify_ready", None, title, t("readiness.verify_not_observed"), "")]
    if not ctx.observed:
        return [Check("verify_ready", None, title, t("readiness.verify_not_yet"), "")]
    waiting = sorted(ctx.not_ready & watched)
    if waiting:
        names = _join(_label(ctx, h, s) for h, s in waiting)
        return [Check("verify_ready", None, title, t("readiness.verify_waiting", stores=names), "")]
    return [Check("verify_ready", True, title, t("readiness.verify_ok"), "")]


def _versions(ctx: Context, rd: _Reader) -> list[Check]:
    def pve(_item: None) -> list[Check]:
        title = t("readiness.version_pve_title")
        try:
            info = rd.pve(ctx.cluster, "/version")
        except APIError as exc:
            return [_unknown("versions", title, exc, ":pve")]
        return [_version_row("versions:pve", title, info, MIN_PVE, "readiness.version_pve")]

    def pbs(item: Pbs) -> list[Check]:
        title = t("readiness.version_pbs_title", name=item.name)
        conn, info, reasons = rd.pbs_answering(item)
        if conn is None:
            return [_unk(f"versions:{item.host}", title, reasons)]
        return [_version_row(f"versions:{item.host}", title, info, MIN_PBS, "readiness.version_pbs")]

    return _each([None], pve) + _each(_registered(ctx), pbs)


def _version_row(key: str, title: str, info: Any, minimum: tuple[int, int], text: str) -> Check:
    release = _release(info)
    shown = str(info.get("version")) if isinstance(info, dict) and info.get("version") else "?"
    need = f"{minimum[0]}.{minimum[1]}"
    if release is None:
        return Check(key, None, title, t("readiness.version_unreadable"), "")
    if release < minimum:
        return Check(
            key, False, title, t(text + "_old", version=shown, minimum=need), t("readiness.fix_update", minimum=need)
        )
    return Check(key, True, title, t(text + "_ok", version=shown, minimum=need), "")


def _missing_rights(wanted: list[tuple[str, tuple[str, ...]]], read: Callable[[str], Any]) -> list[tuple[str, str]]:
    """(privilege, path) of everything the token lacks (`read(path)` gives /access/permissions)."""
    missing = []
    for path, privileges in wanted:
        have = _privileges(read(path), path)
        missing += [(p, path) for p in privileges if p not in have]
    return list(dict.fromkeys(missing))  # two pulls into one datastore ask for the same right twice


def _list_missing(missing: list[tuple[str, str]]) -> str:
    return _join(t("readiness.right_on", right=p, path=path) for p, path in missing)


def _pve_rights(ctx: Context, rd: _Reader) -> list[Check]:
    title = t("readiness.pve_rights_title")
    wanted: list[tuple[str, tuple[str, ...]]] = [("/vms", ("VM.Backup",)), ("/", ("Sys.Modify",))]
    wanted += [(f"/storage/{s}", ("Datastore.AllocateSpace", "Datastore.Allocate")) for s in ctx.pbs_storages]
    wanted += [(f"/storage/{s}", ("Datastore.AllocateSpace",)) for s in ctx.fleecing if s not in ctx.pbs_storages]
    try:
        missing = _missing_rights(wanted, lambda path: rd.pve(ctx.cluster, "/access/permissions", {"path": path}))
    except APIError as exc:
        return [_unknown("pve_rights", title, exc)]
    if missing:
        return [
            Check(
                "pve_rights",
                False,
                title,
                t("readiness.rights_missing", list=_list_missing(missing)),
                t("readiness.fix_pve_rights_script"),
            )
        ]
    return [Check("pve_rights", True, title, t("readiness.pve_rights_ok"), "")]


def _pulling(ctx: Context, host: str) -> list[dict[str, Any]]:
    return [r for r in ctx.routes if r["dst_host"] == host]


def _pbs_rights(ctx: Context, rd: _Reader) -> list[Check]:
    def row(pbs: Pbs) -> list[Check]:
        pulls = _pulling(ctx, pbs.host)
        if not pbs.stores and not pulls:
            return []
        title = t("readiness.pbs_rights_title", name=pbs.name)
        key = f"pbs_rights:{pbs.host}"
        conn, _info, reasons = rd.pbs_answering(pbs)
        if conn is None:
            return [_unk(key, title, reasons)]
        wanted: dict[str, tuple[str, ...]] = {
            f"/datastore/{s}": ("Datastore.Modify", "Datastore.Verify") for s in pbs.stores
        }
        for r in pulls:
            path = f"/datastore/{r['dst_store']}"
            wanted[path] = (*wanted.get(path, ("Datastore.Modify", "Datastore.Verify")), "Datastore.Backup")
        needs = list(wanted.items())
        needs += [(f"/remote/{r['remote_name']}/{r['src_store']}", ("Remote.Read",)) for r in pulls if r["remote_name"]]
        try:
            missing = _missing_rights(needs, lambda path: rd.pbs(conn, "/access/permissions", {"path": path}))
        except APIError as exc:
            return [_unknown("pbs_rights", title, exc, f":{pbs.host}")]
        if missing:
            detail = t("readiness.rights_missing", list=_list_missing(missing))
            return [Check(key, False, title, detail, t("readiness.fix_rights_script"))]
        return [Check(key, True, title, t("readiness.pbs_rights_ok"), "")]

    rows = _each(_registered(ctx), row)
    return rows or [Check("pbs_rights", None, t("readiness.kind_pbs_rights"), t("readiness.no_pbs"), "", info=True)]


def _storage_keep(ctx: Context, rd: _Reader) -> list[Check]:
    """The keep limit of each PBS storage, from the list `GET /storage`: it carries every storage's full config
    (`prune-backups`, `maxfiles`) with Datastore.Audit/AllocateSpace - the single read `GET /storage/<id>` would
    need Datastore.Allocate. The same source as the sync (`proxmox.storage_retention`)."""
    title = t("readiness.storage_keep_title")
    try:
        storages = rd.pve(ctx.cluster, "/storage")
    except APIError as exc:
        return [_unknown("storage_keep", title, exc)]
    if not isinstance(storages, list):
        return [_unk("storage_keep", title, t("readiness.bad_answer"))]
    limited = []
    for item in storages:
        if not (isinstance(item, dict) and item.get("type") == "pbs" and item.get("storage")):
            continue
        text = storage_retention(item)
        if job_retention.parse_pve(text):  # keep-all=1, maxfiles=0 or nothing: PVE prunes nothing
            limited.append(f"{item['storage']} ({text})")
    if limited:
        detail = t("readiness.storage_keep_limited", list=_join(limited))
        return [Check("storage_keep", False, title, detail, t("readiness.fix_storage_keep"))]
    return [Check("storage_keep", True, title, t("readiness.storage_keep_ok"), "")]


def _offsite(ctx: Context, rd: _Reader) -> list[Check]:
    if not ctx.routes:
        return [Check("offsite", True, t("readiness.kind_offsite"), t("readiness.offsite_none"), "")]
    return [_offsite_route(ctx, rd, r) for r in ctx.routes]


def _offsite_route(ctx: Context, rd: _Reader, route: dict[str, Any]) -> Check:
    title = t("readiness.offsite_title", route=route["label"])
    key = f"offsite:{route['id']}"
    pbs = next((p for p in ctx.pbs if p.host == route["dst_host"]), None)
    conn, _info, reasons = rd.pbs_answering(pbs) if pbs else (None, None, _Why(t("readiness.no_pbs_token")))
    if conn is None:
        return _unk(key, title, reasons)
    try:
        remotes = rd.pbs(conn, "/config/remote")
        if not isinstance(remotes, list):
            return _unk(key, title, t("readiness.bad_answer"))
        names = {str(r.get("name")) for r in remotes if isinstance(r, dict)}
        if not route["remote_name"] or route["remote_name"] not in names:
            detail = t("readiness.offsite_remote_missing", remote=route["remote_name"] or "–", pbs=pbs.name)
            return Check(key, False, title, detail, t("readiness.fix_offsite_remote"))
        query = {"ns": route["dst_ns"]} if route["dst_ns"] else {}
        groups = rd.pbs(conn, f"/admin/datastore/{route['dst_store']}/groups", query)
    except APIError as exc:
        return _unknown("offsite", title, exc, f":{route['id']}")
    mine = [
        g
        for g in (groups if isinstance(groups, list) else [])
        if isinstance(g, dict) and g.get("backup-type") in ("vm", "ct") and str(g.get("backup-id")).isdigit()
        if int(g["backup-id"]) in ctx.vmids
    ]
    if not mine:
        return Check(key, None, title, t("readiness.offsite_no_group", remote=route["remote_name"]), "")
    group = mine[0]
    owner = str(group.get("owner") or "?")
    token = str(conn["api_token_id"])
    where = f"{group['backup-type']}/{group['backup-id']}"
    where = guest_names.labeller()((pbs.host, route["dst_store"], route["dst_ns"] or "", where))
    if owner == token:
        return Check(key, True, title, t("readiness.offsite_owner_ok", group=where, owner=owner), "")
    # A fact, not a defect: stage 4's own pulls run as each group's owner (the route's checklist checks them).
    detail = t("readiness.offsite_owner_differs", group=where, owner=owner, token=token)
    return Check(key, None, title, detail, "", info=True)  # a fact, nothing unknown


def _foreign_jobs(ctx: Context, rd: _Reader) -> list[Check]:
    title = t("readiness.foreign_jobs_title")
    counts = {"backup": 0, "sync": 0, "prune": 0, "verify": 0, "gc": 0}
    for job in ctx.jobs:
        if job.get("enabled", True) and job.get("kind") in counts:
            counts[job["kind"]] += 1
    total = sum(counts.values())
    if not total:
        return [Check("foreign_jobs", True, title, t("readiness.foreign_jobs_none"), "")]
    parts = [t(f"readiness.jobs_{kind}", count=n) for kind, n in counts.items() if n]
    return [Check("foreign_jobs", True, title, t("readiness.foreign_jobs", count=total, list=_join(parts)), "")]


_DUTY_KINDS = ("prune", "verify", "gc")


def _foreign_duties(ctx: Context, rd: _Reader) -> list[Check]:
    """Datastores Backup Sentinel conducts (dry run or active) that still carry a prune or verify job or a GC schedule
    without Backup Sentinel's mark. Active: missing (the job and Backup Sentinel would both work); dry run: a note only.
    A job without a schedule never starts by itself, so it is no duty even when enabled."""
    title = t("readiness.foreign_duties_title")
    host_of = {int(c["id"]): p.host for p in ctx.pbs for c in p.conns if c.get("id") is not None}
    found: dict[tuple[str, str], dict[str, int]] = {}
    seen: set[tuple[str, str, str]] = set()
    for job in ctx.jobs:
        host = host_of.get(job.get("owner_id")) if job.get("owner_kind") == "pbs" else None
        kind = job.get("kind")
        if host is None or kind not in _DUTY_KINDS or (host, job.get("store")) not in ctx.ds_modes:
            continue
        if not job.get("enabled", True) or not str(job.get("schedule") or "").strip():
            continue
        if MARK in str(job.get("comment") or ""):
            continue
        ident = (host, kind, str(job.get("job_id")))
        if ident in seen:  # one PBS registered twice lists its jobs twice
            continue
        seen.add(ident)
        counts = found.setdefault((host, job["store"]), {})
        counts[kind] = counts.get(kind, 0) + 1
    rows: list[Check] = []
    for (host, store), counts in sorted(found.items()):
        mode = ctx.ds_modes[(host, store)]
        if mode not in ("dry_run", "active"):
            continue
        parts = _join(t(f"readiness.duties_{kind}", count=n) for kind, n in counts.items())
        label = _label(ctx, host, store)
        active = mode == "active"
        rows.append(
            Check(
                f"foreign_duties:{host}/{store}",
                False if active else None,
                t("readiness.foreign_duties_row", store=label),
                t(
                    "readiness.foreign_duties_active" if active else "readiness.foreign_duties_dry",
                    list=parts,
                    mark=MARK,
                ),
                t("readiness.fix_foreign_duties", mark=MARK) if active else "",
                info=not active,
            )
        )
    if rows:
        # A clean ACTIVE datastore keeps its ✓ row beside the findings of another datastore.
        for (host, store), mode in sorted(ctx.ds_modes.items()):
            if mode == "active" and (host, store) not in found:
                rows.append(
                    Check(
                        f"foreign_duties:{host}/{store}",
                        True,
                        t("readiness.foreign_duties_row", store=_label(ctx, host, store)),
                        t("readiness.foreign_duties_clean"),
                        "",
                    )
                )
        return sorted(rows, key=lambda c: c.key)
    if not any(m in ("dry_run", "active") for m in ctx.ds_modes.values()):
        return [Check("foreign_duties", None, title, t("readiness.foreign_duties_no_ds"), "", info=True)]
    return [Check("foreign_duties", True, title, t("readiness.foreign_duties_none"), "")]


def _pve_prunes(ctx: Context, rd: _Reader) -> list[Check]:
    """Drift guard (task 9c, A8): a PVE storage or backup job of this cluster that (still or again) carries a
    retention for an ACTIVE datastore - PVE prunes there after every backup, past Backup Sentinel. From stored data
    (the cluster sync), no PVE call. A namespace set to "do not prune" is named: PVE prunes it anyway."""
    title = t("readiness.pve_prunes_title")
    active = {k for k, m in ctx.ds_modes.items() if m == "active"}
    if not active:
        return [Check("pve_prunes", None, title, t("readiness.pve_prunes_none_active"), "", info=True)]
    rows = []
    for item in ctx.pve:
        if (item["host"], item["store"]) not in active:
            continue
        detail = t("readiness.pve_prunes_detail")
        if item.get("said"):
            detail += " " + item["said"]
        if (ctx.ns_rows.get((item["host"], item["store"], item["ns"])) or {}).get("no_prune"):
            detail += " " + t("readiness.pve_prunes_no_prune", ns=_ns_label(item["ns"]))
        rows.append(
            Check(
                f"pve_prunes:{item['host']}/{item['store']}/{item['ns']}:{item['what']}",
                None if item.get("unknown") else False,
                t(
                    "readiness.pve_prunes_row",
                    store=_label(ctx, item["host"], item["store"]),
                    what=item["what"],
                    keep=item["keep"],
                ),
                detail,
                t("pve_prune.fix"),
            )
        )
    return rows or [Check("pve_prunes", True, title, t("readiness.pve_prunes_ok"), "")]


def _emergency(ctx: Context, rd: _Reader | None) -> list[Check]:
    """Per active datastore: the namespaces WITHOUT an emergency prune job (info: if Backup Sentinel dies nothing
    prunes there) and those whose job is wanted but absent on the PBS (missing). Per active datastore and per one still being handed back (open emergency rows): each
    emergency job not pushed for more than 2 days (missing; during a global stop an info row instead - the
    jobs are not pushed then on purpose). From the database only."""
    from app.services.conductor import emergency  # (it reaches the executor, which imports this module)

    title = t("readiness.emergency_title")
    datastores = emergency.watched(ctx.ds_modes, ctx.ds_modes)
    if not datastores:
        return [Check("emergency", None, title, t("readiness.emergency_none_active"), "", info=True)]
    now = emergency._now()
    stopped = emergency.stopped(now)
    rows: list[Check] = []
    inputs = emergency.inputs() if any(ctx.ds_modes.get(k) == "active" for k in datastores) else None  # once
    for host, store in datastores:
        key = f"emergency:{host}/{store}"
        label = _label(ctx, host, store)
        if ctx.ds_modes.get((host, store)) == "active":
            for ns, reason, params in emergency.uncovered_rows(host, store, inputs):
                rows.append(
                    Check(
                        f"{key}/{ns}",
                        False,
                        t("readiness.emergency_uncovered", ns=_ns_label(ns), store=label,
                          reason=t(f"readiness.emergency_reason_{reason}", **params)),
                        t("readiness.emergency_uncovered_detail"),
                        "",
                        info=True,
                    )
                )  # fmt: skip
            for ns in emergency.missing(host, store, inputs):
                rows.append(
                    Check(
                        f"{key}/{ns}:missing",
                        False,
                        t("readiness.emergency_missing", ns=_ns_label(ns), store=label),
                        t("readiness.emergency_missing_detail"),
                        t("readiness.fix_emergency_missing"),
                    )
                )
        late = emergency.stale(host, store, now)
        if late and stopped:
            rows.append(
                Check(f"{key}:stopped", False, t("readiness.emergency_stopped", store=label),
                      t("readiness.emergency_stopped_detail"), "", info=True)
            )  # fmt: skip
            continue
        for ns, sched in late:
            rows.append(
                Check(
                    f"{key}/{ns}:stale",
                    False,
                    t("readiness.emergency_stale", ns=_ns_label(ns), store=label),
                    t("readiness.emergency_stale_detail", schedule=sched),
                    t("readiness.fix_emergency_stale"),
                )
            )
    return rows or [Check("emergency", True, title, t("readiness.emergency_ok"), "")]


def emergency_open(cluster_id: int, places: Collection[tuple[str, str, str]] | None = None) -> list[Check]:
    """What the tab "Betrieb" still warns about once the cluster's hand-back is closed ("Kein Zurück"): the
    emergency prune jobs that are wanted but absent and those not pushed for more than 2 days - never the
    notes (a namespace that gets no job on purpose). `places`: the cluster's own (host, store, namespace);
    a namespace of another cluster on a shared datastore is left out (unknown places, or none on that
    datastore: nothing is left out). From the database only."""
    rows = []
    for check in _emergency(_load(cluster_id), None):
        if check.ok is not False or check.info:
            continue
        # key: "emergency:<host>/<store>/<ns>:missing|stale" (a namespace may hold slashes, never a colon)
        host, _, rest = check.key.partition(":")[2].rpartition(":")[0].partition("/")
        store, _, ns = rest.partition("/")
        here = None if places is None else {p[2] for p in places if p[:2] == (host, store)}
        if here and ns not in here:
            continue
        rows.append(check)
    return rows


_CHECKS: dict[str, Callable[[Context, _Reader], list[Check]]] = {
    "pbs_reachable": _pbs_reachable,
    "pbs_tasks": _pbs_tasks,
    "pve_running": _pve_running,
    "guest_targets": _guest_targets,
    "modes": _modes,
    "verify_ready": _verify_ready,
    "versions": _versions,
    "pve_rights": _pve_rights,
    "pbs_rights": _pbs_rights,
    "storage_keep": _storage_keep,
    "offsite": _offsite,
    "foreign_jobs": _foreign_jobs,
    "foreign_duties": _foreign_duties,
    "emergency": _emergency,
    "pve_prunes": _pve_prunes,
}


_CHECKS["pbs_unregistered"] = _pbs_unregistered


def _protected_copy(ctx: Context, rd: _Reader | None) -> list[Check]:
    """Protection of the offsite copies, notes only (never counted, nothing blocked), nothing when all is
    well: per offsite group the snapshots protected at the source without an offsite copy (Backup Sentinel does not
    fetch them; "i" while the offsite datastore is in dry run, a warning when active), an offsite group fed
    from more than one source (its protection is not managed) and copies protected by an own protect of
    unknown outcome whose source is no longer protected (they stay)."""
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    rows = []
    for label, count, newest, mode in sorted(ctx.protected_no_copy, key=lambda r: (r[2], r[0])):
        rows.append(
            Check(
                f"protected_copy:{label}",
                False if mode == "active" else None,
                t("readiness.protected_copy_row", guest=label, count=count,
                  time=newest.astimezone(tz).strftime("%d.%m.%Y %H:%M")),
                t("readiness.protected_copy_detail"),
                "",
                info=True,
            )
        )  # fmt: skip
    for group, shown in sorted(ctx.protection_ambiguous):
        rows.append(Check(f"protected_copy:{group}:ambiguous", None, t("readiness.protected_copy_ambiguous",
                          group=shown), t("readiness.protected_copy_ambiguous_detail"), "", info=True))  # fmt: skip
    for label, count in sorted(ctx.protection_unknown):
        rows.append(Check(f"protected_copy:{label}:unknown", None, t("readiness.protected_copy_unknown", guest=label,
                          count=count), t("readiness.protected_copy_unknown_detail"), "", info=True))  # fmt: skip
    return rows


_CHECKS["protected_copy"] = _protected_copy


def _shared_group(ctx: Context, rd: _Reader | None) -> list[Check]:
    """A VMID that a guest of another cluster backs up (or copies) into the same namespace as a guest of this
    one: both write one group, which is pruned by the stricter of their rules. Notes only, one per guest of
    this cluster; nothing when no group is shared."""
    from app.services.conductor import observer  # (the observer's modules reach this one)

    connections = db.list_pbs_connections()
    found = page.retention_guests(proposal_store.pbs_hosts(connections), db.list_conductor_routes())
    tips = page.shared_tips(ctx.cluster["id"], found, pbs_topology.display_names(connections))
    if not tips:
        return []
    labels = {
        v["vmid"]: f"{v.get('name') or ''} {observer._group(v)}".strip()
        for v in db.list_cluster_guests(ctx.cluster["id"])
    }
    return [
        Check(f"shared_group:{vmid}", False, t("readiness.shared_group_row", guest=labels.get(vmid, str(vmid))),
              tips[vmid].replace("\n", " "), t("readiness.shared_group_fix"), info=True)
        for vmid in sorted(tips)
    ]  # fmt: skip


_CHECKS["shared_group"] = _shared_group


def _protection_fields(notes: _Protection) -> dict[str, Any]:
    return {
        "protected_no_copy": notes.no_copy,
        "protection_ambiguous": notes.ambiguous,
        "protection_unknown": notes.unknown,
    }


@dataclass(frozen=True)
class _Protection:
    no_copy: tuple[tuple[str, int, datetime, str], ...] = ()
    ambiguous: tuple[tuple[str, str], ...] = ()  # (the group's place as the row's key, the same with the guest)
    unknown: tuple[tuple[str, int], ...] = ()


def protection_notes(cluster_id: int, names: Mapping[int, str]) -> _Protection:
    """What `_protected_copy` shows for one cluster, from the last tick (nothing before the first one)."""
    from app.services.conductor import engine, planner  # (lazy, like the observer in _load)

    last = engine.last()
    if last is None:
        return _Protection()
    state = last[0].state
    modes = {d.key: d.mode for d in state.datastores}

    def label(vmid: int) -> str:
        return f"{names[vmid]} ({vmid})" if names.get(vmid) else str(vmid)

    mine = [c for c in state.copies if c.cluster_id == cluster_id]

    def guests(key: Any) -> str:  # every guest of this cluster copied into the group, by name
        found = sorted({names[c.vmid] for c in mine if c.offsite == key and names.get(c.vmid)})
        return guest_names.shown(", ".join(found) or None, key[3])

    return _Protection(
        no_copy=tuple(
            (label(f.copy.vmid), f.count, f.newest, modes.get(f.copy.offsite[:2], "off"))
            for f in planner.protected_without_copy(state)
            if f.copy.cluster_id == cluster_id
        ),
        ambiguous=tuple(
            ("/".join(p for p in key if p), " | ".join(p for p in key[:3] if p) + ": " + guests(key))
            for key in planner.ambiguous_offsite(state)
            if any(c.offsite == key for c in mine)
        ),
        unknown=tuple((label(c.vmid), n) for c, n in planner.unknown_protections(state) if c.cluster_id == cluster_id),
    )


def _guarded(kind: str, ctx: Context, rd: _Reader) -> list[Check]:
    with quiet_reads():
        try:
            return _CHECKS[kind](ctx, rd)
        except Exception as exc:
            logger.warning("Readiness check %s failed: %s", kind, exc)
            return [_unknown(kind, t(f"readiness.kind_{kind}"), exc)]


def run_checks(ctx: Context) -> list[Check]:
    """Every check, in the shown order, run in parallel under one deadline. A
    check that fails by itself becomes one "could not be determined" row of its
    kind; one that is not done in time says so."""
    reader = _Reader()
    kinds = [*DRY_RUN, *INFO, *ACTIVE]
    pool = ThreadPoolExecutor(POOL)
    futures = {k: pool.submit(contextvars.copy_context().run, _guarded, k, ctx, reader) for k in kinds}
    done, _late = wait(futures.values(), timeout=DEADLINE)
    pool.shutdown(wait=False, cancel_futures=True)
    rows: list[Check] = []
    for kind, future in futures.items():
        if future in done:
            rows += future.result()
        else:
            rows.append(_unk(kind, t(f"readiness.kind_{kind}"), t("readiness.why_deadline")))
    return rows


# --- loading what the checks need, and the cache ---------------------------------------------


def _load(cluster_id: int) -> Context:
    from app.services.conductor import observer

    cluster = next(c for c in db.list_clusters() if c["id"] == cluster_id)
    settings = db.get_conductor_cluster(cluster_id)
    connections = db.list_pbs_connections()
    names = pbs_topology.display_names(connections)
    host_of = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
    topology = topology_store.load(cluster_id)

    order: list[str] = []
    stores: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for column in topology.get("columns", []):
        for group in column:
            host = host_of.get(group.get("conn_id")) or next(
                (h for h in sorted(host_of.values()) if names.get(h) == group.get("server")), None
            )
            host = host or str(group.get("server") or "")
            if host not in order:
                order.append(host)
            labels.setdefault(host, str(group.get("server") or names.get(host) or host))
            stores.setdefault(host, [])
            stores[host] += [s["store"] for s in group["stores"] if s["store"] not in stores[host]]

    vm_rows = db.list_cluster_guests(cluster_id)
    plans, targets = page.load_plans(cluster_id, vm_rows, settings)
    used = {settings.get("default_offsite_route")} | {p.route_id for p in plans.values()}
    route_rows = proposal_store.cluster_routes(cluster_id, used, connections, targets, db.list_conductor_routes())
    for r in route_rows:
        for host in (r["src_host"], r["dst_host"]):
            if host not in order:
                order.append(host)
            stores.setdefault(host, [])

    pbs = tuple(
        Pbs(
            host,
            labels.get(host) or names.get(host) or host,
            tuple(dict(c) for c in connections if host_of[c["id"]] == host),
            tuple(stores.get(host, ())),
        )
        for host in order
    )
    modes = {(d["pbs_host"], d["store"]): d["mode"] for d in db.list_conductor_datastores()}
    diagram = {(host, s) for host, ss in stores.items() for s in ss}
    ds_modes = {key: modes.get(key, "off") for key in diagram if any(p.host == key[0] for p in pbs)}
    pbs_names = {p.host: p.name for p in pbs}
    return Context(
        cluster=dict(cluster),
        mode=settings["mode"],
        nodes=tuple(n["name"] for n in db.list_nodes(cluster_id) if n["status"] == "online"),
        pbs=pbs,
        pbs_storages=tuple(sorted({tg["storage_id"] for tg in targets})),
        fleecing=tuple(sorted({p.fleecing for p in plans.values() if p.backup and p.fleecing})),
        routes=tuple(
            {**r, "label": page.route_label(r, {h: pbs_names.get(h, h) for h in (r["src_host"], r["dst_host"])})}
            for r in route_rows
        ),
        ds_modes=ds_modes,
        guests=len(vm_rows),
        problems=tuple(
            (f"{row['name']} ({row['vmid']})" if row.get("name") else str(row["vmid"]), plans[row["vmid"]].problem)
            for row in vm_rows
            if plans[row["vmid"]].problem
        ),
        vmids=frozenset(row["vmid"] for row in vm_rows),
        jobs=tuple(db.list_scheduled_jobs(cluster_id)),
        not_ready=frozenset(observer.verify_not_ready()),
        observed=cluster_id in observer.observed_clusters(),
        ns_rows={(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()},
        roots=frozenset(proposal_store.pull_targets()),
        pve=_pve_items(cluster_id, [k for k, m in ds_modes.items() if m == "active"]),
        direct=frozenset(
            (host, store, ns)
            for (host, store), mode in ds_modes.items()
            if mode == "active"
            for ns in _guest_places(host, store).direct
        ),
        **_protection_fields(protection_notes(cluster_id, {row["vmid"]: row.get("name") or "" for row in vm_rows})),
    )


_clock = _time.monotonic
_lock = threading.Lock()
_cache: dict[tuple[int, str], tuple[float, list[Check]]] = {}
_inflight: dict[tuple[int, str], Future] = {}


def reset() -> None:
    with _lock:
        _cache.clear()
        _inflight.clear()
        _ds_cache.clear()


def check_cluster(cluster_id: int, *, fresh: bool = False) -> list[Check]:
    """The checklist of one cluster: cached for a minute per language (the texts
    are translated), `fresh` reads again. Concurrent callers of one cluster and
    language share one computation."""
    key = (cluster_id, get_language())
    with _lock:
        hit = _cache.get(key)
        if hit and not fresh and _clock() - hit[0] < CACHE_TTL:
            return hit[1]
        waiting = _inflight.get(key)
        if waiting is None:
            _inflight[key] = mine = Future()
    if waiting is not None:
        return waiting.result()
    try:
        checks = run_checks(_load(cluster_id))
    except BaseException as exc:
        with _lock:
            _inflight.pop(key, None)
        mine.set_exception(exc)
        raise
    with _lock:
        _cache[key] = (_clock(), checks)
        _inflight.pop(key, None)
    mine.set_result(checks)
    return checks


# --- what the template shows ------------------------------------------------------------------

_STATE = {True: ("ok", "✓"), False: ("missing", "✗"), None: ("unknown", "?")}
_INFO_STATE = ("info", "i")


def view(checks: list[Check]) -> dict[str, Any]:
    """Groups with their rows and the one-line summary (a check counts as ready
    when all its rows are ready). Per group the ready rows are `done` (shown as
    one folded line), the rest `open`; informational rows are notes, never counted."""
    groups = []
    for gid, kinds in (("dry_run", (*DRY_RUN, *INFO)), ("active", ACTIVE)):
        rows, by_kind = [], {}
        for check in checks:
            if check.kind not in kinds:
                continue
            state, mark = _INFO_STATE if check.info and check.ok is None else _STATE[check.ok]
            rows.append(
                {
                    "state": state,
                    "mark": mark,
                    "word": t(f"readiness.state_{state}"),
                    "title": check.title,
                    "detail": check.detail,
                    "fix": check.fix,
                    "raw": check.raw,
                    "note": check.info,  # a note never marks the tab (static/js/readiness-box.js)
                }
            )
            if check.kind not in INFO and not check.info:
                by_kind[check.kind] = by_kind.get(check.kind, True) and check.ok is True
        done = [r for r in rows if r["state"] == "ok"]
        groups.append(
            {
                "id": gid,
                "title": t(f"readiness.group_{gid}"),
                "rows": rows,
                "open": [r for r in rows if r["state"] != "ok"],
                "done": done,
                "done_label": t("readiness.done_one" if len(done) == 1 else "readiness.done_other", count=len(done)),
                "ready": sum(by_kind.values()),
                "total": len(by_kind),
            }
        )
    dry, active = groups
    summary = t(
        "readiness.summary",
        dry_ok=dry["ready"],
        dry_total=dry["total"],
        active_ok=active["ready"],
        active_total=active["total"],
    )
    return {"groups": groups, "summary": summary}


# --- one datastore: the checklist of its takeover (switching it to active) -------------------------

# No minimum time in dry run before "Aktiv schalten" (the operator removed the 24 h minimum on 2026-11-29): the
# datastore must be in dry run; looking at the dry run first is advice, not a gate.
MIN_DRY_RUN_HOURS = 0
OWN_JOB_PREFIX = "bs-"  # (pbs_write.OWN_JOB_PREFIX) a job of Backup Sentinel's own: this id prefix AND the mark
# The rows of a datastore's checklist, in the shown order.
DATASTORE = (
    "ds_reachable",
    "ds_version",
    "ds_tasks",
    "ds_rights",
    "ds_maintenance",
    "ds_dry_run",
    "ds_jobs",
    "ds_retention",
)
# The token's privileges a conducted datastore needs, and the one built-in role that has them (A4).
DS_PRIVILEGES = ("Datastore.Modify", "Datastore.Verify")
TASK_PRIVILEGES = ("Sys.Audit",)
DS_ROLE = "DatastoreAdmin"


@dataclass(frozen=True)
class NsPlan:
    """One namespace of the datastore at takeover: what today's prune jobs keep there, what Backup Sentinel would
    keep (per cadence: daily and weekly guests, or the offsite copies of a namespace a sync writes into),
    and what the takeover does (`adopt`: "keep" = the jobs' keep values become the daily and weekly rows,
    "no_prune" = "do not prune", "" = Backup Sentinel's own setting stays)."""

    ns: str
    pull: bool
    today: job_retention.Today
    sentinel: tuple[tuple[str, dict[str, int]], ...]  # (kind, resolved retention; {} = prunes nothing)
    own: bool  # Backup Sentinel has a setting of its own for the namespace
    adopt: str
    stricter: bool
    overrides: int  # guests of the namespace with a retention of their own (not compared)
    valid: bool = True  # every resolved retention is a valid keep set (or "do not prune")
    # What "keep" adopts: today's jobs of the namespace; for a pull root, the most generous over the root and
    # every sub-namespace that follows it.
    adopt_keep: Mapping[str, int] = field(default_factory=dict)
    # A sub-namespace of a pull root (no guest backs up into it): its offsite copies are pruned by the nearest
    # root's offsite retention, so `sentinel` is that one and the comparison is against it.
    follows: str = ""
    strict_guests: tuple[str, ...] = ()  # "guest: own retention instead of today's" (information)
    # (PVE storage/job, its keep, the simulated "who decides" sentences per cadence) pruning here too (task 9c)
    pve: tuple[tuple[str, Mapping[str, int], tuple[str, ...]], ...] = ()


def confirm_token(store: str, ns: str) -> str:
    """What the confirm box posts (`confirm_stricter`) to accept a stricter retention of exactly this namespace."""
    return f"{store}/{ns}"


@dataclass(frozen=True)
class Inspection:
    """What the takeover of one datastore needs, read in one go: the checklist and the inventory it was
    computed from (the jobs that will be disabled, the GC schedule that will be removed, the namespaces)."""

    host: str
    store: str
    checks: list[Check]
    conn: Mapping[str, Any] | None = None
    prune_jobs: tuple[dict[str, Any], ...] = ()  # enabled and scheduled foreign prune jobs of the store
    verify_jobs: tuple[dict[str, Any], ...] = ()  # scheduled foreign verify jobs of the store
    left_off: tuple[tuple[str, str], ...] = ()  # (kind, id) of foreign jobs already off: not touched
    gc_schedule: str | None = None
    namespaces: tuple[NsPlan, ...] = ()
    mode: str = "off"
    dry_run_since: datetime | None = None
    active_since: datetime | None = None
    open_takeover: tuple[dict[str, Any], ...] = field(default=())

    def blocking(self, confirmed: Iterable[str] = ()) -> list[Check]:
        """The rows that refuse the takeover: every ✗ and ? that is not a note, except a stricter retention
        the admin confirmed for exactly that namespace."""
        ok = set(confirmed)
        return [c for c in self.checks if c.ok is not True and not c.info and not (c.confirm and c.confirm in ok)]


def _own_job(job: Mapping[str, Any]) -> bool:
    return str(job.get("id") or "").startswith(OWN_JOB_PREFIX) and str(job.get("comment") or "").startswith(MARK)


def _disabled(job: Mapping[str, Any]) -> bool:
    value = job.get("disable")
    return value not in (None, False, 0, "0", "", "false")


def _ns_label(ns: str) -> str:
    return ns or t("conductor.ns_root")


def keep_text(keep: Mapping[str, int] | None) -> str:
    """A retention in words: "keep-daily 30, keep-monthly 6" as the grid labels say it."""
    if not keep:
        return t("readiness.ds_keeps_all")
    return ", ".join(f"{t('conductor.' + k)} {v}" for k, v in keep.items())


def today_text(now: job_retention.Today) -> str:
    if now.kind == job_retention.NONE:
        return t("readiness.ds_no_prune_job")
    if now.kind == job_retention.ALL:
        return t("readiness.ds_job_keeps_all", jobs=", ".join(now.jobs))
    return f"{keep_text(now.keep)} ({', '.join(now.jobs)})"


@dataclass
class _Guests:
    """The guests (all clusters) that back up into the datastore, per namespace."""

    direct: set[str] = field(default_factory=set)  # namespaces some guest backs up into
    overrides: dict[str, list[tuple[str, dict[str, int]]]] = field(default_factory=dict)  # ns -> (guest, own keep)


def _guest_places(host: str, store: str) -> _Guests:
    from app.services.conductor import observer  # (the observer's modules reach this one)

    found = _Guests()
    hosts = proposal_store.pbs_hosts()
    routes = {r["id"]: r for r in db.list_conductor_routes()}
    for cluster in db.list_clusters():
        rows = db.list_cluster_guests(cluster["id"])
        names = {r["vmid"]: (f"{r['name']} ({r['vmid']})" if r.get("name") else str(r["vmid"])) for r in rows}
        plans, targets = page.load_plans(cluster["id"], rows)
        by_storage = {tg["storage_id"]: tg for tg in targets}
        for vmid, plan in plans.items():
            target = by_storage.get(plan.storage) if plan.backup and plan.storage else None
            if not target:
                continue
            place = (proposal_store.target_host(target, hosts), target["datastore"], str(target.get("namespace") or ""))
            # the guest's offsite copy in this datastore, with a retention of its own there
            route = routes.get(plan.route_id) if plan.retention_offsite_override else None
            copy = observer._offsite((*place, ""), route) if route else None
            if copy is not None and copy[:2] == (host, store):
                found.overrides.setdefault(copy[2], []).append((names[vmid], dict(plan.retention_offsite_override)))
            if place[:2] != (host, store):
                continue
            found.direct.add(place[2])
            if plan.retention_override:
                found.overrides.setdefault(place[2], []).append((names[vmid], dict(plan.retention_override)))
    return found


def _plan_namespace(
    ns: str,
    pull: bool,
    jobs: list[dict[str, Any]],
    ns_row: Mapping[str, Any] | None,
    pbs_row: Mapping[str, Any] | None,
    app: Mapping[str, Any],
    overrides: int,
) -> NsPlan:
    now = job_retention.today(jobs, ns)
    kinds = ("offsite",) if pull else ("daily", "weekly")
    resolved = tuple(
        (
            kind,
            dict(chain.resolve_retention(None, None if pull else kind, ns_row, pbs_row, app, pull_target=pull) or {}),
        )
        for kind in kinds
    )
    valid = all(
        not keep or all(k in job_retention.KEEP_KEYS and isinstance(v, int) and v >= 1 for k, v in keep.items())
        for _kind, keep in resolved
    )
    own = bool(ns_row and (ns_row.get("retention_daily") or ns_row.get("retention_weekly") or ns_row.get("no_prune")))
    if not own:
        adopt = "keep" if now.kind == job_retention.KEEP else "no_prune"
        # Several jobs: their merged values are no rule any of them applies (PBS's prune is not monotone), so the
        # merge is checked against them; a loss needs the explicit confirmation like a stricter own setting.
        strict = adopt == "keep" and job_retention.stricter(now, now.keep)
        return NsPlan(ns, pull, now, resolved, False, adopt, strict, overrides, valid, adopt_keep=dict(now.keep))
    strict = any(job_retention.stricter(now, keep) for _kind, keep in resolved)
    return NsPlan(ns, pull, now, resolved, True, "", strict, overrides, valid)


def _under(ns: str, root: str) -> bool:
    return (root == "" and ns != "") or ns.startswith(root + "/")


def _plan_all(
    names: Iterable[str],
    jobs: list[dict[str, Any]],
    rows: Mapping[str, Mapping[str, Any]],
    roots: set[str],
    guests: _Guests,
    pbs_row: Mapping[str, Any] | None,
    app: Mapping[str, Any],
) -> tuple[NsPlan, ...]:
    """Every namespace's plan. A pull root adopts (when it has no setting of its own) the most generous
    retention over itself and the sub-namespaces that follow it; a follower is compared with what its root
    will keep afterwards."""
    names = sorted(names)
    plans = {
        ns: _plan_namespace(ns, ns in roots, jobs, rows.get(ns), pbs_row, app, len(guests.overrides.get(ns, [])))
        for ns in names
    }
    follows: dict[str, str] = {}
    for ns in names:
        above = [r for r in roots if r in plans and _under(ns, r)]
        if ns not in roots and ns not in guests.direct and above:
            follows[ns] = max(above, key=len)
    after: dict[str, dict[str, int]] = {}
    for root in [r for r in names if r in roots]:
        plan = plans[root]
        if plan.own:
            after[root] = dict(plan.sentinel[0][1])
            continue
        pruned = [f for f, r in follows.items() if r == root and not (rows.get(f) or {}).get("no_prune")]
        sources = [plan.today] + [plans[f].today for f in pruned]
        merged = job_retention.merge(sources)
        keep = dict(merged.keep) if merged.kind == job_retention.KEEP else {}
        # The merge is checked against EACH source (PBS's prune is not monotone: a higher value or one more
        # option can delete a snapshot a source's own job keeps); a loss is "stricter" and needs the confirmation.
        strict = bool(keep) and any(job_retention.stricter(src, keep) for src in sources)
        plans[root] = replace(plan, adopt="keep" if keep else "no_prune", adopt_keep=keep, stricter=strict)
        after[root] = keep
    for ns, root in follows.items():
        # Every group of a follower is pruned by the root's offsite retention (observer `_retention`), unless the
        # follower itself is set to "do not prune". It gets no rows of its own at takeover: its root's count.
        mine = {} if (rows.get(ns) or {}).get("no_prune") else after[root]
        plans[ns] = replace(
            plans[ns],
            follows=root,
            adopt="",
            adopt_keep={},
            sentinel=(("offsite", mine),),
            stricter=job_retention.stricter(plans[ns].today, mine),
        )
    for ns, plan in plans.items():
        strict = [
            t("readiness.ds_guest_stricter", guest=name, keep=keep_text(keep), today=today_text(plan.today))
            for name, keep in guests.overrides.get(ns, [])
            if job_retention.stricter(plan.today, keep)
        ]
        if strict:
            plans[ns] = replace(plan, strict_guests=tuple(strict))
    return tuple(plans[ns] for ns in names)


def _ns_check(store: str, plan: NsPlan) -> Check:
    key = f"ds_retention:{plan.ns}"
    title = t("readiness.ds_retention_title", ns=_ns_label(plan.ns))
    today = today_text(plan.today)
    mine = "; ".join(f"{t('conductor.ret_' + kind)}: {keep_text(keep)}" for kind, keep in plan.sentinel)
    if not plan.valid:
        return Check(
            key, False, title, t("readiness.ds_retention_invalid", sentinel=mine), t("readiness.fix_retention")
        )
    if plan.follows:
        follow = t("readiness.ds_follows", root=_ns_label(plan.follows), keep=keep_text(plan.sentinel[0][1]))
        if plan.stricter:
            return Check(
                key, False, title, t("readiness.ds_stricter", today=today, sentinel=follow), t("readiness.fix_stricter"),
                confirm=confirm_token(store, plan.ns),
            )  # fmt: skip
        return Check(key, True, title, t("readiness.ds_retention_ok", today=today, sentinel=follow), "")
    if plan.adopt == "keep" and plan.stricter:
        return Check(
            key, False, title, t("readiness.ds_adopt_stricter", today=today, keep=keep_text(plan.adopt_keep)),
            t("readiness.fix_adopt_stricter"), confirm=confirm_token(store, plan.ns),
        )  # fmt: skip
    if plan.adopt == "keep" and plan.pull and dict(plan.adopt_keep) != dict(plan.today.keep):
        return Check(key, True, title, t("readiness.ds_adopt_root", keep=keep_text(plan.adopt_keep)), "")
    if plan.adopt == "keep":
        return Check(key, True, title, t("readiness.ds_adopt_keep", today=today), "")
    if plan.adopt == "no_prune":
        return Check(key, True, title, t("readiness.ds_adopt_no_prune", today=today), "")
    if plan.stricter:
        return Check(
            key,
            False,
            title,
            t("readiness.ds_stricter", today=today, sentinel=mine),
            t("readiness.fix_stricter"),
            confirm=confirm_token(store, plan.ns),
        )
    return Check(key, True, title, t("readiness.ds_retention_ok", today=today, sentinel=mine), "")


def _rights_row(store: str, conn: Mapping[str, Any], rd: _Reader) -> Check:
    title = t("readiness.ds_rights_title")
    path = f"/datastore/{store}"
    try:
        missing = _missing_rights(
            [(path, DS_PRIVILEGES), ("/system/tasks", TASK_PRIVILEGES)],
            lambda p: rd.pbs(conn, "/access/permissions", {"path": p}),
        )
    except APIError as exc:
        return _unknown("ds_rights", title, exc)
    token = str(conn.get("api_token_id") or "?")
    if missing:
        return Check(
            "ds_rights",
            False,
            title,
            t("readiness.rights_missing", list=_list_missing(missing)),
            t("readiness.fix_ds_role", role=DS_ROLE, path=path, token=token),
        )
    return Check("ds_rights", True, title, t("readiness.ds_rights_ok", path=path, token=token, role=DS_ROLE), "")


def _dry_run_row(row: Mapping[str, Any], now: datetime) -> Check:
    title = t("readiness.ds_dry_run_title")
    mode = row.get("mode") or "off"
    since = row.get("dry_run_since")
    if mode == "active":
        return Check("ds_dry_run", False, title, t("readiness.ds_already_active"), "")
    if mode != "dry_run":
        return Check("ds_dry_run", False, title, t("readiness.ds_not_dry_run"), t("readiness.fix_dry_run"))
    # no minimum time (operator, 2026-11-29); a datastore put into dry run before the start was recorded has none
    hours = int((now - since).total_seconds() // 3600) if since is not None else 0
    return Check("ds_dry_run", True, title, t("readiness.ds_dry_run_ok", hours=hours), "")


def _store_rows(rows: Any, store: str) -> list[dict[str, Any]]:
    return [
        dict(r) for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and r.get("store") == store
    ]


def inspect_datastore(pbs_host: str, store: str, now: datetime | None = None) -> Inspection:
    """Read what the takeover of (pbs_host, store) needs and check it (GET requests only, each once, short
    timeouts; a read that fails makes its row "could not be determined"). The checks are made through the
    connection the executor will use (`executor.connection_for`)."""
    from app.services.conductor import executor  # (executor imports this module)

    now = now or datetime.now(UTC)
    with quiet_reads():
        return _inspect(pbs_host, store, now, executor.connection_for(pbs_host))


def _inspect(host: str, store: str, now: datetime, conn: Mapping[str, Any] | None) -> Inspection:
    # One overall deadline for every read (like `run_checks`): a read due after it is not made and its row is
    # "could not be determined" - never ✓; any such row blocks the takeover.
    rd = _Reader(_time.monotonic() + DS_DEADLINE)
    row = db.get_conductor_datastore(host, store)
    base = {
        "mode": row.get("mode") or "off",
        "dry_run_since": row.get("dry_run_since"),
        "active_since": row.get("active_since"),
        "open_takeover": tuple(db.list_takeover(host, store)),
    }
    checks: list[Check] = []
    title = t("readiness.ds_reachable_title")
    if conn is None:
        checks.append(Check("ds_reachable", False, title, t("readiness.no_pbs_token"), t("readiness.fix_pbs_reach")))
        checks.append(_dry_run_row(row, now))
        return Inspection(host, store, checks, **base)
    try:
        info = rd.pbs(conn, "/version")
    except _Late as exc:
        checks.append(_unknown("ds_reachable", title, exc))
        checks.append(_dry_run_row(row, now))
        return Inspection(host, store, checks, conn=conn, **base)
    except APIError as exc:
        why = _why(exc)
        checks.append(Check("ds_reachable", False, title, str(why), t("readiness.fix_pbs_reach"), why.raw))
        checks.append(_dry_run_row(row, now))
        return Inspection(host, store, checks, conn=conn, **base)
    version = info.get("version") if isinstance(info, dict) else None
    token = str(conn.get("api_token_id") or "?")
    checks.append(
        Check("ds_reachable", True, title, t("readiness.pbs_reachable_ok", version=version or "?", token=token), "")
    )
    checks.append(_version_row("ds_version", t("readiness.ds_version_title"), info, MIN_PBS, "readiness.version_pbs"))
    tasks_title = t("readiness.ds_tasks_title")
    try:
        allowed = rd.tasks_allowed(conn)
        checks.append(
            Check("ds_tasks", True, tasks_title, t("readiness.pbs_tasks_ok"), "")
            if allowed
            else Check("ds_tasks", False, tasks_title, t("readiness.pbs_tasks_missing"), t("readiness.fix_audit_role"))
        )
    except APIError as exc:
        checks.append(_unknown("ds_tasks", tasks_title, exc))
    checks.append(_rights_row(store, conn, rd))

    quoted = parse.quote(store, safe="")
    maint_title = t("readiness.ds_maintenance_title")
    gc_schedule: str | None = None
    try:
        config = rd.pbs(conn, f"/config/datastore/{quoted}")
        if not isinstance(config, dict):
            raise APIError(t("readiness.bad_answer"))
        gc_schedule = str(config.get("gc-schedule") or "").strip() or None
        maintenance = str(config.get("maintenance-mode") or "").strip()
        checks.append(
            Check("ds_maintenance", False, maint_title, t("readiness.ds_maintenance_on", mode=maintenance), "")
            if maintenance
            else Check("ds_maintenance", True, maint_title, t("readiness.ds_maintenance_off"), "")
        )
        config_ok = True
    except APIError as exc:
        checks.append(_unknown("ds_maintenance", maint_title, exc))
        config_ok = False
    checks.append(_dry_run_row(row, now))

    jobs_title = t("readiness.ds_jobs_title")
    try:
        prune_rows = _store_rows(rd.pbs(conn, "/config/prune"), store)
        verify_rows = _store_rows(rd.pbs(conn, "/config/verify"), store)
    except APIError as exc:
        checks.append(_unknown("ds_jobs", jobs_title, exc))
        return Inspection(host, store, checks, conn=conn, gc_schedule=gc_schedule, **base)
    foreign_prune = [j for j in prune_rows if not _own_job(j)]
    foreign_verify = [j for j in verify_rows if not _own_job(j)]
    prune = [j for j in foreign_prune if not _disabled(j) and str(j.get("schedule") or "").strip()]
    verify = [j for j in foreign_verify if str(j.get("schedule") or "").strip()]
    # Jobs Backup Sentinel switched off itself (an open takeover row, e.g. after a takeover stopped half-way) are not
    # "already off": their remembered configuration still counts for today's retention.
    mine = {(r["kind"], str(r["job_id"])): r for r in base["open_takeover"]}
    left_off = tuple(
        ("prune", str(j["id"])) for j in foreign_prune if j not in prune and ("prune_job", str(j["id"])) not in mine
    ) + tuple(
        ("verify", str(j["id"])) for j in foreign_verify if j not in verify and ("verify_job", str(j["id"])) not in mine
    )
    coverage = prune + [
        dict(r["original"]) for (kind, job_id), r in mine.items()
        if kind == "prune_job" and job_id not in {str(j["id"]) for j in prune}
    ]  # fmt: skip
    if config_ok:
        parts = [t("readiness.duties_prune", count=len(prune)), t("readiness.duties_verify", count=len(verify))]
        if gc_schedule:
            parts.append(t("readiness.ds_gc_schedule", schedule=gc_schedule))
        checks.append(Check("ds_jobs", True, jobs_title, t("readiness.ds_jobs_ok", list=_join(parts)), ""))
    else:
        checks.append(_unk("ds_jobs", jobs_title, t("readiness.ds_gc_unread")))

    ret_title = t("readiness.ds_namespaces_title")
    try:
        listed = rd.pbs(conn, f"/admin/datastore/{quoted}/namespace")
        if not isinstance(listed, list):
            raise APIError(t("readiness.bad_answer"))
    except APIError as exc:
        checks.append(_unknown("ds_retention", ret_title, exc))
        return Inspection(
            host, store, checks, conn=conn, prune_jobs=tuple(prune), verify_jobs=tuple(verify),
            left_off=left_off, gc_schedule=gc_schedule, **base,
        )  # fmt: skip
    rows = {n["ns"]: n for n in db.list_conductor_namespaces() if (n["pbs_host"], n["store"]) == (host, store)}
    names = {str(r.get("ns") or "") for r in listed if isinstance(r, dict)} | set(rows)
    roots = {ns for h, s, ns in proposal_store.pull_targets() if (h, s) == (host, store)}
    pbs_row, app = db.get_conductor_pbs(host), app_defaults.load()
    plans = _plan_all(names, coverage, rows, roots, _guest_places(host, store), pbs_row, app)
    checks += [_ns_check(store, plan) for plan in plans]
    plans, pve_checks = _pve_rows(host, store, plans)
    checks += pve_checks
    return Inspection(
        host, store, checks, conn=conn, prune_jobs=tuple(prune), verify_jobs=tuple(verify), left_off=left_off,
        gc_schedule=gc_schedule, namespaces=plans, **base,
    )  # fmt: skip


def _pve_items(cluster_id: int, active: Iterable[tuple[str, str]] = ()) -> tuple[dict[str, Any], ...]:
    """The cluster's PVE storages/jobs that prune on a PBS; the simulated sentence only for ACTIVE datastores
    (the drift guard shows nothing else)."""
    from app.services.conductor import pve_prune

    active = set(active)
    return tuple(
        {
            "host": e.place[0],
            "store": e.place[1],
            "ns": e.place[2],
            "what": e.label,
            "keep": t("pve_prune.unknown") if e.unknown else pve_prune.keep_text(e.keep),
            "unknown": e.unknown,
            "said": (" ".join(line["sentence"] for line in pve_prune.sentences(e)) if e.place[:2] in active else ""),
        }
        for e in pve_prune.entries(cluster_id)
    )


def _pve_rows(host: str, store: str, plans: tuple[NsPlan, ...]) -> tuple[tuple[NsPlan, ...], list[Check]]:
    """Task 9c (A8): one ✗ row per (cluster, PVE storage or job) that prunes into the datastore - confirmable
    per row ("PVE prunt weiter selbst"); `?` where the storage's own config could not be read (unknown is not
    "none"), confirmable as well - and, per namespace, PVE's rules for the retention preview."""
    from app.services.conductor import pve_prune

    found = pve_prune.for_datastore(host, store)
    said = {e.token: tuple(line["sentence"] for line in pve_prune.sentences(e)) for e in found}
    rows = []
    for entry in found:
        keep = t("pve_prune.unknown") if entry.unknown else pve_prune.keep_text(entry.keep)
        rows.append(
            Check(
                f"ds_pve:{entry.token}",
                None if entry.unknown else False,
                t("readiness.ds_pve_title", cluster=entry.cluster_name, what=entry.label, keep=keep),
                t("readiness.ds_pve_detail", ns=_ns_label(entry.place[2]), verdict=" ".join(said[entry.token])),
                t("pve_prune.fix"),
                confirm=entry.token,
            )
        )
    plans = tuple(
        replace(
            plan,
            pve=tuple((e.label, dict(e.keep), said[e.token]) for e in found if e.place[2] == plan.ns and not e.unknown),
        )
        for plan in plans
    )
    return plans, rows


_ds_cache: dict[tuple[str, str, str], tuple[float, Inspection]] = {}


def check_datastore(pbs_host: str, store: str, *, fresh: bool = True) -> list[Check]:
    """The checklist of switching one datastore to active (see `inspect_datastore`); `fresh=False` may
    reuse an answer of the last minute."""
    return datastore_inspection(pbs_host, store, fresh=fresh).checks


def datastore_inspection(pbs_host: str, store: str, *, fresh: bool = True, now: datetime | None = None) -> Inspection:
    key = (pbs_host, store, get_language())
    with _lock:
        hit = _ds_cache.get(key)
    if hit and not fresh and _clock() - hit[0] < CACHE_TTL:
        return hit[1]
    found = inspect_datastore(pbs_host, store, now)
    with _lock:
        _ds_cache[key] = (_clock(), found)
    return found


def datastore_rows(checks: Iterable[Check]) -> list[dict[str, Any]]:
    """The checklist rows as the confirm box shows them (state, mark, texts, and the confirmation)."""
    rows = []
    for check in checks:
        state, mark = _INFO_STATE if check.info and check.ok is None else _STATE[check.ok]
        rows.append(
            {
                "key": check.key,
                "state": state,
                "mark": mark,
                "word": t(f"readiness.state_{state}"),
                "title": check.title,
                "detail": check.detail,
                "fix": check.fix,
                "raw": check.raw,
                "confirm": check.confirm,
                # A PVE row is confirmed right in the checklist (a stricter retention in its namespace card).
                "confirm_label": t("readiness.ds_pve_confirm") if check.key.startswith("ds_pve:") else "",
                "blocking": check.ok is not True and not check.info and not check.confirm,
            }
        )
    return rows


# --- stage 3: the rows of a cluster's takeover (Backup Sentinel runs its backups), app/services/conductor/readiness_backup.py ---
from app.services.conductor import readiness_backup  # noqa: E402 - it uses this module's Check, Context, _Reader

_CHECKS.update(readiness_backup.CHECKS)
ACTIVE = (*ACTIVE, *readiness_backup.KINDS)
# --- end stage 3 ---
