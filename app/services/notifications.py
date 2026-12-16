"""Gotify push notifications and email sending for alerts and reports.

Features:
- Enable/disable toggles for Gotify and E-Mail (default: off)
- Quiet hours: messages queued during quiet period, sent after
- Gotify batching: alerts queued for 5 min cooldown, then sent as one combined message
- 24h dedup per alert key
"""

from __future__ import annotations

import base64
import json
import logging
import smtplib
import ssl
import threading
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Any
from urllib import error, request
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE, REPORT_LANGUAGE
from app.i18n import t, ts
from app.services.backup_status import format_duration
from app.services.crypto import decrypt
from app.services.human_format import format_size

logger = logging.getLogger(__name__)

# ── Dedup: same alert at most once per 24h ────────────────────────────────
# Persisted in notification_dedup table so it survives restarts and is
# atomic across threads/processes.
_DEDUP_SECONDS = 86400  # 24 hours


def _should_send(dedup_key: str, ttl_seconds: int | None = _DEDUP_SECONDS) -> bool:
    """Return True if this alert hasn't been sent in the last `ttl_seconds` (24h by default; None: ever)."""
    try:
        from app.db_notifications import try_claim_dedup

        return try_claim_dedup(dedup_key, ttl_seconds)
    except Exception as exc:
        logger.warning("Dedup check failed (%s), allowing notification", exc)
        return True


# ── Enable/disable + quiet hours helpers ──────────────────────────────────


def _notify_settings() -> dict[str, str]:
    return db.get_settings_dict("notify_")


def _is_enabled(channel: str) -> bool:
    """Check if a notification channel is enabled (gotify/email)."""
    cfg = _notify_settings()
    return cfg.get(f"notify_{channel}_enabled", "false").lower() in ("1", "true", "on", "yes")


def _quiet_hours() -> tuple[str, str]:
    """Return (start, end) quiet hours, e.g. ('22:00', '07:00'). Empty = disabled."""
    cfg = _notify_settings()
    return cfg.get("notify_quiet_start", ""), cfg.get("notify_quiet_end", "")


def _in_quiet_hours() -> bool:
    """Check if we're currently in quiet hours (only when quiet hours are enabled)."""
    cfg = _notify_settings()
    if cfg.get("notify_quiet_enabled", "false").lower() not in ("1", "true", "on", "yes"):
        return False
    start_s, end_s = _quiet_hours()
    if not start_s or not end_s:
        return False
    try:
        from app.config import DEFAULT_TIMEZONE

        tz = ZoneInfo(DEFAULT_TIMEZONE)
        now = datetime.now(tz).time()
        start = datetime.strptime(start_s, "%H:%M").time()
        end = datetime.strptime(end_s, "%H:%M").time()
        if start <= end:
            # e.g. 08:00 – 18:00 (quiet during day — unusual but supported)
            return start <= now <= end
        else:
            # e.g. 22:00 – 07:00 (quiet overnight — typical)
            return now >= start or now <= end
    except Exception:
        return False


# ── Gotify Queue & Batching ──────────────────────────────────────────────
# Messages are collected in _gotify_queue. A background timer waits 5 min
# after the last addition. If nothing new comes in, all queued messages are
# combined into one Gotify notification. During quiet hours, messages stay
# queued until quiet hours end.

_gotify_queue: list[dict[str, Any]] = []  # [{title, message, priority}]
_gotify_lock = threading.Lock()
_gotify_timer: threading.Timer | None = None
_BATCH_COOLDOWN = 300  # 5 minutes


def _schedule_gotify_flush() -> None:
    """(Re-)schedule the flush timer. Must be called with _gotify_lock held."""
    global _gotify_timer
    if _gotify_timer is not None:
        _gotify_timer.cancel()
    _gotify_timer = threading.Timer(_BATCH_COOLDOWN, _flush_gotify_queue)
    _gotify_timer.daemon = True
    _gotify_timer.start()


