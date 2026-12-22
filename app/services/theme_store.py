"""The installation's theme, read from app_settings.

`theme_name` is "neutral" or "own"; `theme_light` and `theme_dark` hold the own
theme's colours as JSON. Settings from before the own theme (`theme_preset` and
four base colours) are still read: they become the own theme until it is saved.
"""

from __future__ import annotations

import json

from app import db
from app.services import theme

LEGACY_KEYS = ("theme_preset", *(f"theme_{key}" for key in theme.BASE_KEYS), "theme_custom_css")


def _stored_sets(stored: dict[str, str]) -> dict | None:
    sets = {}
    for mode in theme.MODES:
        try:
            sets[mode] = json.loads(stored.get(f"theme_{mode}") or "null")
        except ValueError:
            sets[mode] = None
    return sets if any(sets.values()) else None


def active() -> tuple[str, dict[str, dict[str, str]]]:
    """(theme name, the own theme's colour sets): the sets are complete also while "neutral" is on."""
    stored = db.get_settings_dict("theme_")
    name = stored.get("theme_name", "")
    sets = _stored_sets(stored)
    if name not in theme.THEMES:  # never saved since the own theme exists
        overrides = {key: stored.get(f"theme_{key}", "") for key in theme.BASE_KEYS}
        preset, base = theme.resolve(stored.get("theme_preset"), overrides)
        if base != preset.base:
            return "own", theme.sets_from_base(preset, base)
        name = "neutral"
    return name, theme.normalize_sets(sets)


def active_theme() -> tuple[theme.Preset, theme.BaseColors]:
    """Preset + the four colours reports and mails are drawn in."""
    preset = theme.PRESETS[theme.DEFAULT_PRESET]
    name, sets = active()
    return preset, (theme.base_of(sets) if name == "own" else preset.base)
