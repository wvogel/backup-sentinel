"""Probe agent + result classification for restore testing.

The helper container runs a small **probe agent** on the isolated sandbox L2:
ICMP echo and TCP socket connects against the restored VM's IP(s). It returns
structured JSON; the worker collects it over the helper's **management** leg
(spec §10). This module holds the embedded agent script, a thin worker-side
client (injectable transport, so it is testable without a network), and the
pure result classifier (spec §13).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

RestoreResult = Literal["passed", "limited", "failed"]

# The probe agent script, deployed into the helper LXC. Kept dependency-free
# (BusyBox/Python3 stdlib) so it runs in a tiny image. It reads a JSON request
# {"targets": [{"ip": "...", "ports": [..]}]} and prints one JSON result object:
# {"<ip>": {"icmp": bool, "ports": {"<port>": bool}, "latency_ms": float|None, "ts": epoch}}.
PROBE_AGENT_SCRIPT = r"""#!/usr/bin/env python3
import json, socket, subprocess, sys, time

def icmp(ip):
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True, timeout=3)
        return r.returncode == 0
    except Exception:
        return False

def tcp(ip, port, timeout=2.0):
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True
    except Exception:
        return False

def main():
    req = json.load(sys.stdin)
    out = {}
    for t in req.get("targets", []):
        ip = t["ip"]
        start = time.time()
        ok = icmp(ip)
        out[ip] = {
            "icmp": ok,
            "latency_ms": round((time.time() - start) * 1000, 1) if ok else None,
            "ports": {str(p): tcp(ip, p) for p in t.get("ports", [])},
            "ts": int(time.time()),
        }
    json.dump(out, sys.stdout)

if __name__ == "__main__":
    main()
"""


def classify(
    primary_result: dict[str, Any] | None,
    *,
    require_icmp: bool,
    tcp_ports: list[int],
    had_ip: bool,
) -> RestoreResult:
    """Classify a run from the primary IP's probe result (spec §13).

    - ``passed``  — ICMP ok (unless not required) AND every configured port open.
    - ``failed``  — nothing answered at all.
    - ``limited`` — booted but no IP to probe, or something answered but not all
      that was required.
    """
    if not had_ip or primary_result is None:
        return "limited"

    # Liveness is ICMP or ARP (ARP survives a guest firewall that drops ICMP).
    alive = bool(primary_result.get("icmp")) or bool(primary_result.get("arp"))
    live_ok = alive or not require_icmp
    ports = primary_result.get("ports", {})
    ports_ok = all(ports.get(str(p), False) for p in tcp_ports)

    if live_ok and ports_ok:
        return "passed"

    reachable_anything = alive or any(ports.get(str(p), False) for p in tcp_ports)
    if not reachable_anything:
        return "failed"
    return "limited"


def classify_multi(
    checks: dict[str, Any],
    ips: list[str],
    *,
    require_icmp: bool,
    tcp_ports: list[int],
    had_ip: bool,
) -> RestoreResult:
    """Classify a run across SEVERAL candidate IPs (the guest agent may report
    more than one IPv4). A check counts as green if **any** IP satisfied it:

    - ``passed``  — alive (ICMP or ARP) on some IP (unless liveness not required)
      AND every port green on some IP.
    - ``failed``  — nothing answered on any IP (no ARP, no ICMP, no port).
    - ``limited`` — no IP to probe, or something answered but not all required.

    This is the union across IPs; the caller keeps retrying until the first pass
    where every check is green (or the window elapses)."""
    if not had_ip or not ips:
        return "limited"
    results = [checks.get(ip) or {} for ip in ips]
    # Liveness = ICMP *or* ARP: a guest that answers ARP is up and on the L2 even
    # when its firewall drops ICMP (a Windows guest on a public network). ARP thus
    # satisfies the ``require_icmp`` liveness gate; TCP ports are checked as well.
    alive = any(bool(r.get("icmp")) or bool(r.get("arp")) for r in results)
    live_ok = alive or not require_icmp
    ports_ok = all(any((r.get("ports") or {}).get(str(p), False) for r in results) for p in tcp_ports)
    if live_ok and ports_ok:
        return "passed"
    reachable_anything = alive or any((r.get("ports") or {}).get(str(p), False) for r in results for p in tcp_ports)
    return "limited" if reachable_anything else "failed"


def merge_rounds(seen: dict[str, Any], found: Any) -> dict[str, Any]:
    """Fold one probe round into what the rounds so far found, per IP: a check that answered once stays
    answered (ICMP, ARP, each port). ``seen`` is updated and returned. A restore test proves that every service
    came up after the restore; two services need not answer in the very same round for that (a loaded guest
    answers one connect in time and misses the next)."""
    for ip, result in (found or {}).items() if isinstance(found, dict) else ():
        if not (isinstance(result, dict) and "icmp" in result):
            continue
        kept = seen.setdefault(ip, {"icmp": result.get("icmp"), "arp": result.get("arp"), "ports": {}})
        for key in ("icmp", "arp"):
            kept[key] = True if kept.get(key) or result.get(key) else result.get(key)
        for port, is_open in (result.get("ports") or {}).items():
            kept["ports"][str(port)] = bool(kept["ports"].get(str(port)) or is_open)
    return seen


def green_check_labels(checks: dict[str, Any]) -> list[str]:
    """Short labels for the checks already green across any probed IP, for the
    live restore card while a run is still probing. Liveness first (ICMP, then
    ARP), then open TCP ports in numeric order. Non-probe entries (note/error,
    which are strings) are ignored."""
    if not isinstance(checks, dict):
        return []
    results = [v for v in checks.values() if isinstance(v, dict)]
    labels: list[str] = []
    if any(r.get("icmp") for r in results):
        labels.append("ICMP")
    if any(r.get("arp") for r in results):
        labels.append("ARP")
    open_ports: set[int] = set()
    for r in results:
        for port, ok in (r.get("ports") or {}).items():
            if ok:
                try:
                    open_ports.add(int(port))
                except TypeError, ValueError:
                    continue
    labels.extend(str(p) for p in sorted(open_ports))
    return labels


# Key in a run's ``checks`` for when each check first answered: {chip label: seconds since the VM's start
# command}. Keyed by the chip label ("ICMP", "ARP", "TCP 445"), so nothing that reads probe results (they
# carry "icmp") takes it for one. Recorded from v4.37.0 on; older runs have none.
SINCE_BOOT = "since_boot"
# Key for what the guest agent of the restored VM said during the test (one line of text).
AGENT_NOTE = "agent"
# Key for what the host measured of the guest's work while the test waited (one line of text).
ACTIVITY_NOTE = "activity"
CPU_NOTE = "cpu"  # a string: the custom CPU model the restore host did not know and what the guest got instead
EFI_NOTE = "efi"  # a string: the backup's EFI disk did not fit its config and the test guest got a new one
DNS_NOTE = "dns"  # a string: how many of the guest's name lookups the helper answered (per-guest switch)
# Keys for the live card of a running test: the guest's load right now and the agent's state.
LOAD_NOW = "load"
AGENT_STATE = "agent_state"


def note_first_green(times: dict[str, int], checks: Any, seconds: float) -> None:
    """Remember, for every check green in this pass and not yet timed, the seconds since the VM's start."""
    for chip in check_chips(checks):
        if chip["ok"] and chip["label"] not in times:
            times[chip["label"]] = max(0, round(seconds))