def _flush_gotify_queue() -> None:
    """Flush queued Gotify messages. If in quiet hours, reschedule for later."""
    global _gotify_timer
    with _gotify_lock:
        _gotify_timer = None
        if not _gotify_queue:
            return
        if _in_quiet_hours():
            # Retry in 10 minutes
            _gotify_timer = threading.Timer(600, _flush_gotify_queue)
            _gotify_timer.daemon = True
            _gotify_timer.start()
            logger.debug("Gotify flush deferred (quiet hours), %d messages queued", len(_gotify_queue))
            return
        msgs = list(_gotify_queue)
        _gotify_queue.clear()

    # Build combined message
    if len(msgs) == 1:
        title = msgs[0]["title"]
        body = msgs[0]["message"]
        prio = msgs[0]["priority"]
    else:
        prio = max(m["priority"] for m in msgs)
        title = ts("notify.batch_title", count=len(msgs))
        parts = []
        for m in msgs:
            parts.append(f"── {m['title']} ──\n{m['message']}")
        body = "\n\n".join(parts)

    if _send_gotify_raw(title, body, prio):
        try:
            from app.db_notifications import insert_notification_log

            for m in msgs:
                if m.get("notification_type"):
                    insert_notification_log(
                        notification_type=m["notification_type"],
                        title=m["title"],
                        message=m["message"],
                        channel="gotify",
                        cluster_name=m.get("cluster_name"),
                    )
        except Exception as exc:
            logger.warning("Notification log insert failed: %s", exc)


def _send_gotify_raw(title: str, message: str, priority: int) -> bool:
    """Actually send one Gotify HTTP request."""
    cfg = db.get_settings_dict("gotify_")
    url = cfg.get("gotify_url", "").rstrip("/")
    token = decrypt(cfg.get("gotify_token", ""))
    if not url or not token:
        return False
    if not url.lower().startswith(("https://", "http://")):
        logger.warning("Gotify URL is not an http(s) URL, nothing sent")
        return False

    payload = json.dumps(
        {
            "title": title,
            "message": message,
            "priority": priority,
        }
    ).encode()

    req = request.Request(
        f"{url}/message",
        data=payload,
        # The token as a header, not in the URL: URLs end up in access logs.
        headers={"Content-Type": "application/json", "X-Gotify-Key": token},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=10):  # nosec B310 - http(s) only, checked above
            pass
        logger.info("Gotify notification sent: %s", title[:80])
        return True
    except (error.URLError, error.HTTPError, OSError) as exc:
        logger.warning("Gotify notification failed: %s", exc)
        return False


def send_gotify(
    title: str, message: str, priority: int = 5, *, notification_type: str = "", cluster_name: str | None = None
) -> bool:
    """Queue a Gotify notification for batched delivery.

    Messages are held for 5 min. If no new messages arrive, all queued
    messages are combined and sent as one. During quiet hours, delivery
    is delayed until quiet hours end.
    """
    if not _is_enabled("gotify"):
        logger.debug("Gotify disabled, dropping: %s", title)
        return False

    with _gotify_lock:
        _gotify_queue.append(
            {
                "title": title,
                "message": message,
                "priority": priority,
                "notification_type": notification_type,
                "cluster_name": cluster_name,
            }
        )
        _schedule_gotify_flush()
    return True


def test_gotify_notification() -> tuple[bool, str]:
    """Send a test notification directly (bypasses queue + enable check)."""
    ok = _send_gotify_raw("Test", ts("notify.gotify_test_message"), 3)
    if ok:
        return True, t("notify.gotify_test_ok")
    return False, t("notify.gotify_test_failed")


# ── Alert helpers (all go through send_gotify → queue) ────────────────────


def notify_backup_critical(cluster_name: str, vm_name: str, vmid: int, age_days: int | None) -> None:
    key = f"backup-critical:{cluster_name}:{vmid}"
    if not _should_send(key):
        return
    if age_days is None:
        age_str = ts("notify.never")
    else:
        age_str = ts("notify.days_ago_one" if age_days == 1 else "notify.days_ago_other", count=age_days)
    send_gotify(
        title=ts("notify.backup_critical_title", vm=vm_name),
        message=f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\n{ts('notify.last_backup', age=age_str)}",
        priority=8,
        notification_type="backup_critical",
        cluster_name=cluster_name,
    )


