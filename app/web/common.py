from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app import db
from app.config import (
    APP_VERSION,
    BRAND_LOGO_DARK_URL,
    BRAND_LOGO_LIGHT_URL,
    CACHE_BUSTER,
    COPYRIGHT_TEXT,
    DEFAULT_TIMEZONE,
    FOOTER_LINKS,
    LOGOUT_URL,
    SYNC_INTERVAL_MINUTES,
)
from app.i18n import SUPPORTED_LANGUAGES, get_language, get_translations, t
from app.services import theme
from app.services.backup_status import format_duration, pbs_sync_state, pve_sync_state
from app.services.human_format import (
    format_bitrate,
    format_count,
    format_rate,
    format_size,
    format_size_coarse,
    format_size_disk,
)
from app.services.restore_probe import (
    ACTIVITY_NOTE,
    AGENT_NOTE,
    AGENT_STATE,
    CPU_NOTE,
    DNS_NOTE,
    EFI_NOTE,
    LOAD_NOW,
    SINCE_BOOT,
    fmt_since,
    green_check_labels,
)
from app.services.restore_probe import check_chips as restore_check_chips
from app.services.theme_store import active

templates = Jinja2Templates(directory="templates")
APP_TIMEZONE = ZoneInfo(DEFAULT_TIMEZONE)


