"""Backup schedules (pure: no I/O). `classify_schedule` lives here so pure
modules can use it without importing the API client; `app.services.proxmox`
re-exports it."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)


def classify_schedule(schedule: str) -> str:
    """Classify a Proxmox/systemd calendar schedule as 'daily' or 'weekly'."""
    lowered = schedule.lower().strip()
    if not lowered:
        return "weekly"

    if "daily" in lowered:
        return "daily"
    # Backup Sentinel's own emergency jobs: a day range to the month end (daily), with a weekday (weekly).
    if re.fullmatch(r"(mon|tue|wed|thu|fri|sat|sun) \d{4}-\d{2}-\d{2}\.\.\d{2} \d{1,2}:\d{2}", lowered):
        return "weekly"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\.\d{2} \d{1,2}:\d{2}", lowered):
        return "daily"
    if "hourly" in lowered or "*/" in lowered:
        return "daily"
    if "weekly" in lowered or "monthly" in lowered or "yearly" in lowered or "annually" in lowered:
        return "weekly"

    weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    day_hits = sum(token in lowered for token in weekdays)

    if day_hits >= 2:
        return "daily"
    if day_hits == 1:
        return "weekly"

    if re.search(r"\*-\*-\*", lowered) or re.search(r"\d{4}-\*-\*", lowered):
        return "daily"

    if re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", lowered):
        return "daily"

    logger.warning("Unrecognised schedule format %r, defaulting to weekly", schedule)
    return "weekly"
