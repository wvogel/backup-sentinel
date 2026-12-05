"""The conductor's defaults for the whole app: the `conductor.*` keys of the app
settings store (what a missing key means is decided in `settings`: the built-in
constant), saved with the audit trail every other setting has."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import db
from app.services.conductor import settings

# The groups of the settings tab, each saved (and reset) on its own.
GROUPS: dict[str, tuple[str, ...]] = {
    "retention": ("retention_daily", "retention_weekly", "retention_offsite"),
    "maintenance": ("gc_interval_days", "verify_recheck_days", "verify_every_days"),
    "day": ("start_time", "night_end", "weekly_day"),
    "sync": ("windows", "cycle_start", "pulls_per_direction", "pulls_per_link"),
}


def load() -> dict[str, Any]:
    """The app defaults that are set (field -> value), one query; read live, like the other settings."""
    return settings.parse_app_defaults(db.get_settings_dict(settings.APP_PREFIX))


def save(group: str, values: Mapping[str, Any], actor: str) -> list[str]:
    """Store the group's fields. A field set to None, or still equal to the built-in constant and not
    stored before, is not stored (it reads as the built-in); returns the keys changed. Audited."""
    if group not in GROUPS:
        raise ValueError(f"unknown group {group!r}")
    existing = db.get_settings_dict(settings.APP_PREFIX)
    write: dict[str, str] = {}
    remove: list[str] = []
    audit: list[dict[str, str]] = []
    for field in GROUPS[group]:
        key = settings.APP_PREFIX + field
        value = values.get(field)
        old = existing.get(key, "")
        if value is None or (value == settings.BUILTINS[field] and not old):
            if old:
                remove.append(key)
                audit.append({"actor": actor, "key": key, "old_value": old, "new_value": ""})
            continue
        text = settings.app_default_text(value)
        if text != old:
            write[key] = text
            audit.append({"actor": actor, "key": key, "old_value": old, "new_value": text})
    if write:
        db.save_settings(write)
    db.delete_settings(remove)
    db.append_settings_audit_entries(audit)
    return [a["key"] for a in audit]


def reset(group: str, actor: str) -> list[str]:
    """Back to the built-in constants: the group's keys are removed. Audited."""
    return save(group, {}, actor)
