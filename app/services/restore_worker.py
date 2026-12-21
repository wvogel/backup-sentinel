"""The single-slot restore worker: executes one run's pipeline (spec §11),
classifies the result, persists it, and handles hold / retry / promote / reap.

The heavy I/O lives in `RestoreServer` (injected), so this module is unit-tested
with a fake server. Only one *active* run executes at a time (the caller holds a
Postgres advisory lock); held environments coexist (spec §15).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db_restore
from app.services import restore_estimate, restore_probe
from app.services.restore_server import RestoreCancelled, efi_mismatch, overall_restore_fields

logger = logging.getLogger(__name__)


@dataclass
class RunPlan:
    vm_id: int
    restore_vmid: int
    helper_vmid: int
    vlan_tag: int
    mgmt_ip: str
    source: dict[str, Any]  # {storage, src_vmid, pbs, datastore, namespace}
    snapshot_id: str
    target_storage: str
    reservations: list[dict[str, Any]]  # {mac, ip, prefix}
    probe_targets: list[dict[str, Any]]  # {ip, ports, prefix}
    primary_ip: str | None  # the guest IP we probe (recorded / override / fallback)
    sandbox_ip: str | None = None  # the helper's own sandbox-leg IP (a host in the guest subnet, or fallback)
    sandbox_prefix: int = 24  # the guest subnet's prefix (not always /24)
    guest_vlan: int | None = None  # the VID the guest tags internally (trunk the NIC, access the helper)
    probe_override: str | None = None  # operator-set probe IP (CIDR); when set, the prober uses exactly it (stur)
    label: str = ""  # cluster+VM name for the restore VM and helper, so vmids 9000/9001 are identifiable
    require_icmp: bool = True
    tcp_ports: list[int] = field(default_factory=list)
    hold_on_failure: bool = False
    retry_days: int = 7
    first_delay: int = 30
    interval: int = 30
    window: int = 300
    needed_bytes: int | None = None  # estimated restore footprint, for the disk-fit skip
    needed_ram: int | None = None  # the guest's configured RAM, for the RAM-fit skip
    # Per-disk target storages (dev -> storage) when the guest is too big for any
    # single storage and its disks are spread across several (restored disk by
    # disk). None → the whole guest goes on `target_storage` (the normal path).
    disk_targets: dict[str, str] | None = None
    # "qemu" (VM, qmrestore path) or "lxc" (container, pct-restore path).
    guest_type: str = "qemu"


def _scope_agent(server: Any, run_id: int) -> None:
    """Tie the helper agent's token to this run (restore_server.agent_token)."""
    server.agent_scope = f"run-{run_id}"


def owned_vmids() -> set[int]:
    out: set[int] = set()
    for r in db_restore.active_and_held_runs():
        for v in (r.get("restore_vmid"), r.get("helper_vmid")):
            if v is not None:
                out.add(v)
    return out


# How long a test may last from the VM's start command, whatever the guest does (a longer window of its own
# is kept). And what counts as "the guest is working": at least half a CPU core in use, or a megabyte per
# second written. Estimates until real runs say otherwise — every run records what it measured.
PROBE_HARD_CAP_S = 30 * 60
BUSY_CORES = 0.5
BUSY_WRITE_BPS = 1024 * 1024


def _busy(server: Any, plan: RunPlan) -> tuple[bool, str, list[float] | None]:
    """Whether the guest is measurably working, the figures as text ("" when the host gave none), and as
    numbers for the live card: [cores in use, cores it has, bytes written per second]."""
    read = getattr(server, "guest_activity", None)
    try:
        seen = read(plan.restore_vmid, plan.guest_type) if callable(read) else None
    except Exception as exc:
        logger.debug("guest activity failed: %s", exc)
        seen = None
    if not isinstance(seen, dict):
        return False, "", None
    cores, rate = float(seen.get("cores") or 0.0), float(seen.get("write_bps") or 0.0)
    return (
        cores >= BUSY_CORES or rate >= BUSY_WRITE_BPS,
        f"{cores:.1f} CPU cores, {rate / 1048576:.1f} MiB/s written",
        [round(cores, 2), float(seen.get("cpus") or 0.0), round(rate)],
    )


SCREEN_EVERY_S = 5.0  # the restored VM's screen is taken this often while its test runs


def _screenshot(server: Any, plan: RunPlan, run_id: int, since_boot: float | None) -> None:
    """Keep the guest's screen as it is now with the run: a VM's picture (`RestoreServer.screen_png`), a
    container's last log lines drawn as one (`console_svg`). An extra: whatever goes wrong here never
    touches the test."""
    take = getattr(server, "console_svg" if plan.guest_type == "lxc" else "screen_png", None)
    if not callable(take):
        return
    try:
        png = take(plan.restore_vmid)
        if isinstance(png, bytes) and png:
            db_restore.save_screen(run_id, png, None if since_boot is None else int(since_boot))
    except Exception as exc:
        logger.debug("screen picture of run %s not kept: %s", run_id, exc)


def _answer_dns(server: Any, plan: RunPlan) -> dict[str, int] | None:
    """Have the helper answer the guest's name lookups and time requests (`RestoreServer.answer_dns`): on the
    isolated test network no guest ever reaches a name or time server, so this is on for every test. An
    extra: a helper that cannot leaves the test as it is."""
    ask = getattr(server, "answer_dns", None)
    if not callable(ask):
        return None
    try:
        said = ask(plan.mgmt_ip)
    except Exception as exc:
        logger.debug("sandbox DNS answers not switched on: %s", exc)
        return None
    return said if isinstance(said, dict) else None