def notify_size_anomaly(
    cluster_name: str, vm_name: str, vmid: int, latest_size: int, avg_size: float, deviation: float
) -> None:
    key = f"size-anomaly:{cluster_name}:{vmid}"
    if not _should_send(key):
        return
    direction_key = "notify.size_larger" if latest_size > avg_size else "notify.size_smaller"
    send_gotify(
        title=ts("notify.size_anomaly_title", vm=vm_name),
        message=(
            f"Cluster: {cluster_name}\n"
            f"VM: {vm_name} (VMID {vmid})\n"
            f"{ts('notify.size_current', size=format_size(latest_size, REPORT_LANGUAGE))}\n"
            f"{ts('notify.size_average', size=format_size(avg_size, REPORT_LANGUAGE))}\n"
            f"{ts(direction_key, pct=f'{deviation * 100:.0f}')}"
        ),
        priority=5,
        notification_type="size_anomaly",
        cluster_name=cluster_name,
    )


def notify_guest_gone(cluster_name: str, vm_name: str, vmid: int, vm_id: int, missing_since: datetime) -> None:
    """L4: a guest no longer in PVE (`db_clusters.gone_sql`) - no longer backed up, its backups stay. Once per
    guest and absence (vm id + missing_since)."""
    if not _should_send(f"guest-gone:{vm_id}:{missing_since.isoformat()}", None):
        return
    send_gotify(
        title=ts("notify.guest_gone_title", vm=vm_name, vmid=vmid, cluster=cluster_name),
        message=f"Cluster: {cluster_name}\n{ts('notify.guest_gone_message', vm=vm_name, vmid=vmid)}",
        priority=6,
        notification_type="guest_gone",
        cluster_name=cluster_name,
    )


def notify_inventory_incomplete(cluster_name: str, count: int) -> None:
    """L4: suspiciously many guests missing from PVE's answer in one sync - not treated as gone before the next
    sync confirms it. Once a day per cluster."""
    if not _should_send(f"inventory-incomplete:{cluster_name}"):
        return
    send_gotify(
        title=ts("notify.inventory_incomplete_title", cluster=cluster_name, count=count),
        message=f"Cluster: {cluster_name}\n{ts('notify.inventory_incomplete_message', count=count)}",
        priority=7,
        notification_type="inventory_incomplete",
        cluster_name=cluster_name,
    )


def notify_sync_failed(cluster_name: str, detail: str) -> None:
    key = f"sync-failed:{cluster_name}"
    if not _should_send(key):
        return
    send_gotify(
        title=ts("notify.sync_failed_title", cluster=cluster_name),
        message=f"Cluster: {cluster_name}\n{detail[:500]}",
        priority=7,
        notification_type="sync_failed",
        cluster_name=cluster_name,
    )


def notify_sync_overdue(cluster_name: str, failure_started_at: datetime | None) -> None:
    if failure_started_at is None:
        started = ts("notify.unknown")
    elif isinstance(failure_started_at, datetime):
        local = failure_started_at.astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        started = local.strftime("%Y-%m-%d %H:%M" if REPORT_LANGUAGE == "en" else "%d.%m.%Y %H:%M")
    else:
        started = str(failure_started_at)
    title = ts("notify.sync_overdue_title", cluster=cluster_name)
    message = f"Cluster: {cluster_name}\n{ts('notify.error_since', since=started)}\n{ts('notify.sync_overdue_message')}"
    send_gotify(title=title, message=message, priority=9, notification_type="sync_overdue", cluster_name=cluster_name)
    if send_email(
        subject=title,
        body=(
            f"{ts('notify.sync_overdue_email', cluster=cluster_name)}\n\n"
            f"{ts('notify.error_since', since=started)}\n"
            f"{ts('notify.sync_overdue_hint')}"
        ),
    ):
        try:
            from app.db_notifications import insert_notification_log

            insert_notification_log("sync_overdue", title, message, "email", cluster_name)
        except Exception:
            logger.warning("A notification could not be written to its log", exc_info=True)


def restore_alerts_enabled() -> bool:
    """Overdue restore tests are announced only when switched on (default off)."""
    return _notify_settings().get("notify_restore_overdue", "false").lower() in ("1", "true", "on", "yes")


def notify_restore_overdue(cluster_name: str, vm_name: str, vmid: int, days_overdue: int) -> None:
    key = f"restore-overdue:{cluster_name}:{vmid}"
    if not restore_alerts_enabled() or not _should_send(key):
        return
    send_gotify(
        title=ts("notify.restore_overdue_title", vm=vm_name),
        message=(
            f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\n"
            + ts("notify.days_overdue_one" if days_overdue == 1 else "notify.days_overdue_other", count=days_overdue)
        ),
        priority=6,
        notification_type="restore_overdue",
        cluster_name=cluster_name,
    )