def fmt_since(seconds: Any) -> str:
    """ "48 s" below a minute, "1:36" from there on — as the phase timings read."""
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return ""
    s = round(seconds)
    return f"{s} s" if s < 60 else f"{s // 60}:{s % 60:02d}"


def check_chips(checks: Any) -> list[dict]:
    """What a run checked, one entry per check — ICMP, ARP, each TCP port — as
    ``{"label", "ok"}``; green if ANY probed IP passed it (the same union the
    classifier uses). A green check whose first answer was timed also carries ``since``,
    how long after the VM's start that was ("48 s", "1:36"). Empty for a manual test or a
    run without probe results."""
    if not isinstance(checks, dict):
        return []
    times = checks.get(SINCE_BOOT)
    chips = _chips(checks)
    for c in chips:
        since = fmt_since(times.get(c["label"])) if c["ok"] and isinstance(times, dict) else ""
        if since:
            c["since"] = since
    return chips


def _chips(checks: dict[str, Any]) -> list[dict]:
    results = [r for r in checks.values() if isinstance(r, dict) and "icmp" in r]
    if not results:
        return []
    chips: list[dict] = []
    if any(r.get("icmp") is not None for r in results):
        chips.append({"label": "ICMP", "ok": any(r.get("icmp") for r in results)})
    if any("arp" in r for r in results):
        chips.append({"label": "ARP", "ok": any(r.get("arp") for r in results)})
    ports: list[str] = []
    for r in results:
        ports += [p for p in (r.get("ports") or {}) if p not in ports]
    for p in ports:
        chips.append({"label": f"TCP {p}", "ok": any((r.get("ports") or {}).get(p) for r in results)})
    return chips


def probe_once(
    mgmt_ip: str,
    token: str,
    targets: list[dict[str, Any]],
    *,
    transport: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]],
) -> dict[str, Any]:
    """Query the helper's probe agent over its management IP for one pass.

    ``transport(mgmt_ip, token, targets) -> result-json`` is injected so this is
    testable without a network; in production it is an authenticated HTTP(S)
    call (per-run token) or an SSH→``pct exec`` of the agent script.
    """
    return transport(mgmt_ip, token, targets)
