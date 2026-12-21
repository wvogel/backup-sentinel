"""Routes for automated restore testing: restore-server config, per-VM controls,
the runs view, and held-environment actions."""

from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette import status

from app import db, db_restore
from app.i18n import t
from app.services import restore_config, restore_orchestrator
from app.services.conductor import restore_gate, restore_timeline
from app.web.common import common_context, templates
from app.web.routes_clusters import save_manual_restore_tests

logger = logging.getLogger(__name__)
router = APIRouter()


def _target_storages_from_rows(names: list[str], classes: list[str], used: set[str]) -> list[dict]:
    """Build the storage list from the Settings table. Every (image-capable) row
    is kept with its disk class so the class — and its icon — is known everywhere,
    not just for ticked targets; ``use`` marks the restore targets and ``order``
    their fill order (ticked rows first, in table order)."""
    out = []
    order = 0
    for name, cls in zip(names, classes, strict=False):
        is_used = name in used
        out.append(
            {"storage": name, "disk_class": cls or "standard-ssd", "use": is_used, "order": order if is_used else 9999}
        )
        if is_used:
            order += 1
    return out


@router.post("/settings/restore-server")
def save_restore_server(
    request: Request,
    ssh_host: str = Form(...),
    ssh_port: int = Form(default=22),
    ssh_user: str = Form(default="root"),
    ssh_private_key: str = Form(default=""),
    ssh_host_key: str = Form(default=""),
    ts_name: list[str] = Form(default=[]),
    ts_class: list[str] = Form(default=[]),
    ts_use: list[str] = Form(default=[]),
    sandbox_bridge: str = Form(default="vmbr9"),
    sandbox_vlan_from: int = Form(default=900),
    sandbox_vlan_to: int = Form(default=999),
    restore_vmid_from: int = Form(default=9000),
    restore_vmid_to: int = Form(default=9100),
    restore_fetch_concurrency: str = Form(default=""),
    restore_threads: str = Form(default=""),
    mgmt_iface: str = Form(...),
    mgmt_vlan: str = Form(default=""),
    mgmt_gateway: str = Form(default=""),
    mgmt_netmask: str = Form(default="255.255.255.0"),
    mgmt_ip_from: str = Form(...),
    mgmt_ip_to: str = Form(...),
    reprovision: str = Form(default=""),
) -> RedirectResponse:
    # No API fields: everything the API needs is obtained over SSH. We derive the
    # API URL from the SSH host and provision the token via SSH.
    ssh_host = ssh_host.strip()
    existing = restore_config.load() or {}
    payload = {
        "name": ssh_host or "PVE-Restore",
        "api_url": f"https://{ssh_host}:8006",
        "api_user": existing.get("api_user", "root@pam"),
        "token_id": existing.get("token_id", ""),
        "token_secret": "",  # kept from existing unless (re)provisioned below
        "ssh_host": ssh_host,
        "ssh_port": ssh_port,
        "ssh_user": ssh_user,
        "ssh_private_key": ssh_private_key,
        "ssh_host_key": ssh_host_key,
        "target_storages": _target_storages_from_rows(ts_name, ts_class, set(ts_use)),
        "sandbox_bridge": sandbox_bridge,
        "sandbox_vlan_from": sandbox_vlan_from,
        "sandbox_vlan_to": sandbox_vlan_to,
        "restore_vmid_from": restore_vmid_from,
        "restore_vmid_to": restore_vmid_to,
        "restore_fetch_concurrency": int(restore_fetch_concurrency) if restore_fetch_concurrency.strip() else None,
        "restore_threads": int(restore_threads) if restore_threads.strip() else None,
        "mgmt_iface": mgmt_iface,
        "mgmt_vlan": int(mgmt_vlan) if mgmt_vlan.strip() else None,
        # The management leg talks outward (the app reaches the helper across
        # subnets), so it needs a real netmask AND gateway. (The sandbox leg is
        # the one that stays isolated — no gateway, always /24.)
        "mgmt_gateway": mgmt_gateway.strip(),
        "mgmt_netmask": mgmt_netmask.strip() or "255.255.255.0",
        "mgmt_ip_from": mgmt_ip_from,
        "mgmt_ip_to": mgmt_ip_to,
    }
    try:
        # Provision the API token over SSH on first setup, or when asked to renew.
        if reprovision == "1" or not existing.get("token_secret"):
            key = ssh_private_key or existing.get("ssh_private_key", "")
            if not ssh_host or not key:
                raise ValueError("SSH host and key are required")
            sshcfg = restore_orchestrator.ensure_host_key_pinned(
                {
                    "ssh_host": ssh_host,
                    "ssh_port": ssh_port,
                    "ssh_user": ssh_user,
                    "ssh_private_key": key,
                    "ssh_host_key": ssh_host_key or existing.get("ssh_host_key", ""),
                }
            )
            payload["ssh_host_key"] = sshcfg.get("ssh_host_key", payload["ssh_host_key"])
            tok = restore_orchestrator.build_server(sshcfg).create_api_token()
            payload["api_user"] = tok["api_user"]
            payload["token_id"] = tok["token_id"]
            payload["token_secret"] = tok["token_secret"]
        restore_config.save(payload)
        db.save_settings({"restore_server.last_error": ""})
        query = "restore=saved"
        # Run the connection test right away so the "saved" modal can show the
        # live state (a fresh token especially) instead of a stale result. A
        # hiccup here must not turn a successful save into an error.
        try:
            _run_and_store_test()
        except Exception as exc:
            logger.debug("post-save connection test failed: %s", exc)
    except Exception as exc:
        logger.warning("restore-server config save/provision failed: %s", exc)
        detail = f"{type(exc).__name__}: {exc}"
        db.save_settings({"restore_server.last_error": detail[:500]})
        query = "restore_error=1"
    return RedirectResponse(f"/settings?{query}#restore", status_code=status.HTTP_303_SEE_OTHER)