def notify_restore_failed(cluster_name: str, vm_name: str, vmid: int, result: str, detail: str = "") -> None:
    """Automated restore test did not pass (failed/error). One alert per run."""
    key = f"restore-failed:{cluster_name}:{vmid}:{detail[:40]}"
    if not restore_alerts_enabled() or not _should_send(key):
        return
    send_gotify(
        title=f"Restore-Test fehlgeschlagen: {vm_name}",
        message=f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\nErgebnis: {result}\n{detail}".strip(),
        priority=7,
        notification_type="restore_failed",
        cluster_name=cluster_name,
    )


def notify_restore_held(cluster_name: str, vm_name: str, vmid: int) -> None:
    """A failed restore environment is held for manual inspection (spec §15)."""
    key = f"restore-held:{cluster_name}:{vmid}"
    if not restore_alerts_enabled() or not _should_send(key):
        return
    send_gotify(
        title=f"Restore-Umgebung angehalten: {vm_name}",
        message=(
            f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\n"
            "Die Umgebung bleibt zum manuellen Testen bestehen und muss abgeräumt werden."
        ),
        priority=6,
        notification_type="restore_held",
        cluster_name=cluster_name,
    )


def notify_backup_slow(
    cluster_name: str, vm_name: str, vmid: int, typical_seconds: int, projected_seconds: int, started_at: datetime
) -> None:
    # One alert per backup run, not per sync.
    key = f"backup-slow:{cluster_name}:{vmid}:{started_at:%Y%m%d%H%M}"
    if not _should_send(key):
        return
    send_gotify(
        title=ts("notify.backup_slow_title", vm=vm_name),
        message=(
            f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\n"
            + ts(
                "notify.backup_slow_message",
                projected=format_duration(projected_seconds),
                typical=format_duration(typical_seconds),
            )
        ),
        priority=5,
        notification_type="backup_slow",
        cluster_name=cluster_name,
    )


def notify_datastore_full(
    cluster_name: str, pbs_name: str, store: str, used_pct: int, estimated_full_at: datetime | None
) -> None:
    key = f"datastore-full:{pbs_name}:{store}"
    if not _should_send(key):
        return
    place = " | ".join(p for p in (pbs_name, store) if p)  # never a datastore without its PBS
    lines = [ts("notify.datastore_used", store=place, pct=used_pct)]
    if estimated_full_at:
        local = estimated_full_at.astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        lines.append(
            ts("notify.datastore_full_at", date=local.strftime("%Y-%m-%d" if REPORT_LANGUAGE == "en" else "%d.%m.%Y"))
        )
    send_gotify(
        title=ts("notify.datastore_full_title", store=place),
        message="\n".join(lines),
        priority=8,
        notification_type="datastore_full",
        cluster_name=cluster_name,
    )


def notify_verify_failed(cluster_name: str, vm_name: str, vmid: int, started_at: datetime) -> None:
    # One alert per failed snapshot.
    key = f"verify-failed:{cluster_name}:{vmid}:{started_at:%Y%m%d%H%M}"
    if not _should_send(key):
        return
    local = started_at.astimezone(ZoneInfo(DEFAULT_TIMEZONE))
    send_gotify(
        title=ts("notify.verify_failed_title", vm=vm_name),
        message=(
            f"Cluster: {cluster_name}\nVM: {vm_name} (VMID {vmid})\n"
            + ts(
                "notify.verify_failed_message",
                date=local.strftime("%Y-%m-%d %H:%M" if REPORT_LANGUAGE == "en" else "%d.%m.%Y %H:%M"),
            )
        ),
        priority=8,
        notification_type="verify_failed",
        cluster_name=cluster_name,
    )