def datetime_local(value: object, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if value is None:
        return t("common.never")
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(APP_TIMEZONE).strftime(fmt)
    if hasattr(value, "strftime"):
        return value.strftime(fmt)
    return str(value)


def spark_tooltip(day: dict) -> str:
    """One line per bar: "08.10.: ok · 42 GiB · 5 min · ⌀ 44 MiB/s · 90 % reused"."""
    parts = [f"{day['date'].strftime('%d.%m.')}: {t('spark.' + day['status'])}"]
    if day.get("size_bytes"):
        parts.append(format_size(day["size_bytes"]))
    if day.get("duration_seconds"):
        parts.append(format_duration(day["duration_seconds"]))
    if day.get("throughput_bps"):
        parts.append(f"⌀ {format_rate(day['throughput_bps'])}")
    if day.get("full_backup"):
        parts.append(t("spark.full"))
    elif day.get("reused_pct") is not None:
        parts.append(t("spark.reused", pct=day["reused_pct"]))
    return " · ".join(parts)


def restore_status_tooltip(run: dict) -> str:
    """Full per-check breakdown for a run's status hover: the result word, then
    ONE line per probed IP with ICMP and each TCP port individually (✓/✗/–). So a
    'limited' run shows exactly what worked and what didn't, across every probed
    IP of a multi-homed guest — not just a bucket word. Rendered multi-line
    (the tooltip CSS uses white-space: pre-line)."""
    from app.i18n import t
    from app.services.restore_notes import localize

    head = (run.get("result") or run.get("status") or "").strip()
    if head in ("passed", "limited", "failed"):
        head = t(f"cluster.result_{head}")
    elif head in ("error", "cancelled", "held"):
        head = t(f"restore.result_{head}")
    elif head in ("queued", "planned"):
        return ""  # not run yet: the cell says so in a word, nothing more to tell
    checks = run.get("checks")
    if not isinstance(checks, dict):
        return head
    if checks.get("error"):
        return f"{head}\n{localize(str(checks['error']), t)}".strip()
    lines: list[str] = []
    for ip, r in checks.items():
        if not isinstance(r, dict) or "icmp" not in r:
            continue
        icmp = "–" if r.get("icmp") is None else ("✓" if r.get("icmp") else "✗")
        parts = [f"ICMP {icmp}"]
        if "arp" in r:  # L2 liveness (answers even behind a guest firewall, e.g. Windows)
            parts.append(f"ARP {'✓' if r.get('arp') else '✗'}")
        for port, ok in (r.get("ports") or {}).items():
            parts.append(f":{port} {'✓' if ok else '✗'}")
        lines.append(f"{ip}: " + " · ".join(parts))
    timed = [f"{ch['label']} {ch['since']}" for ch in restore_check_chips(checks) if ch.get("since")]
    if timed:  # when each check first answered, counted from the VM's start
        lines.append("⏱ " + " · ".join(timed))
    said = checks.get(AGENT_NOTE)
    if isinstance(said, str) and said:
        lines.append(f"{t('restore.note_agent')}: {localize(said, t)}")
    lookups = checks.get(DNS_NOTE)
    if isinstance(lookups, str) and lookups:
        lines.append(f"DNS: {localize(lookups, t)}")
    cpu = checks.get(CPU_NOTE)
    if isinstance(cpu, str) and cpu:
        lines.append(f"CPU: {localize(cpu, t)}")
    efi = checks.get(EFI_NOTE)
    if isinstance(efi, str) and efi:
        lines.append(localize(efi, t))
    worked = checks.get(ACTIVITY_NOTE)
    if isinstance(worked, str) and worked:
        lines.append(f"VM: {localize(worked, t)}")
    return (head + "\n" + "\n".join(lines)).strip() if lines else head


_CARD_ICONS = {"passed": "✓", "failed": "✗", "error": "!", "limited": "◐", "held": "‖", "cancelled": "⊘"}


def restore_screen_tip(stamp: dict) -> str:
    """The text beside a run's kept screen in its tooltip: when it was taken, and how long after the guest's
    start ("Taken: 24.12.2026 08:13 · 2:10 after start"). `stamp`: one of `db_restore.screen_stamps`."""
    from app.i18n import t

    taken = datetime.fromtimestamp(int(stamp["t"]), UTC)
    text = t("restore.screen_taken", when=datetime_local(taken))
    since = stamp.get("since_boot")
    if since is None:
        return text
    return f"{text} · {t('restore.screen_since_boot', since=f'{int(since) // 60}:{int(since) % 60:02d}')}"


def restore_status_card(run: dict) -> dict | None:
    """The same breakdown as ``restore_status_tooltip``, in parts, for the hover card of a finished run: the
    result, one row per probed IP with a chip per check (and when it first answered, counted from the VM's
    start), then the notes. None for a run with nothing but its result word (the plain tooltip does)."""
    from app.i18n import t
    from app.services.restore_notes import localize

    status = (run.get("result") or run.get("status") or "").strip()
    checks = run.get("checks")
    if not isinstance(checks, dict) or status not in _CARD_ICONS:
        return None
    head = t(f"cluster.result_{status}") if status in ("passed", "limited", "failed") else t(f"restore.result_{status}")
    card: dict = {"status": status, "icon": _CARD_ICONS[status], "head": head, "error": "", "rows": [], "notes": []}
    card.update(_card_headline(run, status, head))
    if checks.get("error"):
        card["error"] = localize(str(checks["error"]), t)
        return card
    times = checks.get(SINCE_BOOT) if isinstance(checks.get(SINCE_BOOT), dict) else {}
    for ip, r in checks.items():
        if not isinstance(r, dict) or "icmp" not in r:
            continue
        found = [("ICMP", "ICMP", r.get("icmp"))]
        if "arp" in r:
            found.append(("ARP", "ARP", bool(r.get("arp"))))
        found += [(f":{port}", f"TCP {port}", bool(ok)) for port, ok in (r.get("ports") or {}).items()]
        # In the order they answered: what answered first stands first, what never answered last.
        found.sort(key=lambda f: (not f[2], v if isinstance(v := times.get(f[1]), (int, float)) else float("inf")))
        chips = [
            {"label": label, "ok": ok, "since": fmt_since(times.get(key)) if ok else ""} for label, key, ok in found
        ]
        card["rows"].append({"ip": ip, "chips": chips, "alive": any(ch["ok"] for ch in chips), "show_ip": True})
    # An address nothing answered on (the fallback beside the guest's real one) says nothing once another
    # answered; with no answer at all the rows stay: they are what was tried.
    if any(row["alive"] for row in card["rows"]):
        card["rows"] = [row for row in card["rows"] if row["alive"]]
    agent = checks.get(AGENT_NOTE)
    address, agent = _address_note(agent if isinstance(agent, str) else "")
    if address:
        card["notes"].append({"label": t("restore.note_address"), "warn": False, **address})
        # One address, and the note names it: the row of chips needs no address of its own.
        if len(card["rows"]) == 1 and address.get("mono") and card["rows"][0]["ip"] == address["lines"][0]:
            card["rows"][0]["show_ip"] = False
    for key, label, warn in (
        (AGENT_NOTE, t("restore.note_agent"), False),
        (DNS_NOTE, "DNS", False),
        (CPU_NOTE, "CPU", True),
        (EFI_NOTE, "EFI", True),
        (ACTIVITY_NOTE, "VM", False),
    ):
        said = agent if key == AGENT_NOTE else checks.get(key)
        if isinstance(said, str) and said:
            # With a "; " in front, so a part that followed the address ("; last answer: …") is still put into words.
            lines = [x for x in localize("; " + said, t).split("; ") if x]
            card["notes"].append({"label": label, "lines": lines, "warn": warn})
    return card if card["rows"] or card["notes"] else None


_HEARD = re.compile(
    r"address heard on the sandbox network \(ARP\): (?P<ips>[0-9.:, ()VLAN]+?)(?: (?P<t>\d+(?::\d\d){1,2}|\d+ s) after the start)?$"
)
_REPORTED = re.compile(
    r"reported (?P<ips>[0-9a-f.:, ]+?)(?: (?P<t>\d+(?::\d\d){1,2}|\d+ s) after the start)? \(query (?P<n>\d+)\)$"
)


def _note_seconds(said: str | None) -> float:
    if not said:
        return float("inf")
    if said.endswith(" s"):
        return float(said[:-2])
    total = 0
    for part in said.split(":"):
        total = total * 60 + int(part)
    return float(total)


def _address_note(note: str) -> tuple[dict | None, str]:
    """Where the guest's address came from, out of the agent note the worker kept: what was heard on the
    sandbox network (ARP) and what the guest agent reported, in the order they came. One address from every
    source: the address, then the sources with their times ({"lines", "mono": True}); else one line per
    source. Returns that and the rest of the note (what the agent said beyond an address)."""
    sources: list[tuple[float, str, str, str]] = []
    rest: list[str] = []
    for part in note.split("; ") if note else []:
        heard, reported = _HEARD.match(part), _REPORTED.match(part)
        if heard:
            sources.append((_note_seconds(heard["t"]), "ARP", heard["ips"], heard["t"] or ""))
        elif reported:
            when = " ".join(x for x in (reported["t"] or "", f"({t('restore.note_query', n=reported['n'])})") if x)
            sources.append((_note_seconds(reported["t"]), t("restore.note_agent"), reported["ips"], when))
        else:
            rest.append(part)
    if not sources:
        return None, note
    sources.sort(key=lambda x: x[0])
    if len({ips for _, _, ips, _ in sources}) == 1:
        said = " · ".join(" ".join(x for x in (label, when) if x) for _, label, _, when in sources)
        return {"lines": [sources[0][2], said], "mono": True}, "; ".join(rest)
    lines = [" ".join(x for x in (label, ips, when) if x) for _, label, ips, when in sources]
    return {"lines": lines, "mono": False}, "; ".join(rest)


def _card_headline(run: dict, status: str, word: str) -> dict:
    """The card's headline: the guest ("NAME (100)") and its cluster, and at the right the size, the pace of
    the data copy (bytes copied by its seconds: the average over the whole restore) and how long the whole
    test took. `word` (the result in a word) only where the result is not a plain pass; without a name the
    card keeps the word as its headline."""
    name = str(run.get("vm_name") or "").strip()
    if not name:
        return {}
    if run.get("vmid_src"):
        name = f"{name} ({run['vmid_src']})"
    meta: list[str] = []
    if run.get("disk_bytes"):
        meta.append(format_size_disk(run["disk_bytes"]))
    meta += [p["rate_text"] for p in restore_phase_timings(run) if p.get("rate_text")]
    if run.get("duration_seconds"):
        meta.append(_clock(run["duration_seconds"]))
    return {
        "name": name,
        "word": "" if status == "passed" else word,
        "cluster": str(run.get("cluster_name") or ""),
        "meta": meta,
    }


def _clock(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rest = divmod(s, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def _answered_once(checks: object) -> list[dict]:
    """The live block's chips: a check that has answered once stays green with the time of that first answer,
    also when a later round misses it (the rounds repeat until all answer together; a chip jumping between
    green and waiting from round to round says nothing). The finished run's chips show its last round."""
    chips = restore_check_chips(checks)
    times = checks.get(SINCE_BOOT) if isinstance(checks, dict) else None
    for chip in chips:
        if not chip["ok"] and isinstance(times, dict) and times.get(chip["label"]) is not None:
            chip["ok"], chip["since"] = True, fmt_since(times[chip["label"]])
    return chips


def restore_probe_live(run: dict, now: datetime | None = None) -> dict | None:
    """What a restored guest is doing right now, for the running test's card (None outside booting/probing):

    - ``elapsed`` — seconds since the VM's start command (None when unknown), ``elapsed_text``
    - ``busy`` — the guest is measurably working, the test waits on; ``left``/``left_text`` — seconds to the
      end the test counts to (the hard end while busy, else the probe window's), ``pct`` — share of that time used
    - ``cpu_pct`` (whole, truncated), ``cores``, ``cpus``, ``write_bps`` — the load the host measured (None: no figures yet)
    - ``agent`` — "off" (not running yet), "silent", "reported" or "" (not asked: fixed probe IP, container)
    - ``ip`` — the address being probed
    - ``chips`` — every check as ``{"label", "ok", "since"}``: green ones with the time they first answered,
      the others still waited for
    """
    if run.get("status") != "running" or run.get("phase") not in ("booting", "probing"):
        return None
    at = now or datetime.now(UTC)
    checks = run.get("checks") if isinstance(run.get("checks"), dict) else {}
    elapsed = None
    for phase, stamp in reversed(run.get("phase_marks") or []):
        if phase == "booting":
            try:
                elapsed = max(0, int((at - datetime.fromisoformat(stamp)).total_seconds()))
            except TypeError, ValueError:
                pass
            break
    cd = restore_probe_countdown(run, at) or {}
    load = checks.get(LOAD_NOW)
    cores = cpus = rate = cpu_pct = None
    if isinstance(load, list) and len(load) == 3 and all(isinstance(x, (int, float)) for x in load):
        cores, cpus, rate = load
        cpu_pct = min(100, int(100 * cores / cpus)) if cpus else None
    state = checks.get(AGENT_STATE)
    return {
        "elapsed": elapsed,
        "elapsed_text": _clock(elapsed) if elapsed is not None else "",
        "busy": checks.get("busy") is True,
        "left": cd.get("remaining"),
        "left_text": cd.get("text", ""),
        "pct": cd.get("pct", 0),
        "cpu_pct": cpu_pct,
        "cores": cores,
        "cpus": int(cpus) if cpus else None,
        "write_bps": rate,
        "agent": state if state in ("off", "silent", "reported", "wire") else "",
        "ip": run.get("detected_ip") or "",
        "chips": _answered_once(checks),
    }


def restore_eta_text(run: dict, now: datetime | None = None) -> str:
    """Estimated time remaining for a running restore as a short string
    (e.g. "~12 min"), or "" when it does not apply. Only during the data copy
    (``restoring`` phase) with real progress — the post-copy finalize/boot/probe
    have no meaningful byte estimate. Derived from elapsed × (100−%)/%, so it
    needs no throughput bookkeeping and shrinks on its own as the percent climbs.
    The percent counts the data restored where the snapshot's index told which
    stretches of the disks hold data (restore_estimate), so empty stretches,
    which take no time, do not stretch the estimate.
    Returned without the "ETA" label, so the caller can place the label once."""
    if (run.get("phase") or "restoring") != "restoring":
        return ""
    pct = run.get("percent") or 0
    # From the start of the copy, not of the run: the helper and the checks before it copy nothing.
    started = run.get("started_at")
    for mark in run.get("phase_marks") or []:
        if isinstance(mark, (list, tuple)) and len(mark) == 2 and mark[0] == "restoring":
            try:
                started = datetime.fromisoformat(str(mark[1]))
            except ValueError:
                pass
            break
    if not isinstance(started, datetime) or pct <= 0 or pct >= 100:
        return ""
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    elapsed = ((now or datetime.now(UTC)) - started).total_seconds()
    if elapsed <= 0:
        return ""
    remaining = elapsed * (100 - pct) / pct
    eta = (now or datetime.now(UTC)) + timedelta(seconds=remaining)
    # A point in time like the running-backup tiles ("until 16:20"), with the
    # day once it is not today.
    local, today = eta.astimezone(APP_TIMEZONE), (now or datetime.now(UTC)).astimezone(APP_TIMEZONE).date()
    return t("cluster.running_until", time=local.strftime("%H:%M" if local.date() == today else "%d.%m. %H:%M"))


def restore_used_text(run: dict) -> str:
    """ "38 GB von 40 GB": the data restored so far of the data the disks hold, where the snapshot's index told
    which stretches hold data (else ""). Proxmox's own "read" figure counts the position on the disk, empty
    stretches included — next to the data in use it read as more than there is."""
    profile = run.get("data_profile")
    used = (
        sum(int(d.get("data") or 0) for d in profile.values() if isinstance(d, dict))
        if isinstance(profile, dict)
        else 0
    )
    if used <= 0:
        return ""
    copying = (run.get("phase") or "restoring") == "restoring"
    done = used * min(100, max(0, int(run.get("percent") or 0))) // 100 if copying else used
    return t("restore.used_of", done=format_size_coarse(done), total=format_size_coarse(used))


templates.env.filters["restore_used"] = restore_used_text


# Phases after the data copy: every disk is fully restored by then.
_POST_COPY_PHASES = ("finalizing", "network", "booting", "probing")


def restore_disk_fills(run: dict) -> dict[str, int] | None:
    """Per-disk fill (0–100) for the disk bar of a running restore, by disk key
    ("scsi0"), or None when the bar shows plain sizes. From the per-disk progress
    the worker records; a single disk falls back to the run's percent (older runs,
    or before the first disk line)."""
    if run.get("status") != "running":
        return None
    disks = run.get("disks") or []
    if run.get("phase") in _POST_COPY_PHASES:
        return {d["dev"]: 100 for d in disks}
    fills = {k: int(v) for k, v in (run.get("disk_progress") or {}).items()}
    if not fills and len(disks) == 1:
        fills = {disks[0]["dev"]: int(run.get("percent") or 0)}
    return {d["dev"]: fills.get(d["dev"], 0) for d in disks} if disks else fills


def restore_probe_countdown(run: dict, now: datetime | None = None) -> dict | None:
    """Live countdown of the reachability window while a run boots/probes:
    ``{"remaining", "total", "text", "pct", "busy"}`` (pct = share already elapsed), or
    None when no window is open. ``text`` is m:ss (h:mm:ss from an hour)."""
    if run.get("status") != "running" or run.get("phase") not in ("booting", "probing"):
        return None
    began, ends = run.get("probe_started_at"), run.get("probe_ends_at")
    if not isinstance(began, datetime) or not isinstance(ends, datetime):
        return None
    total = (ends - began).total_seconds()
    if total <= 0:
        return None
    remaining = max(0, int((ends - (now or datetime.now(UTC))).total_seconds()))
    h, rest = divmod(remaining, 3600)
    text = f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"
    return {
        "remaining": remaining,
        "total": int(total),
        "text": text,
        "pct": round(min(100.0, max(0.0, 100 * (1 - remaining / total))), 1),
        # the guest is measurably working: the test waits on, to the hard end at most
        "busy": isinstance(run.get("checks"), dict) and run["checks"].get("busy") is True,
    }


# Pipeline order of the phases a run passes through, for the per-phase timing
# breakdown. Unknown keys (future phases, or a resumed run's partial set) are
# appended after these, in input order, so nothing is silently dropped.
_PHASE_ORDER = ("setup", "preflight", "helper", "restoring", "network", "booting", "probing")


def _fmt_phase_secs(seconds: float) -> str:
    """A phase duration at second granularity (``format_duration`` rounds to whole
    minutes, which hides the preflight/helper/boot/probe phases): ``"45 s"`` below
    a minute, ``"M:SS"`` below an hour, ``"H:MM:SS"`` above."""
    s = round(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60}:{s % 60:02d}"
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def restore_phase_timings(run: dict) -> list[dict]:
    """Per-phase wall-clock breakdown for a finished run, from its stored
    ``phase_timings`` ({phase: seconds}). Ordered along the pipeline; each entry is
    ``{"phase", "seconds", "text"}``, and the data-copy phase also carries a
    ``"rate_text"`` (bytes copied ÷ its seconds) so a slow copy is obvious at a
    glance. Empty when no timings were recorded (e.g. a run resumed after a
    restart). The template translates the phase key to a label."""
    pt = run.get("phase_timings")
    if not isinstance(pt, dict) or not pt:
        return []
    copied = run.get("bytes_done") or run.get("disk_bytes")
    known = [p for p in _PHASE_ORDER if p in pt]
    extra = [p for p in pt if p not in _PHASE_ORDER]
    out: list[dict] = []
    for phase in known + extra:
        secs = pt.get(phase)
        if secs is None:  # booting without any green check: how long is unknown
            out.append({"phase": phase, "seconds": None, "text": "–"})
            continue
        if not isinstance(secs, (int, float)) or isinstance(secs, bool):
            continue
        item = {"phase": phase, "seconds": round(secs), "text": _fmt_phase_secs(secs)}
        if phase == "restoring" and copied and secs > 0:
            item["rate_text"] = format_rate(copied / secs)
        out.append(item)
    return out


templates.env.filters["datetime_local"] = datetime_local


def ago(value: datetime | None, now: datetime | None = None) -> str:
    """How long ago, in one unit: "vor 12 min", "vor 7 h", from two days on "vor 3 T" (whole, never rounded
    up). Empty without a time."""
    if value is None:
        return ""
    seconds = max(0, int(((now or datetime.now(UTC)) - value).total_seconds()))
    if seconds < 3600:
        span = f"{seconds // 60} min"
    elif seconds < 48 * 3600:
        span = f"{seconds // 3600} h"
    else:
        span = t("common.days_short", count=seconds // 86400)
    return t("common.ago", span=span)


templates.env.filters["ago"] = ago
templates.env.filters["restore_status_tooltip"] = restore_status_tooltip
templates.env.filters["restore_status_card"] = restore_status_card
templates.env.filters["restore_screen_tip"] = restore_screen_tip
templates.env.filters["restore_eta"] = restore_eta_text


def restore_target_disks(run: dict) -> list[dict]:
    """The run's disks for the disk bar, each with the storage it is restored TO (its own when the guest is
    spread over several, else the run's target storage). The disk list comes from the production guest, whose
    storages do not exist on the restore host; a run without a known target (queued) names no storage."""
    per_disk = run.get("disk_targets") or {}
    target = next(iter(run.get("target_storages") or []), "")
    return [{**d, "storage": per_disk.get(d.get("dev")) or target} for d in run.get("disks") or []]


templates.env.filters["disk_fills"] = restore_disk_fills
templates.env.filters["target_disks"] = restore_target_disks
templates.env.filters["restore_check_chips"] = restore_check_chips
templates.env.filters["format_bytes"] = format_size
templates.env.filters["size_coarse"] = format_size_coarse
templates.env.filters["size_disk"] = format_size_disk
templates.env.filters["bitrate"] = format_bitrate
templates.env.filters["green_checks"] = green_check_labels
templates.env.filters["restore_phase_timings"] = restore_phase_timings
templates.env.filters["probe_countdown"] = restore_probe_countdown
templates.env.filters["probe_live"] = restore_probe_live
templates.env.filters["spark_tooltip"] = spark_tooltip
templates.env.filters["format_number"] = format_count


def vol_seg_class(storage: object) -> str:
    """Deterministic colour slot (vol-s0..vol-s5) for a storage name, so the same
    storage keeps its colour across the segmented volume bars and legends."""
    name = str(storage or "")
    return f"vol-s{sum(name.encode('utf-8')) % 6}"


templates.env.filters["vol_seg_class"] = vol_seg_class


def time_per_tb(bps: object) -> str:
    """How long writing one terabyte takes at ``bps`` bytes/s ("23 min",
    "1 h 05 min") — what a measured rate means for a restore; "" when unknown."""
    try:
        rate = float(bps)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return ""
    return format_duration(int(1024**4 / rate)) if rate > 0 else ""


templates.env.filters["time_per_tb"] = time_per_tb


def _parse_footer_links(s: str) -> list[dict[str, str]]:
    if not s:
        return []
    links = []
    for part in s.split(","):
        if "|" in part:
            label, url = part.split("|", 1)
            links.append({"label": label.strip(), "url": url.strip()})
    return links


_footer_links = _parse_footer_links(FOOTER_LINKS)


def runs_filter_href(filt: dict, key: str, value: str, per: int | None = None) -> str:
    """URL for the restore runs log with ``key`` set to ``value`` (empty clears
    it) and all OTHER active filters preserved — for the per-column (Excel-style)
    header filter menus. Page is dropped, so a filter change returns to page 1;
    the chosen page size (``per``) is kept when it is not the default."""
    from urllib.parse import urlencode

    params = {k: v for k, v in (filt or {}).items() if v and k != key}
    if value:
        params[key] = value
    if per and per != 25:
        params["per"] = per
    qs = urlencode(params)
    return "/restore?" + qs if qs else "/restore"


templates.env.globals["t"] = t
templates.env.globals["runs_filter_href"] = runs_filter_href
templates.env.globals["pve_sync_state"] = lambda cluster: pve_sync_state(
    cluster, datetime.now(UTC), SYNC_INTERVAL_MINUTES
)
templates.env.globals["pbs_sync_state"] = lambda conn: pbs_sync_state(conn, datetime.now(UTC), SYNC_INTERVAL_MINUTES)
templates.env.globals["get_language"] = get_language


def i18n_script(lang: str) -> str:
    """Language and translations for the scripts as a script of its own (`var BSENTINEL_I18N = {...};`, linked
    by base.html, cached for good). `<`, `>` and `&` are escaped, so no text can end the script or open a tag."""
    payload = {"lang": lang, "languages": SUPPORTED_LANGUAGES, "translations": get_translations(lang)}
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for char, safe in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, safe)
    return f"var BSENTINEL_I18N = {text};\n"


templates.env.globals["supported_languages"] = SUPPORTED_LANGUAGES


logger = logging.getLogger(__name__)


# The report preview and the weekly-mail preview are standalone documents made
# for PDF and mail clients, which need their styles inline. They carry no
# script; this policy allows them nothing but styles, images and fonts.
PREVIEW_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def theme_css_version() -> str:
    """Changes with the theme CSS (cache key of /theme.css); '' when there is none."""
    css = theme_css()
    return hashlib.sha256(css.encode()).hexdigest()[:12] if css else ""


def theme_css() -> str:
    """CSS of the installation's own theme (served as /theme.css); '' when the stylesheet's neutral one applies."""
    try:
        name, sets = active()
        return theme.render_css(theme.tokens_for(sets)) if name == "own" else ""
    except Exception as exc:
        logger.warning("Theme rendering failed, using stylesheet defaults: %s", exc)
        return ""


def _forwarded_user(request: Request) -> str:
    """The signed-in user as oauth2-proxy passes it on; empty without a proxy."""
    # Not X-Auth-Request-*: the proxy does not strip those from a request (app.web.auth).
    return request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-user") or ""


def _restore_queue_state() -> dict | None:
    """Top-bar restore-icon state: down/red (last connection test failed),
    paused/yellow, running/animated (queue busy), else idle/green. None when no
    restore server is configured (icon keeps its normal colour)."""
    try:
        import json as _json

        from app import db
        from app.db_restore import queue_state
        from app.services import restore_config

        if not restore_config.is_configured():
            return None
        # No connection? Use the last stored connection-test result (cheap; a live
        # probe on every page render would be far too costly).
        raw = db.get_settings_dict().get("restore_server.last_test")
        if raw:
            try:
                lt = _json.loads(raw)
                if lt.get("configured") and lt.get("ok") is False:
                    return {"cls": "down"}
            except ValueError, TypeError:
                pass
        if restore_config.queue_paused():
            return {"cls": "paused"}
        # "waiting" (queued, nothing running) is not "running": nothing spins while nothing happens
        return {"cls": {"running": "running", "queued": "waiting"}.get(queue_state(), "idle")}
    except Exception:
        return None


def _dry_run_active() -> bool:

    return db.conductor_dry_run_active()


def _conductor_state() -> str:
    """Marker on the Backup area: "stopped" / "paused" (the operator's switch), "running" (something of
    Backup Sentinel's own runs), "dry_run", else "" - no marker at all."""
    try:
        from datetime import UTC, datetime

        from app.services.conductor import switch_view

        state = switch_view.nav_state(datetime.now(UTC))
    except Exception:
        state = ""
    if state:
        return state
    try:
        return "dry_run" if _dry_run_active() else ""
    except Exception:
        return ""


def _error_states() -> list[dict]:
    """The banner's lines (app.services.error_state): [{"text", "href"}], never raising into a page."""
    try:
        from app.services import error_state

        lines = []
        for state in error_state.active():
            params = dict(state["params"])
            if "when" in params:
                params["when"] = datetime_local(params["when"]) if params["when"] else "?"
            lines.append({"text": t(f"error_state.{state['kind']}", **params), "href": state["href"]})
        return lines
    except Exception:
        logger.exception("error banner failed")
        return []


def common_context(request: Request) -> dict:
    return {
        "request": request,
        "error_states": _error_states(),
        "restore_queue": _restore_queue_state(),
        "conductor_state": _conductor_state(),
        "logout_url": LOGOUT_URL,
        "brand_logo_light_url": BRAND_LOGO_LIGHT_URL,
        "brand_logo_dark_url": BRAND_LOGO_DARK_URL,
        "current_user": _forwarded_user(request) or t("common.logged_in"),
        "role": getattr(request.state, "role", "admin"),
        "app_version": APP_VERSION,
        "footer_links": _footer_links,
        "copyright_text": COPYRIGHT_TEXT,
        "v": CACHE_BUSTER,
        "theme_css_version": theme_css_version(),
    }


def settings_actor(request: Request) -> str:
    return _forwarded_user(request) or t("common.unknown_user")


def mask_setting_value(key: str, value: str) -> str:
    if key in {"gotify_token", "email_password"}:
        return t("common.set") if value else t("common.empty")
    return value