def _probe_loop(
    server: Any,
    plan: RunPlan,
    *,
    now: Callable[[], float],
    sleep: Callable[[float], None],
    probe_fn: Callable[[Any, str, list[dict[str, Any]]], dict[str, Any]],
    run_id: int | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_first_green: Callable[[], None] | None = None,
    boot_at: float | None = None,
    timed: dict[str, int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Poll until success or the window elapses. Returns (result, checks).

    ``boot_at`` is the VM's start command on the ``now`` clock (default: this call). The checks carry, under
    ``restore_probe.SINCE_BOOT``, how many seconds after it each check first answered, and under
    ``restore_probe.AGENT_NOTE`` what the guest agent said: when it first reported an address, or its last
    answer when it never did — a test judged on the fallback address alone must say why. ``timed`` are the
    times a run already recorded before the app restarted (a resumed run keeps them). ``boot_at`` NaN: the VM
    was not started for this test (a re-test of a held one), so nothing is timed.

    **How long it waits.** The window (``plan.window``, 5 minutes unless set) is the wait for a guest in which
    nothing happens. While the guest is measurably working (`_busy`: CPU or disk writes, seen from the host) the
    window starts anew with every pass — a Windows guest that finishes installing updates on its first boot
    answers nothing for many minutes and is busy all the while. PROBE_HARD_CAP_S after the start the test ends
    whatever the guest does. ``checks["busy"]`` says for the live card whether the guest is working right now,
    ``checks["activity"]`` what was measured.

    ``on_first_green`` is called once, right after the first pass in which any
    check (ICMP, ARP or a port) answered — the end of the guest's boot.

    Targets are resolved fresh every pass:
    - **Operator override** (CIDR [+ VLAN]): the prober uses exactly that one IP,
      rigidly — it never consults the guest agent.
    - **Otherwise**: before every test it checks what IPv4(s) the guest agent
      reports. None yet → it tries the IP dnsmasq hands out from the management
      range (a DHCP guest answers there). As soon as the agent reports IP(s), it
      probes every IPv4 on the guest's **real NICs** (MAC in the VM config — not
      Docker bridges, wg0, …) — the helper reaches each over the first free host
      it adds in that IP's own subnet — and a check counts green if it passed on
      any of them, until the first pass where every check is green. If our DHCP
      handed out its IP (the agent reports it), that IP is probed **first**.

    Cadence is fixed: a check starts every ``interval`` seconds measured from the
    START of the previous one, and nothing in a pass is allowed to block it — the
    agent lookup uses a short timeout and the helper probes every IP/port in
    parallel (each capped ~2s). Once the guest agent has reported its live IP(s)
    we remember them and keep probing them, so a later agent query that times out
    doesn't drop us back to the DHCP fallback. A failed pass counts as not-green
    and the next follows; only a failure on the last pass before the window closes
    is raised."""
    if run_id is not None:
        # The live card counts down to the end of the window (first delay + window).
        opened = _utcnow()
        db_restore.update_run(
            run_id,
            probe_started_at=opened,
            probe_ends_at=opened + timedelta(seconds=plan.first_delay + plan.window),
        )
    boot_at = now() if boot_at is None else boot_at
    sleep(plan.first_delay)
    deadline = now() + plan.window
    started = now() - plan.first_delay if boot_at != boot_at else boot_at
    hard = max(started + PROBE_HARD_CAP_S, deadline)
    work: dict[str, Any] = {"busy": False, "last": None, "peak": "", "quiet": "", "load": None}
    since_boot: dict[str, int] = dict(timed or {})
    untimed = boot_at != boot_at  # NaN
    agent: dict[str, Any] = {"asked": 0, "note": "", "state": ""}
    wire: dict[str, Any] = {"ips": [], "note": ""}  # the address heard on the sandbox network (ARP)
    dns: dict[str, Any] = {"said": ""}  # what the helper answered of the guest's name lookups

    def stamped(found: dict[str, Any]) -> dict[str, Any]:
        out = dict(found)
        if since_boot:
            out[restore_probe.SINCE_BOOT] = dict(since_boot)
        if agent["note"] or wire["note"]:
            out[restore_probe.AGENT_NOTE] = "; ".join(n for n in (agent["note"], wire["note"]) if n)
        if dns["said"]:
            out[restore_probe.DNS_NOTE] = dns["said"]
        model = getattr(server, "cpu_replaced", "")
        if isinstance(model, str) and model:
            out[restore_probe.CPU_NOTE] = f"custom model {model} is unknown on the restore host: started with host"
        efi_said = getattr(server, "efi_replaced", "")
        if isinstance(efi_said, str) and efi_said:
            out[restore_probe.EFI_NOTE] = efi_said
        if work["busy"]:
            out["busy"] = True
        # For the live card only (lists and words, so nothing takes them for a probe result): the guest's load
        # right now, and where the agent stands — "off" (not running yet), "silent" (asked, no usable answer),
        # "reported".
        if work["load"]:
            out[restore_probe.LOAD_NOW] = work["load"]
        if agent["state"]:
            out[restore_probe.AGENT_STATE] = agent["state"]
        if work["last"] is not None:
            out[restore_probe.ACTIVITY_NOTE] = (
                f"working until {restore_probe.fmt_since(work['last'] - started)} after the start"
                f" (last {work['peak']})" + (f"; then quiet ({work['quiet']})" if work["quiet"] else "")
            )
        elif work["quiet"]:
            out[restore_probe.ACTIVITY_NOTE] = f"never seen working ({work['quiet']})"
        return out

    checks: dict[str, Any] = {}
    result = "limited"
    discovered: list[tuple[str, int]] = []  # live agent IP(s), remembered once seen
    # What the rounds so far found, per IP: a check that answered once stays answered. A resumed run starts
    # from what it had stored.
    seen: dict[str, Any] = {}
    if timed is not None and run_id is not None:
        restore_probe.merge_rounds(seen, (db_restore.get_run(run_id) or {}).get("checks"))
    next_shot = now()
    while True:
        pass_start = now()
        if should_cancel and should_cancel():
            raise RestoreCancelled("restore cancelled by operator")
        answered = _answer_dns(server, plan)  # also switches it on again after a resume
        if answered is not None:
            dns["said"] = f"{answered.get('dns_answers', 0)} name lookups answered with no such name"
            if answered.get("ntp_answers"):
                dns["said"] += f", {answered['ntp_answers']} time requests answered"
        if run_id is not None and pass_start >= next_shot:
            next_shot = pass_start + SCREEN_EVERY_S - 0.5  # a pass a moment early must not skip its picture
            _screenshot(server, plan, run_id, None if untimed else pass_start - boot_at)
        if plan.probe_override:
            targets = [{"ip": plan.primary_ip, "ports": plan.tcp_ports, "prefix": plan.sandbox_prefix}]
            ips = [plan.primary_ip] if plan.primary_ip else []
        else:
            # A container has no guest agent: read its live IP(s) from the LXC
            # config (static ip=); a VM asks its guest agent. Both return [(ip,
            # prefix)], so the helper reaches the guest in its own subnet.
            if plan.guest_type == "lxc":
                nics = server.lxc_nics(plan.restore_vmid) or []
            else:
                nics = server.guest_agent_nics(plan.restore_vmid) or []
                agent["asked"] += 1
                if nics or discovered:
                    agent["state"] = "reported"
                else:
                    said_now = getattr(server, "agent_said", None)
                    agent["state"] = "off" if isinstance(said_now, str) and "not running" in said_now else "silent"
                if nics and not discovered:
                    agent["note"] = (
                        f"reported {', '.join(ip for ip, _ in nics)}"
                        + ("" if untimed else f" {restore_probe.fmt_since(now() - boot_at)} after the start")
                        + f" (query {agent['asked']})"
                    )
                elif not discovered:
                    said = getattr(server, "agent_said", None)
                    agent["note"] = (
                        f"no address in {agent['asked']} queries"
                        + ("" if untimed else f" up to {restore_probe.fmt_since(now() - boot_at)} after the start")
                        + (f"; last answer: {said}" if isinstance(said, str) and said else "")
                    )
            is_lxc = plan.guest_type == "lxc"
            if nics:
                discovered = nics  # keep probing these even if a later query times out
            # No guest agent (yet): the address the guest itself used on the sandbox network, heard by the
            # helper in the guest's ARP packets. The agent's answer replaces it once there is one. A container
            # is listened for as well, also beside the address its config names: what was heard (and in which
            # VLAN) goes into the log, and it is the only address of a container whose config names none.
            listen = not wire["ips"] if is_lxc else not nics and not discovered
            if listen and callable(getattr(server, "wire_nics", None)):
                heard = [
                    # our own DHCP's address keeps the sandbox network's size; any other comes without one
                    (ip, plan.sandbox_prefix if ip == plan.primary_ip else prefix)
                    for ip, prefix in (
                        server.wire_nics(plan.restore_vmid, plan.mgmt_ip, "lxc")
                        if is_lxc
                        else server.wire_nics(plan.restore_vmid, plan.mgmt_ip)
                    )
                    or []
                ]
                if heard and not wire["ips"]:
                    vlans = getattr(server, "wire_vlans", None)
                    vlans = vlans if isinstance(vlans, dict) else {}
                    said = ", ".join(f"{ip} (VLAN {vlans[ip]})" if ip in vlans else ip for ip, _ in heard)
                    wire["note"] = f"address heard on the sandbox network (ARP): {said}" + (
                        "" if untimed else f" {restore_probe.fmt_since(now() - boot_at)} after the start"
                    )
                if heard:
                    wire["ips"] = heard
                    if not is_lxc:
                        agent["state"] = "wire"
            if discovered or wire["ips"]:
                # Our DHCP's IP first (stable sort keeps the agent order otherwise).
                ordered = sorted(discovered or wire["ips"], key=lambda n: n[0] != plan.primary_ip)
                targets = [{"ip": ip, "ports": plan.tcp_ports, "prefix": pfx} for ip, pfx in ordered]
                ips = [ip for ip, _ in ordered]
            else:
                # No agent IP yet → try the DHCP-assigned management-range IP.
                targets = [{"ip": plan.primary_ip, "ports": plan.tcp_ports, "prefix": plan.sandbox_prefix}]
                ips = [plan.primary_ip] if plan.primary_ip else []
        if ips:
            if run_id is not None:
                db_restore.update_run(run_id, detected_ip=ips[0])
            try:
                checks = probe_fn(server, plan.mgmt_ip, targets)
            except Exception as exc:
                if now() >= deadline:
                    raise
                logger.info("restore probe pass failed, retrying: %s", exc)
                result, checks = "limited", {"note": f"probe pass failed: {exc}"}
            else:
                # Passed once every check has answered, in whichever round: judged on all rounds together.
                checks = {
                    ip: dict(r, ports=dict(r["ports"])) for ip, r in restore_probe.merge_rounds(seen, checks).items()
                }
                result = restore_probe.classify_multi(
                    checks, ips, require_icmp=plan.require_icmp, tcp_ports=plan.tcp_ports, had_ip=True
                )
                if not untimed:
                    restore_probe.note_first_green(since_boot, checks, now() - boot_at)
                if on_first_green and restore_probe.green_check_labels(checks):
                    on_first_green()
                    on_first_green = None
        else:
            result, checks = "limited", {"note": "no target IP yet (no DHCP address, override, or guest agent)"}
        # Persist this pass's checks so the live card can list the ones already
        # green (and the detected IP above) while the window keeps probing.
        if result != "passed":
            busy, figures, work["load"] = _busy(server, plan)
            work["busy"] = busy and now() < hard
            if busy:
                work["last"], work["peak"], work["quiet"] = now(), figures, ""
                deadline = min(now() + plan.window, hard)
            elif figures:
                work["quiet"] = figures
            if run_id is not None:  # the live card counts to the hard end while it works, else to the window's
                until = hard if work["busy"] else deadline
                db_restore.update_run(run_id, probe_ends_at=_utcnow() + timedelta(seconds=max(0.0, until - now())))
        else:
            work["busy"], work["load"], agent["state"] = False, None, ""
        checks = stamped(checks)
        if run_id is not None:
            db_restore.update_run(run_id, checks=checks)
        if result == "passed" or now() >= deadline:
            return result, checks
        # Fixed cadence: next check ~interval after this one STARTED, so a slow
        # pass never stretches the rhythm (two ports coming up are shown within one
        # interval, not several seconds later).
        sleep(max(0.0, plan.interval - (now() - pass_start)))


def execute(
    run_id: int,
    plan: RunPlan,
    server: Any,
    *,
    production_hosts: set[str],
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    probe_fn: Callable[[Any, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> str:
    """Run the full pipeline for ``run_id`` and persist the outcome. Returns the
    final status (passed/limited/failed/error/held/cancelled)."""
    _scope_agent(server, run_id)
    probe_fn = probe_fn or (lambda s, ip, t: s.probe(ip, t, plan.require_icmp))
    should_cancel = should_cancel or (lambda: db_restore.cancel_requested(run_id))

    def _checkpoint() -> None:
        if should_cancel():
            raise RestoreCancelled("restore cancelled by operator")

    start = now()
    db_restore.update_run(
        run_id,
        status="running",
        started_at=_utcnow(),
        restore_vmid=plan.restore_vmid,
        helper_vmid=plan.helper_vmid,
        vlan_tag=plan.vlan_tag,
        mgmt_ip=plan.mgmt_ip,
        source_pbs=plan.source.get("pbs"),
        source_datastore=plan.source.get("datastore"),
        source_namespace=plan.source.get("namespace"),
        snapshot_id=plan.snapshot_id,
        target_storages=list(dict.fromkeys([plan.target_storage, *(plan.disk_targets or {}).values()])),
        disk_targets=plan.disk_targets or None,
    )
    result = "error"
    checks: dict[str, Any] = {}
    log_text: str | None = None
    # Per-phase wall-clock, so a finished run shows WHERE its time went. "setup"
    # is the pre-flight housekeeping (host-identity check, reap, sandbox bridge)
    # before the first named phase; _enter_phase closes the previous phase and
    # opens the next (and keeps the live `phase` field in step). The data copy's
    # own restoring/finalizing flip (per progress tick) stays under "restoring".
    phase_timings: dict[str, float] = {}
    _phase = {"name": "setup", "since": start}
    _boot = {"started": False}

    def _enter_phase(name: str) -> None:
        t = now()
        phase_timings[_phase["name"]] = phase_timings.get(_phase["name"], 0.0) + (t - _phase["since"])
        _phase["name"], _phase["since"] = name, t
        db_restore.mark_phase(run_id, name)

    try:
        server.verify_host_identity(production_hosts)
        server.reap(owned_vmids())
        server.ensure_sandbox_bridge()
        # Pre-flight: read just the backup's config (cheap, ~1s) before paying for
        # a helper and a long restore. A wrong PBS key / missing permission /
        # unreachable PBS aborts here with the real reason and NO helper churn,
        # instead of the old pattern (helper flashes up, restore dies at config
        # extraction, every retry repeats it). Inconclusive errors fall through to
        # the normal restore, so a working backup is never falsely blocked.
        _checkpoint()
        _enter_phase("preflight")
        backup_config = server.preflight_check(plan.source, plan.snapshot_id)
        profile = restore_estimate.remember(run_id, plan.source, plan.snapshot_id)  # which stretches hold data
        _note_unfit_efi(server, backup_config, profile)
        # Bring the helper up FIRST and fail fast (≤60s) if it can't be reached.
        # A restore is expensive (minutes, many GB), so don't pay for it when the
        # cheap helper — which must serve the guest's DHCP and answer probes —
        # never comes up. (We can revert to overlapping the two with the VM boot
        # once reachability is rock-solid.)
        _checkpoint()
        _enter_phase("helper")
        server.provision_helper(
            plan.helper_vmid,
            plan.vlan_tag,
            plan.mgmt_ip,
            plan.sandbox_ip,
            plan.primary_ip,
            plan.sandbox_prefix,
            plan.guest_vlan,
            plan.label,
        )
        _checkpoint()
        _enter_phase("restoring")
        server.restore(
            plan.restore_vmid,
            plan.source,
            plan.snapshot_id,
            plan.target_storage,
            on_progress=_progress_updater(server, run_id, plan.restore_vmid, plan.guest_type),
            on_task=lambda upid: db_restore.update_run(run_id, task_upid=upid),
            should_cancel=should_cancel,
            disk_targets=plan.disk_targets,
            guest_type=plan.guest_type,
        )
        _checkpoint()
        _enter_phase("network")
        server.rewrite_config_for_sandbox(
            plan.restore_vmid, plan.vlan_tag, plan.guest_type, plan.guest_vlan, name=plan.label
        )
        # Never start while the restore still holds the config lock — a restore
        # that is still running (e.g. after an app restart resumed the tail, or a
        # stale task) would make the start fail with "can't lock file". Wait for
        # the lock to clear, then start.
        _is_lxc = plan.guest_type == "lxc"
        server.wait_unlocked(plan.restore_vmid, is_lxc=_is_lxc)
        # "booting" runs from the start command until the first check turns green;
        # from there on it is "probing" (no green at all: see the phase close below).
        _enter_phase("booting")
        _answer_dns(server, plan)  # before the guest boots: its first lookups come within seconds
        boot_at = now()
        server.start_lxc(plan.restore_vmid) if _is_lxc else server.start(plan.restore_vmid)
        _open_lxc_vlans(server, plan)
        _boot["started"] = True
        if plan.primary_ip:
            db_restore.update_run(run_id, detected_ip=plan.primary_ip)  # recorded/override IP
        result, checks = _probe_loop(
            server,
            plan,
            now=now,
            sleep=sleep,
            probe_fn=probe_fn,
            run_id=run_id,
            should_cancel=should_cancel,
            on_first_green=lambda: _enter_phase("probing"),
            boot_at=boot_at,
        )
        if result != "passed":
            log_text = _failure_diag(server, plan, checks.get(restore_probe.AGENT_NOTE))
    except RestoreCancelled as exc:
        logger.info("restore run %s cancelled: %s", run_id, exc)
        result = "cancelled"
        checks = {"note": "cancelled by operator"}
    except Exception as exc:
        logger.warning("restore run %s failed: %s", run_id, exc)
        result = "error"
        checks = {"error": str(exc)}
        # Lead the log with the REAL reason (e.g. "wrong PBS key", a restore that
        # timed out, the helper agent unreachable). Network diagnostics are only
        # appended when a VM was actually restored and started — a restore that
        # failed at config extraction (wrong key, no permission, PBS unreachable)
        # leaves no guest, so probing a sandbox for an "unreachable VM" that never
        # booted is pure noise that hides the real cause.
        log_text = _error_log(server, plan, str(exc))

    # Close the phase in flight (success, failure or cancel) so its time counts.
    # Still "booting" after the start means no check ever turned green: we don't
    # know how fast it booted, so booting is unknown (None, shown as "–" — not
    # "never booted") and the whole wait counts as probing.
    closing = "probing" if _phase["name"] == "booting" and _boot["started"] else _phase["name"]
    phase_timings[closing] = phase_timings.get(closing, 0.0) + (now() - _phase["since"])
    duration = int(now() - start)
    timings: dict[str, int | None] = {k: round(v) for k, v in phase_timings.items()}
    if closing != _phase["name"]:
        timings["booting"] = None
    return _finalize(run_id, plan, result, checks, duration, server, log=log_text, phase_timings=timings)


def _finalize(
    run_id: int,
    plan: RunPlan,
    result: str,
    checks: dict,
    duration: int,
    server: Any,
    log: str | None = None,
    phase_timings: dict[str, int] | None = None,
) -> str:
    if result != "passed" and plan.hold_on_failure and result in ("failed", "error"):
        # Keep the restored VM for inspection, but DISCARD the helper: it is cheap
        # and its only scarce resource — the management IP — would otherwise be
        # tied up for the whole hold window (spec §15). A re-test re-provisions a
        # fresh helper. The VM's vmid + sandbox VLAN stay reserved; helper_vmid +
        # mgmt_ip are cleared so the allocator frees them.
        if plan.helper_vmid:
            try:
                if server.exists(plan.helper_vmid, is_lxc=True):
                    server.destroy(plan.helper_vmid, is_lxc=True)
            except Exception as exc:
                logger.warning("held: discarding helper %s failed: %s", plan.helper_vmid, exc)
        db_restore.record_run_result(
            run_id,
            plan.vm_id,
            result,
            duration_seconds=duration,
            checks=checks,
            log=log,
            status="held",
            phase_timings=phase_timings,
        )
        db_restore.update_run(run_id, helper_vmid=None, mgmt_ip=None)
        return "held"

    # Teardown (passed/limited, or failed without hold): reap this env.
    _teardown(server, plan)
    db_restore.record_run_result(
        run_id, plan.vm_id, result, duration_seconds=duration, checks=checks, log=log, phase_timings=phase_timings
    )
    if result in ("failed", "error"):
        db_restore.schedule_retry(plan.vm_id, plan.retry_days)
    else:
        db_restore.set_vm_next_run(plan.vm_id, None)  # cadence governs again
    return result


def _teardown(server: Any, plan: RunPlan, sleep: Callable[[float], None] = time.sleep, *, confirm: bool = True) -> None:
    # Only act on guests that actually exist — a run that errored before the
    # restore leaves no VM, so shutting it down would just spam task errors.
    steps = []
    is_lxc = plan.guest_type == "lxc"
    try:
        # Hard-stop + destroy, no graceful shutdown: a restored prod VM has no
        # working guest agent in the sandbox, so an ACPI shutdown just times out
        # (60s) holding the config lock, which then blocks the destroy. destroy()
        # force-stops and waits before purging. A container lives under the lxc
        # endpoint, so the existence check and destroy must use is_lxc.
        if server.exists(plan.restore_vmid, is_lxc=is_lxc):
            steps.append(lambda: server.destroy(plan.restore_vmid, is_lxc=is_lxc))
        if server.exists(plan.helper_vmid, is_lxc=True):
            steps.append(lambda: server.destroy(plan.helper_vmid, is_lxc=True))
    except Exception as exc:
        logger.warning("teardown existence check failed: %s", exc)
    for fn in steps:
        try:
            fn()
        except Exception as exc:
            logger.warning("teardown step failed: %s", exc)
    if confirm:
        _confirm_gone(server, plan, sleep)
    try:
        server.reap(owned_vmids())
    except Exception as exc:
        logger.warning("reap after teardown failed: %s", exc)


TEARDOWN_ROUNDS = 12  # with 10 s between them: two minutes for a guest that would not go


def _confirm_gone(server: Any, plan: RunPlan, sleep: Callable[[float], None]) -> None:
    """Return only when the host no longer lists the run's test guest and helper. The caller records the
    run's end after this, and that frees the queue: the next run takes the same vmids at once and is refused
    while one is still there ("CT … already exists"). ``exists`` reads an unreachable host as "not there"
    and a failed destroy is only logged, so the host's own guest list decides here, and a guest still
    listed is destroyed again. Gives up after ``TEARDOWN_ROUNDS`` so a broken host cannot hold a run for ever."""
    listed = getattr(server, "present_vmids", None)
    if not callable(listed):
        return
    guests = [(plan.restore_vmid, plan.guest_type == "lxc"), (plan.helper_vmid, True)]
    left: list[int] = []
    for attempt in range(TEARDOWN_ROUNDS):
        try:
            found = listed()
            if not isinstance(found, (set, frozenset, list, tuple)):
                return  # no guest list to judge by
            present = {int(v) for v in found}
        except Exception as exc:
            logger.warning("teardown: guest list not read (round %s): %s", attempt + 1, exc)
            sleep(10.0)
            continue
        left = [int(vmid) for vmid, _ in guests if vmid and int(vmid) in present]
        if not left:
            return
        for vmid, is_lxc in guests:
            if vmid and int(vmid) in left:
                try:
                    server.destroy(vmid, is_lxc=is_lxc)
                except Exception as exc:
                    logger.warning("teardown: destroying %s again failed: %s", vmid, exc)
        sleep(10.0)
    logger.warning("teardown: not confirmed gone after %s rounds: %s", TEARDOWN_ROUNDS, left or "guest list unread")


def _error_log(server: Any, plan: RunPlan, error: str) -> str:
    """Run log for a run that errored out with an exception. Leads with the real
    reason, and only appends sandbox/helper network diagnostics when the restored
    VM actually exists — a restore that never produced a guest (wrong PBS key,
    missing permission, PBS unreachable, …) would otherwise be buried under a
    misleading "guest unreachable / no NIC configured" diagnosis of a VM that was
    never created."""
    reason = (error or "").strip() or "unknown error"
    parts = [f"Restore failed\n  {reason}"]
    try:
        vm_exists = bool(plan.restore_vmid) and server.exists(plan.restore_vmid, is_lxc=plan.guest_type == "lxc")
    except Exception as exc:
        logger.debug("restore_vmid existence check failed: %s", exc)
        vm_exists = False
    if vm_exists:
        diag = _failure_diag(server, plan)
        if diag:
            parts.append(diag)
    return "\n\n".join(parts)


def _open_lxc_vlans(server: Any, plan: RunPlan) -> None:
    """A started container's sandbox ports carry every VLAN, so one it tags itself is heard (a VM's config
    says so; a host may refuse that in a container's). Not with a VLAN the operator entered. Never raises."""
    if plan.guest_type != "lxc" or plan.guest_vlan or not callable(getattr(server, "open_lxc_vlans", None)):
        return
    try:
        server.open_lxc_vlans(plan.restore_vmid, plan.vlan_tag)
    except Exception as exc:
        logger.debug("container ports not opened for its VLANs: %s", exc)


def _failure_diag(server: Any, plan: RunPlan, agent_note: Any = None) -> str | None:
    """Best-effort network diagnosis for the run log when a test does not pass —
    the sandbox/guest path AND the helper's management leg, over host SSH while the
    helper still exists. So an 'agent unreachable' failure records WHY (agent down
    inside the helper / L2-ARP / IP-not-applied / port blocked), not a bare
    timeout. Never raises; returns None when nothing could be gathered."""
    parts: list[str] = []
    if isinstance(agent_note, str) and agent_note:
        # First: what the test went by. Without it a failure on the fallback address reads like a dead guest.
        parts.append(f"Guest agent of the restored VM: {agent_note}")
    try:
        # A container has no guest agent; read its live IP(s) from the lxc config.
        nics = (server.lxc_nics if plan.guest_type == "lxc" else server.guest_agent_nics)(plan.restore_vmid)
        diag_ips = [ip for ip, _ in (nics or [])]
        if not diag_ips and plan.primary_ip:
            diag_ips = [plan.primary_ip]
        sbx = server.probe_netdiag(
            plan.helper_vmid,
            diag_ips,
            restore_vmid=plan.restore_vmid,
            ports=plan.tcp_ports,
            guest_type=plan.guest_type,
        )
        if sbx:
            parts.append(sbx)
    except Exception as exc:
        logger.debug("probe netdiag failed: %s", exc)
    try:
        mgmt = server.mgmt_netdiag(plan.helper_vmid, plan.mgmt_ip)
        if mgmt:
            parts.append(mgmt)
    except Exception as exc:
        logger.debug("mgmt netdiag failed: %s", exc)
    return "\n\n".join(parts) or None


def retest_held(run_id: int, server: Any, plan: RunPlan, *, probe_fn=None, now=time.monotonic, sleep=time.sleep) -> str:
    """Re-probe a held environment (no new restore). Returns the new result; on
    'passed' the caller offers to promote."""
    _scope_agent(server, run_id)
    probe_fn = probe_fn or (lambda s, ip, t: s.probe(ip, t, plan.require_icmp))
    result, checks = _probe_loop(
        server, plan, now=now, sleep=sleep, probe_fn=probe_fn, run_id=run_id, boot_at=float("nan")
    )
    db_restore.update_run(run_id, checks=checks)
    return result


def promote_held(run_id: int, plan: RunPlan, server: Any, *, duration_seconds: int = 0) -> None:
    """Document a (re-tested, green) held run as a successful restore and reap."""
    _teardown(server, plan)
    db_restore.record_run_result(
        run_id,
        plan.vm_id,
        "passed",
        duration_seconds=duration_seconds,
        evidence_note="promoted after manual fix + green re-test",
    )
    db_restore.set_vm_next_run(plan.vm_id, None)


def reap_held(run_id: int, plan: RunPlan, server: Any) -> None:
    """Discard a held environment without documenting success; schedule a retry."""
    _teardown(server, plan)
    run = db_restore.get_run(run_id)
    result = run["result"] if run and run.get("result") in ("failed", "error") else "failed"
    db_restore.record_run_result(
        run_id, plan.vm_id, result, duration_seconds=run.get("duration_seconds") or 0, status=result
    )
    db_restore.schedule_retry(plan.vm_id, plan.retry_days)


def reconcile_on_startup() -> None:
    """On restart, a run left in 'running' must NOT be orphaned — while it is
    'running' its VMs stay owned, so the reaper won't destroy a restore that is
    still progressing on the PVE host (a deploy must not interrupt it). Only if
    the restore server is no longer configured — so we cannot resume or even
    reach the host — do we mark such runs error. Resumable runs are left
    'running' for the resume pass (``sync.reconcile_and_resume_restores``)."""
    from app.services import restore_config

    if restore_config.load() is not None:
        return
    for r in db_restore.list_runs(limit=500, status="running"):
        db_restore.update_run(r["id"], status="error", result="error", finished_at=_utcnow())


# Phases a run passes before its restore task exists on the host.
_PRE_RESTORE_PHASES = (None, "setup", "preflight", "helper")


def _note_unfit_efi(server: Any, backup_config: Any, profile: Any) -> None:
    """Tell the server when the backup's EFI disk has the other firmware format than its config names: the
    test guest then gets a new EFI disk before its start (restore_server._replace_unfit_efi) and the run
    says so."""
    efi = (profile.get("efidisk0") if isinstance(profile, dict) else None) or {}
    server.efi_unfit = efi_mismatch(
        backup_config if isinstance(backup_config, str) else "", efi.get("size") if isinstance(efi, dict) else None
    )


def _reread_backup_config(run_id: int, plan: RunPlan, server: Any) -> None:
    """A resumed run's server is a new object and knows nothing of the backup's config, on which the guest's
    CPU model and EFI disk are judged before its start: read it again. Never raises — a guest that cannot
    be judged starts as it was restored."""
    try:
        backup_config = server.preflight_check(plan.source, plan.snapshot_id)
        _note_unfit_efi(server, backup_config, (db_restore.get_run(run_id) or {}).get("data_profile"))
    except Exception as exc:
        logger.info("resume: backup config of run %s not read again: %s", run_id, str(exc)[:200])


def resume_run(
    run_id: int,
    plan: RunPlan,
    server: Any,
    upid: str | None,
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    probe_fn: Callable[[Any, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> str:
    """Resume a restore whose app process restarted mid-run — a deploy MUST NOT
    interrupt or tear down a running restore.

    ``qmrestore`` runs detached on the PVE host, so the data copy keeps going
    across an app restart; this re-attaches and finishes the tail. The one rule
    that makes a deploy safe: **never touch a restore that is still in progress,
    and never destroy what is already healthy.**

    - Re-attach to the running PVE task (by UPID; discovered from the host if the
      UPID was lost because the deploy hit before it was persisted) and wait for
      it to finish.
    - Then wait for the config lock to clear *before* any config write or boot.
      If it is still locked, the restore is genuinely mid-copy and we could not
      attach — LEAVE the run 'running' (resumed again next pass) and tear nothing
      down. (This also fixes the "VM is locked (create)" that used to abort and
      then destroy the very VM being restored.)
    - PRESERVE the existing environment: the helper is (re)built only when it is
      actually gone — not on every deploy — and the NICs/boot are redone only
      when the VM is not already running. So a deploy during a restore, or during
      its probe window, is a no-op instead of a teardown.
    """
    _scope_agent(server, run_id)
    probe_fn = probe_fn or (lambda s, ip, t: s.probe(ip, t, plan.require_icmp))
    should_cancel = should_cancel or (lambda: db_restore.cancel_requested(run_id))
    start = now()
    # The isolated sandbox bridge is runtime-created (ip link); guarantee it is up
    # again (idempotent — also covers a host reboot during the downtime).
    try:
        server.ensure_sandbox_bridge()
    except Exception as exc:
        logger.warning("resume: ensure_sandbox_bridge (continuing): %s", exc)
    # Re-attach to the still-running restore task. If the UPID was lost, find the
    # live restore task for this vmid on the host so we still wait for it.
    if not upid:
        try:
            upid = server.find_running_restore_upid(plan.restore_vmid)
        except Exception as exc:
            logger.debug("resume: restore-task discovery (ignored): %s", exc)
    # Interrupted BEFORE the restore task began (setup/preflight/helper): nothing
    # on the host is worth resuming, and waiting for a VM that will never appear
    # only ended in the "stuck" self-heal as an error. Drop the half-built helper
    # and put the run back into the queue — it simply starts over.
    _is_lxc = plan.guest_type == "lxc"
    phase = (db_restore.get_run(run_id) or {}).get("phase")
    if not upid and phase in _PRE_RESTORE_PHASES:
        try:
            vm_there = server.exists(plan.restore_vmid, is_lxc=_is_lxc)
        except Exception as exc:
            logger.debug("resume: restore-VM existence check (ignored): %s", exc)
            vm_there = True  # unsure → take the normal resume path
        if not vm_there:
            try:
                if plan.helper_vmid and server.exists(plan.helper_vmid, is_lxc=True):
                    server.destroy(plan.helper_vmid, is_lxc=True)
            except Exception as exc:
                logger.warning("resume: dropping helper of run %s failed: %s", run_id, exc)
            if db_restore.requeue_run(run_id):
                logger.info("resume: run %s was interrupted before its restore began — re-queued", run_id)
                return "queued"
    result = "error"
    checks: dict[str, Any] = {}
    try:
        if upid:
            server.poll_task(
                upid,
                on_progress=_progress_updater(server, run_id, plan.restore_vmid, plan.guest_type),
                now=now,
                sleep=sleep,
                should_cancel=should_cancel,
            )
        # Never write config or boot while the restore still holds the flock. If it
        # does not clear, the restore is still in progress — leave the run 'running'
        # and tear NOTHING down; the next resume pass picks it up.
        try:
            server.wait_unlocked(plan.restore_vmid, is_lxc=_is_lxc, sleep=sleep)
        except RestoreCancelled:
            raise
        except Exception:
            logger.warning(
                "resume: VM %s still locked (restore in progress) — leaving run %s 'running', no teardown",
                plan.restore_vmid,
                run_id,
            )
            return "running"
        # Lock clear → the restore finished. Finish the tail without disturbing what
        # is already healthy: keep a present helper, (re)build only a gone one; only
        # re-point NICs + boot when the guest is not already running.
        running = server.is_running(plan.restore_vmid, is_lxc=_is_lxc)
        if not server.exists(plan.helper_vmid, is_lxc=True):
            server.provision_helper(
                plan.helper_vmid,
                plan.vlan_tag,
                plan.mgmt_ip,
                plan.sandbox_ip,
                plan.primary_ip,
                plan.sandbox_prefix,
                plan.guest_vlan,
                plan.label,
            )
        if not running:
            db_restore.mark_phase(run_id, "network")
            if not _is_lxc:
                _reread_backup_config(run_id, plan, server)
            server.rewrite_config_for_sandbox(
                plan.restore_vmid, plan.vlan_tag, plan.guest_type, plan.guest_vlan, name=plan.label
            )
            db_restore.mark_phase(run_id, "booting")
            try:
                server.start_lxc(plan.restore_vmid) if _is_lxc else server.start(plan.restore_vmid)
            except Exception as exc:
                logger.debug("resume: start (maybe already running): %s", exc)
            _open_lxc_vlans(server, plan)
        # Advance the phase to probing — without this a resumed run kept the stale
        # "finalizing" (Cache-Flush) the restore's last 100% progress callback set,
        # so the card showed "finalizing" while it was really checking reachability.
        # A guest booted before the restart keeps its booting/probing mark; one
        # booted just now is "booting" until its first check turns green.
        # (Also replaces a stale "finalizing" from the restore's last progress tick.)
        last = _last_mark(run_id)
        if last not in ("booting", "probing"):
            db_restore.mark_phase(run_id, "probing")
        else:
            db_restore.update_run(run_id, phase=last)

        def _first_green() -> None:
            if _last_mark(run_id) == "booting":
                db_restore.mark_phase(run_id, "probing")

        result, checks = _probe_loop(
            server,
            plan,
            now=now,
            sleep=sleep,
            probe_fn=probe_fn,
            run_id=run_id,
            should_cancel=should_cancel,
            on_first_green=_first_green,
            boot_at=_boot_at(run_id, now),
            timed=((db_restore.get_run(run_id) or {}).get("checks") or {}).get(restore_probe.SINCE_BOOT),
        )
    except RestoreCancelled as exc:
        logger.info("restore run %s cancelled during resume: %s", run_id, exc)
        result = "cancelled"
        checks = {"note": "cancelled by operator"}
    except Exception as exc:
        logger.warning("restore run %s resume failed: %s", run_id, exc)
        # Last safety net: if the restore is somehow still locked/in-progress, do
        # NOT finalize (which would tear the live VM down). Leave it 'running'.
        try:
            if server.exists(plan.restore_vmid) and server.vm_locked(plan.restore_vmid):
                logger.warning("resume: run %s not finalized — restore still locked", run_id)
                return "running"
        except Exception as exc2:
            logger.debug("resume: lock recheck (ignored): %s", exc2)
        result = "error"
        checks = {"error": str(exc)}
    # The run started before the app restart: measure from its recorded
    # started_at, not from this resume — else a deploy mid-run cuts the duration
    # down to the tail (a 20-minute restore showing 0:00).
    run = db_restore.get_run(run_id) or {}
    duration = _seconds_since(run.get("started_at"))
    if duration is None:
        duration = int(now() - start)
    # Per-phase timings from the marks the run left on its way (also before the
    # restart) — a resumed run shows where its time went like any other.
    timings = timings_from_marks(run.get("started_at"), run.get("phase_marks"), _utcnow())
    return _finalize(run_id, plan, result, checks, duration, server, phase_timings=timings)


def _boot_at(run_id: int, now: Callable[[], float]) -> float:
    """The VM's start command of a resumed run on the ``now`` clock: its last "booting" mark. NaN (nothing is
    timed) when the run has none."""
    for phase, at in reversed((db_restore.get_run(run_id) or {}).get("phase_marks") or []):
        if phase == "booting":
            try:
                return now() - (_utcnow() - datetime.fromisoformat(at)).total_seconds()
            except TypeError, ValueError:
                break
    return float("nan")


def _last_mark(run_id: int) -> str | None:
    marks = (db_restore.get_run(run_id) or {}).get("phase_marks") or []
    return marks[-1][0] if marks else None


def timings_from_marks(started_at: Any, marks: Any, end: datetime) -> dict[str, int | None] | None:
    """``{phase: seconds}`` from the run's start, its ``phase_marks`` ([[phase, iso
    timestamp], …]) and its end. The time before the first mark is "setup". A run
    still "booting" at the end never saw a green check: as in ``execute``, booting
    is unknown (None, shown as "–") and the wait counts as probing. None without start or marks (runs
    from before the marks existed)."""
    if not isinstance(started_at, datetime) or not marks:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    points: list[tuple[str, datetime]] = [("setup", started_at)]
    for item in marks:
        try:
            ts = datetime.fromisoformat(item[1])
        except TypeError, ValueError, IndexError:
            continue
        points.append((str(item[0]), ts if ts.tzinfo else ts.replace(tzinfo=UTC)))
    out: dict[str, float] = {}
    for (phase, t0), (_next, t1) in zip(points, [*points[1:], ("", end)], strict=True):
        out[phase] = out.get(phase, 0.0) + max(0.0, (t1 - t0).total_seconds())
    no_green = points[-1][0] == "booting"
    if no_green:
        out["probing"] = out.get("probing", 0.0) + out.pop("booting")
    timings: dict[str, int | None] = {k: round(v) for k, v in out.items()}
    if no_green:
        timings["booting"] = None
    return timings


def fits_disk(free_bytes: int | None, needed_bytes: int | None, safety: float = 1.2) -> bool:
    """Whether a restore of ``needed_bytes`` fits in ``free_bytes`` (spec §15
    RAM/disk skip). Unknown sizes optimistically fit."""
    if not free_bytes or not needed_bytes:
        return True
    return free_bytes >= needed_bytes * safety


# The host always keeps a slice of RAM for itself: 10%, but at least 10 GiB.
RAM_RESERVE_FRACTION = 0.10
RAM_RESERVE_MIN_BYTES = 10 * 1024**3


def ram_reserve_bytes(total_bytes: int | None) -> int:
    """How much RAM stays reserved for the host: max(10% of total, 10 GiB)."""
    if not total_bytes:
        return RAM_RESERVE_MIN_BYTES
    return max(int(total_bytes * RAM_RESERVE_FRACTION), RAM_RESERVE_MIN_BYTES)


def fits_ram(free_bytes: int | None, total_bytes: int | None, needed_bytes: int | None) -> bool:
    """Whether a guest needing ``needed_bytes`` of RAM can boot while leaving the
    host its reserve (10%, min 10 GiB). Unknown guest RAM optimistically fits."""
    if not needed_bytes:
        return True
    if free_bytes is None:
        return True
    usable = free_bytes - ram_reserve_bytes(total_bytes)
    return usable >= needed_bytes


def _progress_updater(server: Any, run_id: int, vmid: int, guest_type: str = "qemu") -> Callable[[dict], None]:
    """A stateful ``on_progress`` that turns pbs-restore's per-disk 0–100%% into
    overall progress across all the guest's volumes. pbs-restore reports "read N
    bytes" per disk and resets it at each disk, so sum it: completed disks' bytes
    (added when the next disk's ``drive-…`` line appears) plus the current disk's
    read, over the guest's total disk size (storage content). Monotonic. Falls back
    to the raw per-disk percent until the total is known, so an unrecognised log
    format or a server that can't report sizes behaves exactly as before."""
    st = {"done_base": 0, "cur_read": 0, "cur_drive": None, "total": None, "floor": 0}
    # Per-disk percent ("scsi0": 100), for the disk bar. Seeded from the run, so a
    # resume after an app restart keeps the disks already copied.
    try:
        seed = db_restore.get_run(run_id) or {}
        disks: dict[str, int] = dict(seed.get("disk_progress") or {})
    except Exception:
        seed, disks = {}, {}
    # Which stretches of each disk hold data (restore_estimate): with it the percent counts the data
    # restored, not the position on the disk, which races through empty stretches.
    work: dict[str, Any] = {
        "profile": seed.get("data_profile") or None,
        "finished": {dev for dev, pct in disks.items() if pct >= 100},
    }
    if work["profile"] and (seed.get("phase") or "") == "restoring":
        st["floor"] = min(99, int(seed.get("percent") or 0))  # resumed: not below what was shown

    def by_data(p: dict[str, Any], fields: dict[str, Any]) -> None:
        profile, dev = work["profile"], _disk_dev(st["cur_drive"] or "")
        if not profile or "bytes_total" in p or fields.get("percent", 0) >= 100:
            return
        if dev not in profile:
            work["profile"] = None  # a disk the index did not list: the profile is not this restore's
            return
        if "zero_bytes" in p and not restore_estimate.zeroes_agree(profile[dev], st["cur_read"], p["zero_bytes"]):
            logger.info("restore run %s: zero bytes of %s do not fit the index profile; dropped", run_id, dev)
            work["profile"] = None
            return
        share = restore_estimate.work_done(profile, work["finished"], dev, st["cur_read"])
        if share is not None:
            fields["percent"] = min(99, int(share * 100))

    def on_progress(p: dict[str, Any]) -> None:
        drive = p.get("drive")
        read = int(p.get("bytes_done") or 0)
        if drive and drive != st["cur_drive"]:
            if st["cur_drive"] is not None:
                st["done_base"] += st["cur_read"]  # the previous disk is fully restored
                disks[_disk_dev(st["cur_drive"])] = 100
                work["finished"].add(_disk_dev(st["cur_drive"]))
            st["cur_drive"] = drive
            st["cur_read"] = 0
            try:  # (re)read the total as disks are allocated; max() keeps it from shrinking
                st["total"] = max(st["total"] or 0, server.restore_total_bytes(vmid, guest_type)) or None
            except Exception as exc:
                logger.debug("restore_total_bytes during progress failed: %s", exc)
        if read > st["cur_read"]:
            st["cur_read"] = read  # read climbs within a disk
        fields = overall_restore_fields(st["done_base"] + st["cur_read"], st["total"]) if drive else None
        if fields:
            fields = dict(fields)
            by_data(p, fields)
            if fields["percent"] < 100:  # never backwards, also when the profile is dropped
                fields["percent"] = st["floor"] = max(st["floor"], fields["percent"])
        fields = dict(fields or _progress_fields(p))
        if drive and "percent" in p:
            disks[_disk_dev(drive)] = max(disks.get(_disk_dev(drive), 0), min(100, int(p["percent"])))
            fields["disk_progress"] = dict(disks)
        db_restore.update_run(run_id, **fields)

    return on_progress


def _disk_dev(drive: str) -> str:
    """pbs-restore's archive drive name → the guest's disk key: "drive-scsi0" → "scsi0"."""
    return drive.removeprefix("drive-")


def _progress_fields(p: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "percent" in p:
        out["percent"] = p["percent"]
        # The data copy is done at 100% but the task keeps running: Proxmox then
        # rescans volumes and the slow target flushes its write cache (can take
        # minutes). Show that as its own step instead of a frozen 100%. Derive the
        # phase from the CURRENT percent every time, not just set it once at 100:
        # PBS logs "progress 100%" per disk, so a multi-disk guest hits 100 on its
        # first disk early — the phase must fall back to "restoring" while the next
        # disk copies, and only read "finalizing" once the last line is a true 100%.
        out["phase"] = "finalizing" if p["percent"] >= 100 else "restoring"
    if "bytes_done" in p:
        out["bytes_done"] = p["bytes_done"]
    if "bytes_total" in p:
        out["bytes_total"] = p["bytes_total"]
    return out


def _seconds_since(started_at: Any) -> int | None:
    """Wall-clock seconds since ``started_at`` (a datetime; naive = UTC), or
    ``None`` when it is missing."""
    if started_at is None or not hasattr(started_at, "tzinfo"):
        return None
    if started_at.tzinfo is None:
        from datetime import UTC

        started_at = started_at.replace(tzinfo=UTC)
    return max(0, int((_utcnow() - started_at).total_seconds()))


def _utcnow():
    from datetime import UTC, datetime

    return datetime.now(UTC)