# What the conductor reports (app.services.conductor.executor): kind -> Gotify priority.
CONDUCTOR_KINDS = {
    "gc_failed": 7,
    "verify_corrupt": 8,
    "verify_failed": 6,
    "provenance_mismatch": 6,
    "gc_overdue": 6,
    "emergency_ran": 7,
    "emergency_stale": 7,
    "protected_no_copy": 6,
    # --- stage 3: Backup Sentinel's own backups on PVE (texts: conductor_backup.notify_<kind>_title/_message) ---
    "backup_failed": 7,
    "backup_unknown": 7,
    "backup_failed_twice": 8,
    "emergency_backup_stale": 7,
    "backup_missed": 7,
    "backup_refused": 8,
    "backup_guest_locked": 7,
    "emergency_backup_firing": 8,
    "hourly_missed": 7,  # D1: no hourly run of a guest succeeded in the whole daytime window
    "emergency_backup_ran": 7,  # one of Backup Sentinel's emergency backup jobs fired (once per run)
    "emergency_backup_not_moved": 9,  # a schedule push failed: the job fires though Backup Sentinel is alive
    "foreign_backup_job": 6,  # an enabled PVE backup job not Backup Sentinel's on an active cluster (once a day)
    "backup_target_unreachable": 6,  # a target of an active cluster unobserved for 15 min at night (once in 24 h)
    "backup_request_failed": 7,  # a backup on request failed (detail = "<request id>: <reason>")
    "backup_request_expired": 6,  # a backup on request did not start in time (detail = "<request id>: <why>")
    # --- end stage 3 ---
    # --- stage 4: offsite ---
    "offsite_pull_failed": 6,
    "offsite_overdue": 6,
    "offsite_emergency_ran": 7,
    "offsite_emergency_stale": 7,
    "offsite_foreign_job": 6,
    "offsite_hand_back_incomplete": 7,
    "offsite_pull_not_aborted": 6,
    # --- end stage 4 ---
    "restore_held": 5,  # stage 5: a scheduled restore test held by the conductor for 24 h (detail = run id)
}
# A corrupt snapshot is announced once per snapshot (its time is the detail, part of the key), an emergency
# prune run once per run (its period is the detail): kept 30 days.
_CONDUCTOR_PER_DETAIL = {
    "verify_corrupt", "emergency_ran", "backup_failed", "backup_unknown", "backup_failed_twice", "backup_missed",
    "backup_refused", "backup_guest_locked", "emergency_backup_firing", "hourly_missed", "emergency_backup_ran",
    "emergency_backup_not_moved", "foreign_backup_job", "backup_request_failed", "backup_request_expired",
    "offsite_emergency_ran",  # stage 4: offsite
}  # fmt: skip
_CONDUCTOR_BACKUP = {
    "backup_failed",
    "backup_unknown",
    "backup_failed_twice",
    "emergency_backup_stale",
    "backup_missed",
    "backup_refused",
    "backup_guest_locked",
    "emergency_backup_firing",
    "hourly_missed",
    "emergency_backup_ran",
    "emergency_backup_not_moved",
    "foreign_backup_job",
    "backup_target_unreachable",
    "backup_request_failed",
    "backup_request_expired",
}  # stage 3
_CONDUCTOR_ONCE_S = 30 * 86400
# Snapshots protected at the source without an offsite copy are announced once per offsite group and newest
# such snapshot (the detail), for good.
_CONDUCTOR_FOREVER = {"protected_no_copy", "restore_held"}


def _with_guest(subject: str, guest: str) -> str:
    """The subject with the guest's name beside its group or vmid: ".../NAME vm/100", "cluster/NAME (100)"."""
    parts = subject.split("/")
    if not guest or len(parts) < 2:
        return subject
    if parts[-2] in ("vm", "ct", "host"):
        return "/".join([*parts[:-2], f"{guest} {parts[-2]}/{parts[-1]}"])
    return "/".join([*parts[:-1], f"{guest} ({parts[-1]})"])