def _run_and_store_test() -> dict:
    """Run the restore-server connection test and persist it as last_test
    (human-readable local timestamp). Returns the stored result."""
    import json
    from datetime import UTC, datetime

    from app.web.common import datetime_local

    result = restore_orchestrator.test_connection()
    result["at"] = datetime_local(datetime.now(UTC))  # human, local tz (e.g. 31.10.2026 01:31)
    db.save_settings({"restore_server.last_test": json.dumps(result)})
    return result


@router.post("/settings/restore-server/test")
def test_restore_server(request: Request) -> RedirectResponse:
    _run_and_store_test()
    return RedirectResponse("/settings#restore", status_code=status.HTTP_303_SEE_OTHER)


def local_path(target: str, fallback: str) -> str:
    """`target` if it is a path of this site, else `fallback`: a form field never sends the browser elsewhere.
    (`//host` and `/\\host` are other sites to a browser; a control character has no place in a path.)"""
    if not target.startswith("/") or target[1:2] in ("/", "\\") or any(ord(c) < 32 for c in target):
        return fallback
    return target


@router.post("/settings/restore-server/target-storages")
def save_target_storages(
    request: Request,
    ts_name: list[str] = Form(default=[]),
    ts_class: list[str] = Form(default=[]),
    ts_use: list[str] = Form(default=[]),
) -> JSONResponse:
    """Persist only the target-storage selection/classes/order (from the Settings
    table), so a checkbox, dropdown or drag change saves on the spot without a
    full-form submit or a page reload. Everything else in the config is kept."""
    existing = restore_config.load()
    if existing is None:
        return JSONResponse({"ok": False, "error": "not configured"}, status_code=409)
    existing["target_storages"] = _target_storages_from_rows(ts_name, ts_class, set(ts_use))
    try:
        restore_config.save(existing)
    except Exception as exc:
        logger.warning("target-storage save failed: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=400)
    return JSONResponse({"ok": True})


@router.post("/settings/restore-server/clear-host-key")
def clear_host_key(request: Request) -> RedirectResponse:
    restore_config.set_host_key("")
    return RedirectResponse("/settings#restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/settings/restore-server/install-fio")
def install_fio_route(request: Request) -> JSONResponse:
    """Install fio on the restore host over root SSH (the test needs it)."""
    from app.services import restore_orchestrator

    config = restore_config.load()
    if config is None:
        return JSONResponse({"ok": False, "error": "not configured"}, status_code=409)
    try:
        config = restore_orchestrator.ensure_host_key_pinned(config)
        restore_orchestrator.build_server(config).install_fio()
    except Exception as exc:
        logger.warning("fio install failed: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=400)
    return JSONResponse({"ok": True})


@router.post("/settings/restore-server/benchmark")
def benchmark_storage(request: Request, storage: str = Form(...)) -> JSONResponse:
    """Kick a background write-performance test for one local storage. Returns
    immediately; the result (bytes/s) lands in the per-storage perf record and
    becomes the Disk-I/O graph's 100%."""
    from app.services import restore_perf

    if restore_config.load() is None:
        return JSONResponse({"ok": False, "error": "not configured"}, status_code=409)
    started, reason = restore_perf.start(storage)
    if not started:
        return JSONResponse({"ok": False, "error": reason}, status_code=409)
    return JSONResponse({"ok": True})


@router.get("/settings/restore-server/benchmark-status")
def benchmark_status(request: Request) -> JSONResponse:
    """Which storage (if any) is being benchmarked, its live progress (percent /
    current rate / ETA / rate history) and the latest results, for the Settings
    page to poll while a test runs."""
    from app.services import restore_perf

    restore_perf.recover_orphaned()  # a test the last restart cut off: the page then reloads
    return JSONResponse(
        {
            "running": restore_perf.running_storage(),
            "progress": restore_perf.get_progress(),
            "perf": restore_perf.get_perf(),
        }
    )


@router.post("/settings/restore-server/benchmark-cancel")
def benchmark_cancel(request: Request, storage: str = Form(...)) -> JSONResponse:
    """Abort the running write-performance test for ``storage``. The worker stops
    at its next poll and frees the scratch volume."""
    from app.services import restore_perf

    ok, reason = restore_perf.cancel(storage)
    if not ok:
        return JSONResponse({"ok": False, "error": reason}, status_code=409)
    return JSONResponse({"ok": True})


def _cache_host_snapshot(host: dict) -> None:
    """Persist the latest host capacity so the dashboard tile can show it
    without a live (slow, blockable) call to the restore host on every load."""
    import json
    from datetime import UTC, datetime

    try:
        db.save_settings(
            {"restore_server.host_snapshot": json.dumps({"at": datetime.now(UTC).isoformat(), "host": host})}
        )
    except Exception as exc:
        logger.debug("host snapshot cache failed: %s", exc)


def _cache_pbs_locations(entries: list) -> None:
    """Cache the restore host's canonical PBS backup locations so the cluster/VM
    list can show per-VM restorability (red cross) without a live host call."""
    import json

    try:
        db.save_settings({"restore_server.pbs_locations": json.dumps(sorted({e["location"] for e in entries}))})
    except Exception as exc:
        logger.debug("pbs locations cache failed: %s", exc)


# Live restore-host data (RAM ring, PBS entries, VM-match diagnostics) is fetched
# over root SSH now, where each `pvesh` call costs an SSH round-trip + Perl
# startup. Doing several of them synchronously on every /restore load made the
# page slow. So we keep the computed view in-process and refresh it in a
# background thread: the page always renders instantly from the last snapshot,
# and a stale snapshot triggers a refresh that the next load picks up.
_HOST_VIEW_TTL = 10.0  # seconds a snapshot is fresh — short so the I/O rings move live
_host_view: dict = {"at": 0.0, "data": None, "error": None}
_host_view_lock = threading.Lock()
_host_view_refreshing = threading.Event()


def diag_place(location: str) -> list[str]:
    """A canonical location ("pbs:host/store/ns/deeper") as its parts for display: PBS, datastore, namespace."""
    parts = str(location or "").removeprefix("pbs:").split("/", 2)
    return [p for p in parts if p]


def diag_by_cluster(vms: list[str]) -> list[tuple[str, list[str]]]:
    """``["cluster:vm", …]`` grouped as ``[(cluster, [vm, …]), …]`` in the given order: the cluster is named
    once, not before every guest."""
    out: dict[str, list[str]] = {}
    for entry in vms or []:
        cluster, _, vm = str(entry).partition(":")
        out.setdefault(cluster if vm else "", []).append(vm or cluster)
    return list(out.items())


def _compute_host_view(config: dict) -> dict:
    server = restore_orchestrator.build_server(config)
    host = server.free_resources()
    host_pbs = restore_orchestrator.restore_host_pbs_entries(server)
    matched = restore_orchestrator.matched_vms_by_location([e["location"] for e in host_pbs])
    for e in host_pbs:
        e["vms"] = matched.get(e["location"], [])
        e["by_cluster"] = diag_by_cluster(e["vms"])
        e["place"] = diag_place(e["location"])
    host_locs = {e["location"] for e in host_pbs}
    vm_locations = restore_orchestrator.all_vm_backup_locations()
    for v in vm_locations:
        v["matched"] = v["location"] in host_locs
        v["place"] = diag_place(v["location"])
    return {"host": host, "host_pbs": host_pbs, "vm_locations": vm_locations}


def _refresh_host_view(config: dict) -> None:
    """Recompute the host view over SSH and cache it. Runs in a daemon thread so
    it never blocks a page render; only one refresh runs at a time."""
    if _host_view_refreshing.is_set():
        return
    _host_view_refreshing.set()
    try:
        data = _compute_host_view(config)
        with _host_view_lock:
            _host_view.update(at=time.monotonic(), data=data, error=None)
        _cache_host_snapshot(data["host"])
        _cache_pbs_locations(data["host_pbs"])
    except Exception as exc:
        logger.warning("restore host view refresh failed: %s", exc)
        with _host_view_lock:
            _host_view.update(at=time.monotonic(), error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        _host_view_refreshing.clear()


_RUNS_PER_PAGE_OPTIONS = (25, 50, 100, 200)
_RUNS_PER_PAGE_DEFAULT = 25
_PER_PAGE_COOKIE = "restore_per_page"


def _clamp_per_page(raw: str | None, fallback: int) -> int:
    """A valid page size from ``raw`` (query or cookie), else ``fallback``."""
    try:
        v = int(raw)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return fallback
    return v if v in _RUNS_PER_PAGE_OPTIONS else fallback


def _page_window(page: int, pages: int, radius: int = 2) -> list[int | None]:
    """The page numbers to show in the pager: first, last and a window of
    ``radius`` around the current page, sorted, with ``None`` marking a gap (…)."""
    if pages <= 1:
        return [1]
    want = {1, pages, page} | {page + d for d in range(-radius, radius + 1)}
    nums = sorted(p for p in want if 1 <= p <= pages)
    out: list[int | None] = []
    prev = 0
    for p in nums:
        if prev and p - prev > 1:
            out.append(None)  # gap → ellipsis
        out.append(p)
        prev = p
    return out


def _manual_saved(request: Request) -> int | None:
    """How many manual tests the redirect after saving reports (?manual=N)."""
    try:
        count = int(request.query_params["manual"])
    except KeyError, ValueError:
        return None
    return count if 0 < count < 10_000 else None


@router.get("/restore", response_class=HTMLResponse)
def restore_runs(request: Request) -> HTMLResponse:
    # Server-side filtering + pagination: the runs log can grow large, so never
    # load it all — WHERE + LIMIT/OFFSET + COUNT.
    qp = request.query_params
    f_status = qp.get("f_status") or None
    f_trigger = qp.get("f_trigger") or None
    f_cluster = qp.get("f_cluster") or None
    f_q = (qp.get("f_q") or "").strip() or None
    try:
        page = max(1, int(qp.get("page", "1")))
    except ValueError:
        page = 1
    # Page size: an explicit ?per= wins (and is remembered in a cookie); otherwise
    # the last remembered choice, else the default.
    per_explicit = qp.get("per")
    per = _clamp_per_page(
        per_explicit if per_explicit is not None else request.cookies.get(_PER_PAGE_COOKIE), _RUNS_PER_PAGE_DEFAULT
    )
    total = db_restore.count_runs(status=f_status, trigger=f_trigger, cluster=f_cluster, vm_query=f_q)
    pages = max(1, -(-total // per))  # ceil
    page = min(page, pages)
    runs = db_restore.list_runs(
        limit=per,
        offset=(page - 1) * per,
        status=f_status,
        trigger=f_trigger,
        cluster=f_cluster,
        vm_query=f_q,
    )
    # Running + held are shown in their own sections and must NOT depend on the
    # table's page/filter, so fetch them separately.
    running = db_restore.list_runs(limit=20, status="running")
    held = db_restore.list_runs(limit=50, status="held")
    host = None
    host_error = None
    host_loading = False
    host_pbs: list = []
    vm_locations: list = []
    config = restore_config.load()
    if config is not None:
        # Render from the in-process snapshot (instant); refresh over SSH in the
        # background when it is stale, so the page never blocks on pvesh calls.
        with _host_view_lock:
            snap = dict(_host_view)
        if snap["data"] is None or (time.monotonic() - snap["at"]) > _HOST_VIEW_TTL:
            threading.Thread(target=_refresh_host_view, args=(config,), daemon=True).start()
        if snap["data"]:
            host = snap["data"]["host"]
            host_pbs = snap["data"]["host_pbs"]
            vm_locations = snap["data"]["vm_locations"]
        host_error = snap["error"] if snap["data"] is None else None
        # No snapshot yet (fresh app start) and no failure: the first refresh is
        # still running — show "loading", not "unreachable".
        host_loading = snap["data"] is None and snap["error"] is None
    # --- conductor (stage 5): why a queued restore test waits (the gate's last answer, in memory) ---
    gate_notes = {r["id"]: note for r in runs if r["status"] == "queued" and (note := restore_gate.queue_note(r["id"]))}
    queue_notes = {}
    if gate_notes:
        from app.services.conductor import guest_names

        label = guest_names.labeller()  # one lookup of the guests' names for all notes
        pbs_names: dict[str, str] = {}
        for run_id, note in gate_notes.items():
            # (not `host`: that is the restore host's view the page renders its graphs from)
            pbs_host = str(note.get("pbs") or "")
            if pbs_host not in pbs_names:
                pbs_names[pbs_host] = restore_timeline.pbs_name(pbs_host)
            if shown := restore_timeline.queue_note_shown({**note, "pbs_name": pbs_names[pbs_host]}, label=label):
                queue_notes[run_id] = shown
    # ... and why the queue itself did not start one on its last pass (its source unreadable, no room)
    for r in runs:
        if r["status"] == "queued" and (wait := restore_orchestrator.queue_wait(r["id"])):
            queue_notes[r["id"]] = {"text": t(f"restore.wait.{wait[0]}", value=wait[1]), "parts": None, "dry": False}
    context = {
        "runs": runs,
        "queue_notes": queue_notes,
        "running": running,
        "held": held,
        "host": host,
        "host_pbs": host_pbs,
        "vm_locations": vm_locations,
        "host_error": host_error,
        "host_loading": host_loading,
        "configured": config is not None,
        "queue_paused": restore_config.queue_paused(),
        "superseded": db_restore.superseded_run_ids(),
        "repeated": db_restore.repeated_passed_run_ids(),
        "screens": db_restore.screen_stamps() if getattr(request.state, "role", "admin") == "admin" else {},
        "auto_discard": db_restore.auto_discard_superseded(),
        "is_admin": getattr(request.state, "role", "admin") == "admin",
        "action_error": request.query_params.get("error"),
        "manual_saved": _manual_saved(request),
        "guest_groups": db.guests_by_cluster() if getattr(request.state, "role", "admin") != "viewer" else [],
        "manual_tests": db.recent_restore_tests(manual_only=True, limit=20),
        # Filter + pagination state for the runs log.
        "runs_total": total,
        "runs_page": page,
        "runs_pages": pages,
        "runs_per": per,
        "runs_per_options": _RUNS_PER_PAGE_OPTIONS,
        "runs_page_window": _page_window(page, pages),
        "runs_filter": {
            "f_status": f_status or "",
            "f_trigger": f_trigger or "",
            "f_cluster": f_cluster or "",
            "f_q": f_q or "",
        },
        "runs_has_filter": any([f_status, f_trigger, f_cluster, f_q]),
        "cluster_options": db_restore.run_filter_clusters(),
        # Active filter + page size as a query string (no page) so page links keep
        # both; per is omitted when it is the default to keep URLs clean.
        "runs_query": urlencode(
            {
                k: v
                for k, v in (
                    ("f_status", f_status),
                    ("f_trigger", f_trigger),
                    ("f_cluster", f_cluster),
                    ("f_q", f_q),
                    ("per", per if per != _RUNS_PER_PAGE_DEFAULT else None),
                )
                if v
            }
        ),
    }
    resp = templates.TemplateResponse(request, "restore.html", common_context(request) | context)
    # Remember an explicit page-size choice across visits (per-browser).
    if per_explicit is not None:
        resp.set_cookie(_PER_PAGE_COOKIE, str(per), max_age=60 * 60 * 24 * 365, samesite="lax")
    return resp


@router.post("/restore/manual-tests")
def add_manual_restore_tests(
    request: Request,
    vm_id: list[int] = Form(...),
    tested_at: str = Form(...),
    result: str = Form(...),
    recovery_type: str = Form(...),
    duration_minutes: int = Form(...),
    evidence_note: str = Form(""),
) -> RedirectResponse:
    """Document restore tests by hand for guests of any cluster (several at once)."""
    vms = []
    for single_vm_id in vm_id:
        vm = db.get_vm_with_cluster(single_vm_id)
        vms.append((vm["cluster_slug"] if vm else "", vm))
    count = save_manual_restore_tests(request, vms, tested_at, result, recovery_type, duration_minutes, evidence_note)
    return RedirectResponse(f"/restore?manual={count}", status_code=status.HTTP_303_SEE_OTHER)


def _probe_live_html(request: Request, live: dict) -> str:
    """The running test's live block as HTML, from the template the pages render it with."""
    return templates.get_template("_probe_live_body.html").render(common_context(request) | {"pl": live}).strip()


@router.get("/restore/progress.json")
def restore_progress(request: Request) -> JSONResponse:
    """Live state of running restores, for the progress card's auto-refresh —
    the restore (and especially the slow post-copy volume rescan / cache flush)
    can run for minutes, so the card updates without a manual reload."""
    from app.i18n import t
    from app.services.human_format import format_size_coarse
    from app.web.common import restore_disk_fills, restore_eta_text, restore_probe_live, restore_used_text

    out = []
    admin = getattr(getattr(request, "state", None), "role", "admin") == "admin"
    shots = db_restore.screen_stamps() if admin else {}
    for r in db_restore.list_runs(limit=20, status="running"):
        phase = r.get("phase") or "restoring"
        name = f"{r['cluster_name']}:{r['vm_name']}" if r.get("vm_name") else f"VM {r.get('vmid_src') or r['vm_id']}"
        progress = f"{format_size_coarse(r['bytes_done'])} {t('restore.read_label')}" if r.get("bytes_done") else ""
        progress = restore_used_text(r) or progress
        if r.get("throughput_bps"):
            progress = f"{progress} · {format_size_coarse(r['throughput_bps'])}/s".strip(" ·")
        live = restore_probe_live(r)
        out.append(
            {
                "id": r["id"],
                "percent": r.get("percent") or 0,
                "phase": t(f"restore.phase_{phase}"),
                "name": name,
                "progress": progress,
                # Live remaining-time estimate (only while restoring); "" otherwise.
                "eta": restore_eta_text(r),
                # What the guest is doing right now, as the card's block (same template as the page).
                "probe_html": _probe_live_html(request, live) if live else "",
                "probe_busy": bool(live and live["busy"]),
                # The VM's screen (admins only); the stamp changes the address with every new picture.
                "screen": f"/restore/runs/{r['id']}/screen.png?t={shots[r['id']]['t']}" if r["id"] in shots else "",
                # Per-disk fill of the disk bar (disk key → 0–100), or None.
                "disks": restore_disk_fills(r),
            }
        )
    # Carry the host's raw resource numbers so the /restore graphs update live,
    # reading the same cached snapshot the page renders from (no SSH per poll) and
    # nudging the ~10 s background refresh when it is stale so the numbers keep moving.
    res = None
    host_state = None
    config = restore_config.load()
    if config is not None:
        with _host_view_lock:
            snap = dict(_host_view)
        if snap["data"] is None or (time.monotonic() - snap["at"]) > _HOST_VIEW_TTL:
            threading.Thread(target=_refresh_host_view, args=(config,), daemon=True).start()
        if snap["data"]:
            res = _res_view(snap["data"].get("host"))
        # Lets a page rendered while loading reload once the first refresh settles.
        host_state = "ready" if snap["data"] else ("error" if snap["error"] else "loading")
    return JSONResponse({"running": out, "res": res, "host": host_state})


def _res_view(host: dict | None) -> dict | None:
    """Raw host resource numbers for the live /restore graphs — the client keeps a
    5-minute rolling buffer per box and plots them (fill level for RAM/volumes,
    throughput for disk/net). Bytes and bytes/s; the client formats. ``io.have`` is
    false until a rate sample exists; RAM/volume levels are always present. None
    when the host snapshot isn't ready."""
    if not host:
        return None
    io = host.get("io") or {}
    rt, rf = host.get("ram_total"), host.get("ram_free")
    stores = [
        {
            "name": s["storage"],
            "type": s.get("type"),
            "disk_class": s.get("disk_class"),
            "used": s.get("used"),
            "total": s.get("total"),
        }
        for s in (host.get("stores") or [])
        if s.get("images")
    ]
    return {
        "ram": {"used": (rt - rf) if (rt and rf is not None) else None, "total": rt},
        "stores": stores,
        "io": {
            "have": bool(io.get("have")),
            "disk_read": io.get("disk_read"),
            "disk_write": io.get("disk_write"),
            "disk_util": io.get("disk_util"),
            "disk_max": io.get("disk_max"),
            "net_in": io.get("net_in"),
            "net_out": io.get("net_out"),
            "net_in_pct": io.get("net_in_pct"),
            "net_out_pct": io.get("net_out_pct"),
            "net_link": io.get("net_link"),
        },
    }


@router.post("/restore/vm/{vm_id}/test")
def manual_test(request: Request, vm_id: int, ajax: str = Form(default="")) -> Response:
    """Queue a manual restore test. From the VM settings panel it is sent with
    ``ajax=1`` (fetch): answer JSON so the page stays where it is; a plain form
    post (the ↻ on /restore) redirects to /restore as before."""
    from app.services import restore_match

    def done(error: str = "") -> Response:
        if ajax == "1":
            return JSONResponse({"ok": not error, "error": error})
        url = f"/restore?error={error}" if error else "/restore"
        return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)

    # Never queue a VM whose backups aren't matched on the restore host — confirm
    # eligibility first (same 1:1 match as auto). Only queue when confirmed.
    config = restore_config.load()
    if config is None:
        return done("not_configured")
    try:
        server = restore_orchestrator.build_server(config)
        entries = restore_orchestrator.restore_host_pbs_entries(server)
        matchable = restore_match.is_auto_restorable(restore_orchestrator.vm_backup_locations(vm_id), entries)
    except Exception as exc:
        logger.warning("manual test eligibility check failed for vm %s: %s", vm_id, exc)
        return done("host")
    if not matchable:
        return done("not_restorable")
    db_restore.create_run(vm_id, trigger="manual")
    try:
        from app.web.sync import _kick_restore_queue

        _kick_restore_queue()
    except Exception as exc:
        logger.debug("kick restore queue failed: %s", exc)
    return done()


@router.post("/restore/runs/{run_id}/delete")
def delete_run(request: Request, run_id: int) -> RedirectResponse:
    """Remove a queued (planned) run from the queue."""
    db_restore.delete_run(run_id)
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/restore/runs/{run_id}/screen.png")
def run_screen(run_id: int) -> Response:
    """The restored guest's screen as last taken during this run's test (admins only, see auth._ADMIN_READS):
    a VM's picture, or a container's last log lines drawn as one."""
    from app.services.restore_screen import SVG_HEAD

    png = db_restore.get_screen(run_id)
    if png is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    headers = {"Cache-Control": "private, no-store"}
    if bytes(png[: len(SVG_HEAD)]) == SVG_HEAD:
        # text the guest wrote: shown as a picture only, nothing in it may run or load
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return Response(bytes(png), media_type="image/svg+xml", headers=headers)
    return Response(png, media_type="image/png", headers=headers)


def _discarded(request: Request, gone: list[dict]) -> RedirectResponse:
    if gone:
        from app.web.common import settings_actor

        db.append_audit_event(
            settings_actor(request),
            "restore_test.superseded_deleted",
            f"{len(gone)} runs",
            "runs " + ", ".join(f"{g['id']} (vm {g['vm_id']}, {g['result']})" for g in gone)[:1800],
        )
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/runs/{run_id}/discard")
def discard_run(request: Request, run_id: int) -> RedirectResponse:
    """Delete one finished run that a later green run of the same guest in the same month superseded, or,
    by hand only, one green run that such a later run repeated (admin, audited). Any other run is left alone."""
    return _discarded(request, db_restore.discard_superseded(run_id=run_id, passed_too=True))


@router.post("/restore/superseded/discard")
def discard_all_superseded(request: Request) -> RedirectResponse:
    """Delete every superseded run (admin, audited)."""
    return _discarded(request, db_restore.discard_superseded())


@router.post("/restore/superseded/auto")
def auto_discard(request: Request, on: str = Form(default="1")) -> RedirectResponse:
    """Whether each green run deletes the guest's superseded runs of the month by itself (admin, audited)."""
    from app.web.common import settings_actor

    db_restore.set_auto_discard_superseded(on == "1")
    db.append_audit_event(settings_actor(request), "restore_test.superseded_auto", "", "on" if on == "1" else "off")
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/runs/{run_id}/cancel")
def cancel_run(request: Request, run_id: int) -> RedirectResponse:
    """Ask the worker to abort a running run. It polls the flag in its long loops,
    stops the in-flight restore task, tears the environment (VM + helper) down
    cleanly, and records the run as cancelled."""
    db_restore.request_cancel(run_id)
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/queue/pause")
def pause_queue(request: Request, paused: str = Form(default="1")) -> RedirectResponse:
    restore_config.set_queue_paused(paused == "1")
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/queue/reorder")
def reorder_queue(order: list[int] = Form(default=[])) -> JSONResponse:
    """Persist a new manual order for the not-yet-started (queued) runs — applied
    immediately from the drag-reorder in the runs table (no save button). ``order``
    is the queued run ids in their new top-to-bottom sequence; runs that have since
    started are ignored."""
    updated = db_restore.reorder_queue(order)
    return JSONResponse({"ok": True, "updated": updated})


@router.post("/restore/runs/{run_id}/reap")
def reap_run(request: Request, run_id: int) -> RedirectResponse:
    _held_action(run_id, "reap")
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/runs/{run_id}/promote")
def promote_run(request: Request, run_id: int) -> RedirectResponse:
    _held_action(run_id, "promote")
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/restore/runs/{run_id}/retest")
def retest_run(request: Request, run_id: int) -> RedirectResponse:
    _held_action(run_id, "retest")
    return RedirectResponse("/restore", status_code=status.HTTP_303_SEE_OTHER)


def _held_action(run_id: int, action: str) -> None:
    from app.services import restore_worker

    run = db_restore.get_run(run_id)
    config = restore_config.load()
    if run is None or config is None or run["status"] != "held":
        return
    try:
        server = restore_orchestrator.build_server(config)
        plan = restore_orchestrator.plan_from_run(run, config)
        if action == "reap":
            restore_worker.reap_held(run_id, plan, server)
        elif action == "promote":
            restore_worker.promote_held(run_id, plan, server)
        elif action == "retest":
            # A held env has no helper (discarded to free its IP); re-provision a
            # fresh one, re-probe, and promote if it is green.
            result, fresh_plan = restore_orchestrator.reprovision_and_retest(run_id, run, config, server)
            if result == "passed":
                restore_worker.promote_held(run_id, fresh_plan, server)
    except Exception as exc:
        logger.warning("held action %s on run %s failed: %s", action, run_id, exc)


def _timeout_minutes_to_seconds(raw: str) -> int | None:
    """The per-VM probe-window override, entered in minutes → ``probe_window_seconds``,
    clamped to the model's 30 s–24 h range. Blank/zero/non-numeric → None, which falls
    back to the global default (slow-booting guests get a longer window this way)."""
    raw = (raw or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        return None
    return max(30, min(86400, int(raw) * 60))


@router.post("/restore/vm/{vm_id}/policy")
def update_vm_restore_policy(
    request: Request,
    vm_id: int,
    auto_restore_enabled: str = Form(default=""),
    restore_cadence: str = Form(default="half_year"),
    probe_primary_ip: str = Form(default=""),
    probe_vlan: str = Form(default=""),
    probe_timeout_minutes: str = Form(default=""),
    probe_tcp_ports: str = Form(default=""),
    probe_require_icmp: str = Form(default=""),
    hold_on_failure: str = Form(default=""),
    restore_retry_days: int = Form(default=7),
    redirect: str = Form(default="/restore"),
    ajax: str = Form(default=""),
):
    ports = [int(p) for p in probe_tcp_ports.replace(",", " ").split() if p.strip().isdigit()]
    vlan = int(probe_vlan) if probe_vlan.strip().isdigit() else None
    window_seconds = _timeout_minutes_to_seconds(probe_timeout_minutes)
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO vm_policies
                (vm_id, owner_name, criticality, rpo_hours, auto_restore_enabled, restore_cadence,
                 probe_primary_ip, probe_vlan, probe_window_seconds, probe_tcp_ports,
                 probe_require_icmp, hold_on_failure, restore_retry_days)
            VALUES (%s, 'unassigned', 'medium', 24, %s, %s, NULLIF(%s, ''), %s, %s, %s, %s, %s, %s)
            ON CONFLICT (vm_id) DO UPDATE SET
                auto_restore_enabled = EXCLUDED.auto_restore_enabled,
                restore_cadence = EXCLUDED.restore_cadence,
                probe_primary_ip = EXCLUDED.probe_primary_ip,
                probe_vlan = EXCLUDED.probe_vlan,
                probe_window_seconds = EXCLUDED.probe_window_seconds,
                probe_tcp_ports = EXCLUDED.probe_tcp_ports,
                probe_require_icmp = EXCLUDED.probe_require_icmp,
                hold_on_failure = EXCLUDED.hold_on_failure,
                restore_retry_days = EXCLUDED.restore_retry_days
            """,
            (
                vm_id,
                bool(auto_restore_enabled),
                restore_cadence,
                probe_primary_ip,
                vlan,
                window_seconds,
                ports,
                bool(probe_require_icmp),
                bool(hold_on_failure),
                restore_retry_days,
            ),
        )
        conn.commit()
    # A VM that is due with these settings (auto switched on, a shorter cadence) and one that was never
    # successfully restored enter the queue right now: not at the next hourly pass, and not skipped while a
    # restore is already running (then no pass starts). Enqueue directly, then kick the drain.
    if auto_restore_enabled:
        try:
            if db_restore.enqueue_if_due(vm_id, trigger="scheduled") is None:
                db_restore.enqueue_if_never_passed(vm_id, trigger="scheduled")
        except Exception as exc:
            logger.debug("eager enqueue after policy save failed: %s", exc)
        try:
            from app.web.sync import _kick_restore_queue

            _kick_restore_queue()
        except Exception as exc:
            logger.debug("kick restore queue after policy save failed: %s", exc)
    if ajax == "1":
        from starlette.responses import Response

        return Response(status_code=204)  # auto-save: no navigation
    return RedirectResponse(local_path(redirect, "/restore"), status_code=status.HTTP_303_SEE_OTHER)