def notify_conductor(
    kind: str, subject: str, detail: str = "", *, log: str = "", task: str = "", guest: Any = "", **params: Any
) -> None:
    """One conductor alert: a failed GC, a corrupt snapshot an own verify found (`detail` = the snapshot),
    a verify task that ended with an error, a provenance mismatch, an overdue GC. `subject` names the
    datastore ("pbs/store") or the group ("pbs/store/ns/vm/100"). At most once per 24 h per kind and subject;
    a corrupt snapshot once per snapshot, protected source snapshots without an offsite copy once per group and
    newest snapshot, for good. `detail` is PBS's text or a time (not translated); `params` fill the texts.
    `task` (an own task's id): once per that task instead (30 days) - a failed own task is announced once each.
    `log`: the error lines of the task's log (task_log_excerpt.notification_lines), appended under the detail;
    never part of the key. `guest`: the name of the subject's guest, or a callable giving it (asked only when
    the alert is sent) - shown beside the group or vmid, never part of the key (a rename sends nothing again)."""
    if kind not in CONDUCTOR_KINDS:
        raise ValueError(f"unknown conductor notification {kind!r}")
    if task:
        claimed = _should_send(f"conductor:{kind}:task:{task}", _CONDUCTOR_ONCE_S)
    elif kind in _CONDUCTOR_FOREVER:
        claimed = _should_send(f"conductor:{kind}:{subject}:{detail}", None)
    elif kind in _CONDUCTOR_PER_DETAIL:
        claimed = _should_send(f"conductor:{kind}:{subject}:{detail}", _CONDUCTOR_ONCE_S)
    else:
        claimed = _should_send(f"conductor:{kind}:{subject}")
    if not claimed:
        return
    prefix = f"conductor_backup.notify_{kind}" if kind in _CONDUCTOR_BACKUP else f"notify.conductor_{kind}"
    try:
        subject = _with_guest(subject, str((guest() if callable(guest) else guest) or ""))
    except Exception:  # the name is a convenience: the alert goes out without it
        logger.debug("Conductor: guest name for %s unavailable", subject, exc_info=True)
    message = ts(f"{prefix}_message", subject=subject, **params)
    if detail:
        message += "\n" + detail[:500]
    if log:
        message += "\n" + ts("notify.conductor_log_lines") + "\n" + log[:1000]
    send_gotify(
        title=ts(f"{prefix}_title", subject=subject, **params),
        message=message,
        priority=CONDUCTOR_KINDS[kind],
        notification_type=f"conductor_{kind}",
    )


def notify_unencrypted_backups(cluster_name: str, unencrypted_count: int, vm_names: list[str]) -> None:
    key = f"unencrypted:{cluster_name}"
    if not _should_send(key):
        return
    vm_list = ", ".join(vm_names[:10])
    if len(vm_names) > 10:
        vm_list += f" ({ts('notify.more', count=len(vm_names) - 10)})"
    send_gotify(
        title=ts("notify.unencrypted_title", cluster=cluster_name),
        message=f"Cluster: {cluster_name}\n{ts('notify.unencrypted_message', count=unencrypted_count)}\n{vm_list}",
        priority=6,
        notification_type="unencrypted_backups",
        cluster_name=cluster_name,
    )


# ── E-Mail ────────────────────────────────────────────────────────────────


def _email_config() -> dict[str, str]:
    return db.get_settings_dict("email_")


def _encode_address(addr: str, display_name: str | None = None) -> Address | str:
    """Build a structured address so non-ASCII display names are encoded safely."""
    parsed_name, email = parseaddr(addr)
    name = display_name if display_name is not None else parsed_name
    if not email:
        return addr
    username, at, domain = email.rpartition("@")
    if not at:
        return addr
    return Address(display_name=name, username=username, domain=domain)


def _smtp_auth_plain_utf8(smtp: smtplib.SMTP, user: str, password: str) -> tuple[int, bytes]:
    payload = f"\0{user}\0{password}".encode()
    encoded = base64.b64encode(payload)
    smtp.send(b"AUTH PLAIN " + encoded + b"\r\n")
    return smtp.getreply()


def _smtp_auth_login_utf8(smtp: smtplib.SMTP, user: str, password: str) -> tuple[int, bytes]:
    encoded_user = base64.b64encode(user.encode("utf-8"))
    smtp.send(b"AUTH LOGIN " + encoded_user + b"\r\n")
    code, resp = smtp.getreply()
    if code != 334:
        return code, resp

    encoded_password = base64.b64encode(password.encode("utf-8"))
    smtp.send(encoded_password + b"\r\n")
    return smtp.getreply()


def _smtp_login(smtp: smtplib.SMTP, user: str, password: str) -> None:
    try:
        smtp.login(user, password)
        return
    except UnicodeEncodeError:
        logger.info("SMTP login contains non-ASCII characters, using UTF-8 AUTH fallback")

    smtp.ehlo_or_helo_if_needed()
    authlist = smtp.esmtp_features.get("auth", "").upper().split()

    if "PLAIN" in authlist:
        code, resp = _smtp_auth_plain_utf8(smtp, user, password)
    elif "LOGIN" in authlist:
        code, resp = _smtp_auth_login_utf8(smtp, user, password)
    else:
        raise smtplib.SMTPException("No suitable SMTP AUTH mechanism found for UTF-8 credentials.")

    if code not in (235, 503):
        raise smtplib.SMTPAuthenticationError(code, resp)


def channel_enabled(channel: str) -> bool:
    """Public check whether a channel ("gotify" / "email") is switched on."""
    return _is_enabled(channel)


def send_email(
    subject: str,
    body: str,
    attachments: list[Path] | None = None,
    html: str | None = None,
    inline_images: dict[str, bytes] | None = None,
) -> bool:
    """Send an email with optional attachments and HTML part. Returns True on success.

    `inline_images` maps a content ID to PNG data; the HTML refers to it as "cid:<id>".

    Respects the email_enabled toggle. Test emails bypass this check.
    """
    if not _is_enabled("email"):
        logger.debug("E-Mail disabled, dropping: %s", subject)
        return False

    return _send_email_raw(subject, body, attachments, html, inline_images)


def _send_email_raw(
    subject: str,
    body: str,
    attachments: list[Path] | None = None,
    html: str | None = None,
    inline_images: dict[str, bytes] | None = None,
) -> bool:
    """Actually send an email (no enable check)."""
    cfg = _email_config()
    host = cfg.get("email_host", "")
    recipients = cfg.get("email_recipients", "")
    sender = cfg.get("email_from", "")
    if not host or not recipients or not sender:
        logger.info("E-mail not configured, skipping send")
        return False

    port = int(cfg.get("email_port", "465"))
    user = cfg.get("email_user", "")
    password = decrypt(cfg.get("email_password", ""))
    tls_mode = cfg.get("email_tls", "ssl").lower()
    parsed_recipients = [_encode_address(addr, name) for name, addr in getaddresses([recipients]) if addr.strip()]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = _encode_address(sender)
    msg["To"] = tuple(parsed_recipients) if parsed_recipients else recipients
    msg.set_content(body, charset="utf-8")
    if html:
        # multipart/alternative: clients show the HTML, the text stays as fallback.
        msg.add_alternative(html, subtype="html", charset="utf-8")
        html_part = msg.get_body(preferencelist=("html",))
        for cid, png in (inline_images or {}).items():
            html_part.add_related(png, maintype="image", subtype="png", cid=f"<{cid}>", filename=f"{cid}.png")

    if attachments:
        for path in attachments:
            if path.exists():
                with open(path, "rb") as f:
                    data = f.read()
                maintype = "application"
                subtype = path.suffix.lstrip(".") or "octet-stream"
                if subtype == "pdf":
                    maintype = "application"
                msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)

    if tls_mode not in ("ssl", "starttls", "none"):
        # Never fall back to an unencrypted login because of an unknown value.
        logger.error("Sending e-mail failed: unknown encryption setting %r", tls_mode)
        return False
    try:
        context = ssl.create_default_context()
        if tls_mode == "ssl":
            with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
                if user and password:
                    _smtp_login(smtp, user, password)
                smtp.send_message(msg)
        elif tls_mode == "starttls":
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                smtp.starttls(context=context)
                if user and password:
                    _smtp_login(smtp, user, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                if user and password:
                    _smtp_login(smtp, user, password)
                smtp.send_message(msg)
        logger.info("E-Mail gesendet an %s: %s", recipients, subject)
        return True
    except Exception as exc:
        logger.error("Sending e-mail failed: %s", exc)
        return False


def test_email_delivery() -> tuple[bool, str]:
    """Send a test email directly (bypasses enable check)."""
    ok = _send_email_raw(ts("notify.email_test_subject"), ts("notify.email_test_body"))
    if ok:
        return True, t("notify.email_test_ok")
    return False, t("notify.email_test_failed")


def send_monthly_report_email(pdf_path: Path, month_label: str) -> bool:
    """Send the monthly backup report PDF via email."""
    return send_email(
        subject=ts("notify.report_subject", month=month_label),
        body=ts("notify.report_body", month=month_label),
        attachments=[pdf_path],
    )
