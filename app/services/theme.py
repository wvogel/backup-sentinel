"""Colour themes: "neutral" (the stylesheet) and "own" (one colour set each for light and dark), WCAG checks."""

from __future__ import annotations

import colorsys
import re
from dataclasses import dataclass

_HEX_RE = re.compile(r"^#?([0-9a-f]{3}|[0-9a-f]{6})$")
WHITE, BLACK = "#ffffff", "#000000"


def normalize_hex(value: str | None) -> str | None:
    match = _HEX_RE.match((value or "").strip().lower())
    if not match:
        return None
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(c * 2 for c in digits)
    return f"#{digits}"


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{max(0, min(255, round(c))):02x}" for c in rgb)


def mix(a: str, b: str, weight_b: float) -> str:
    """sRGB mix: weight_b of `b` into `a`."""
    ra, rb = _rgb(a), _rgb(b)
    return _hex(tuple(x * (1 - weight_b) + y * weight_b for x, y in zip(ra, rb, strict=True)))


def rgba(hex_color: str, alpha: float) -> str:
    r, g, b = _rgb(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha})"


def _luminance(hex_color: str) -> float:
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(c) for c in _rgb(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def best_ink(surface: str, *candidates: str) -> str:
    """First candidate with ≥ 4.5:1 on `surface`, else the best of black/white."""
    for ink in candidates:
        if contrast_ratio(ink, surface) >= 4.5:
            return ink
    return max((BLACK, WHITE), key=lambda ink: contrast_ratio(ink, surface))


@dataclass(frozen=True)
class BaseColors:
    primary: str
    accent: str
    background: str
    running: str


@dataclass(frozen=True)
class Preset:
    base: BaseColors
    line: str  # borders / dividers (not overridable)
    sage: str  # calm info surfaces (not overridable)
    dark_surfaces: dict[str, str] | None = None  # overrides for dark-mode surfaces


PRESETS: dict[str, Preset] = {
    # Slate ink, blue main action, teal for running work: the base of the "neutral"
    # theme. Before the "own" theme an installation changed these four colours; such
    # settings are still read (app.services.theme_store) and become its own theme.
    "neutral": Preset(
        base=BaseColors(primary="#1e293b", accent="#2563eb", background="#f5f7fa", running="#0d9488"),
        line="#dde3ec",
        sage="#e8edf3",
    ),
}
DEFAULT_PRESET = "neutral"
BASE_KEYS = ("primary", "accent", "background", "running")


def resolve(preset_name: str | None, overrides: dict[str, str]) -> tuple[Preset, BaseColors]:
    preset = PRESETS.get(preset_name or "", PRESETS[DEFAULT_PRESET])
    values = {key: normalize_hex(overrides.get(key)) or getattr(preset.base, key) for key in BASE_KEYS}
    return preset, BaseColors(**values)


def tone(color: str, lightness: float, max_saturation: float = 0.32) -> str:
    """`color`'s hue at a fixed HSL lightness with capped saturation — dark-mode
    surfaces are clearly tinted by the brand colour (a navy primary: a muted navy),
    but neither a saturated navy page nor near-black grey."""
    r, g, b = (c / 255 for c in _rgb(color))
    hue, _l, sat = colorsys.rgb_to_hls(r, g, b)
    return _hex(tuple(c * 255 for c in colorsys.hls_to_rgb(hue, lightness, min(sat, max_saturation))))


def derive_tokens(preset: Preset, base: BaseColors) -> dict[str, dict[str, str]]:
    p, a, bg, run = base.primary, base.accent, base.background, base.running
    accent_ink = best_ink(a, p)
    header_text = best_ink(p, "#f6f7ff")
    light = {
        "--bg": bg,
        "--panel": WHITE,
        "--panel-alt": mix(bg, WHITE, 0.5),
        "--ink": p,
        "--muted": mix(p, bg, 0.42),
        "--accent": p,
        "--line": preset.line,
        "--chip": mix(p, WHITE, 0.94),
        "--chip-border": mix(p, WHITE, 0.82),
        "--header-bg": p,
        "--header-border": mix(p, WHITE, 0.15),
        "--header-link": header_text,
        "--header-link-muted": mix(header_text, p, 0.25),
        "--btn-bg": p,
        "--btn-text": header_text,
        "--btn-border": mix(p, WHITE, 0.22),
        "--accent-fill": a,
        "--accent-ink": accent_ink,
        "--running": run,
        "--running-soft": rgba(run, 0.10),
        "--running-fill": rgba(run, 0.20),
        "--sage": preset.sage,
        "--sage-ink": p,
    }
    # Dark surfaces: the primary's hue with moderate saturation at fixed
    # lightness — light text always reads well on them.
    dark_ink = tone(p, 0.94, 0.10)
    dark_bg = tone(p, 0.11)
    dark_panel = tone(p, 0.155)
    dark_header = tone(p, 0.125)
    dark_btn = tone(p, 0.28)
    dark_run = mix(run, WHITE, 0.35)
    # A neon accent glares on dark surfaces: lighter and less saturated.
    dark_accent = tone(a, 0.70, 0.70)
    dark = {
        "--bg": dark_bg,
        "--panel": dark_panel,
        "--panel-alt": tone(p, 0.13),
        "--ink": dark_ink,
        "--muted": tone(p, 0.72, 0.14),
        "--accent": dark_ink,
        "--line": tone(p, 0.25),
        "--chip": tone(p, 0.125),
        "--chip-border": tone(p, 0.31),
        "--header-bg": dark_header,
        "--header-border": rgba(WHITE, 0.12),
        "--header-link": best_ink(dark_header, dark_ink),
        "--header-link-muted": tone(p, 0.76, 0.14),
        "--btn-bg": dark_btn,
        "--btn-text": best_ink(dark_btn, dark_ink),
        "--btn-border": tone(p, 0.38),
        "--accent-fill": dark_accent,
        "--accent-ink": best_ink(dark_accent, p),
        "--running": dark_run,
        "--running-soft": rgba(dark_run, 0.10),
        "--running-fill": rgba(dark_run, 0.22),
        "--sage": mix(preset.sage, dark_panel, 0.80),
        "--sage-ink": mix(preset.sage, WHITE, 0.30),
    }
    if preset.dark_surfaces:
        dark.update(preset.dark_surfaces)
    return {"light": light, "dark": dark}


@dataclass(frozen=True)
class ContrastWarning:
    key: str
    ratio: float
    minimum: float


def check_contrast(base: BaseColors) -> list[ContrastWarning]:
    checks = [
        ("background", contrast_ratio(base.primary, base.background), 4.5),
        ("accent", contrast_ratio(best_ink(base.accent, base.primary), base.accent), 4.5),
        ("primary", contrast_ratio(best_ink(base.primary, "#f6f7ff"), base.primary), 4.5),
        ("running", contrast_ratio(base.running, base.background), 3.0),
    ]
    return [ContrastWarning(key, round(ratio, 2), minimum) for key, ratio, minimum in checks if ratio < minimum]


def render_css(tokens: dict[str, dict[str, str]]) -> str:
    def block(values: dict[str, str]) -> str:
        return "".join(f"{k}:{v};" for k, v in values.items())

    return f':root{{{block(tokens["light"])}}}html[data-theme="dark"]{{{block(tokens["dark"])}}}'


# ── The two themes ───────────────────────────────────────────────────────────
# "neutral" is the stylesheet as it ships. "own" is the installation's: one
# colour per field, for light and for dark, set under Settings → Appearance.
THEMES = ("neutral", "own")
MODES = ("light", "dark")
# field → the CSS tokens it sets, grouped as the editor shows them.
FIELD_GROUPS: tuple[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], ...] = (
    (
        "surfaces",
        (
            ("bg", ("--bg",)),
            ("panel", ("--panel",)),
            ("tile", ("--panel-alt",)),
            ("chip", ("--chip",)),
            ("sage", ("--sage",)),
        ),
    ),
    ("lines", (("line", ("--line",)), ("chip_border", ("--chip-border",)))),
    ("text", (("ink", ("--ink", "--accent")), ("muted", ("--muted",)), ("sage_ink", ("--sage-ink",)))),
    (
        "header",
        (
            ("header", ("--header-bg",)),
            ("header_line", ("--header-border",)),
            ("header_ink", ("--header-link",)),
            ("header_muted", ("--header-link-muted",)),
            ("header_active", ("--header-active",)),
        ),
    ),
    ("button", (("btn", ("--btn-bg",)), ("btn_ink", ("--btn-text",)), ("btn_line", ("--btn-border",)))),
    (
        "colours",
        (
            ("accent", ("--accent-fill",)),
            ("accent_ink", ("--accent-ink",)),
            ("running", ("--running",)),
            ("idle", ("--unknown",)),
        ),
    ),
)
FIELD_VARS: dict[str, tuple[str, ...]] = {key: css for _group, fields in FIELD_GROUPS for key, css in fields}
FIELD_KEYS = tuple(FIELD_VARS)
# The stylesheet's own values (tests/test_theme.py keeps the two in step).
NEUTRAL: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#f5f7fa",
        "panel": "#ffffff",
        "tile": "#fafbfc",
        "chip": "#f2f2f3",
        "sage": "#e8edf3",
        "line": "#dde3ec",
        "chip_border": "#d6d8dc",
        "ink": "#1e293b",
        "muted": "#78808b",
        "sage_ink": "#1e293b",
        "header": "#1e293b",
        "header_line": "#404958",
        "header_ink": "#f6f7ff",
        "header_muted": "#c0c4ce",
        "header_active": "#f6f7ff",
        "btn": "#1e293b",
        "btn_ink": "#f6f7ff",
        "btn_line": "#505866",
        "accent": "#2563eb",
        "accent_ink": "#ffffff",
        "running": "#0d9488",
        "idle": "#5b667a",
    },
    "dark": {
        "bg": "#131a25",
        "panel": "#1b2434",
        "tile": "#171f2c",
        "chip": "#161d2a",
        "sage": "#444c5a",
        "line": "#2b3b54",
        "chip_border": "#364968",
        "ink": "#eeeff1",
        "muted": "#aeb5c2",
        "sage_ink": "#eff2f7",
        "header": "#161d2a",
        "header_line": "#323844",
        "header_ink": "#eeeff1",
        "header_muted": "#b9c0ca",
        "header_active": "#eeeff1",
        "btn": "#31425e",
        "btn_ink": "#eeeff1",
        "btn_line": "#425980",
        "accent": "#7d9ee8",
        "accent_ink": "#1e293b",
        "running": "#62b9b2",
        "idle": "#c5ceda",
    },
}
_RGBA_RE = re.compile(r"^rgba\((\d+), (\d+), (\d+), ([\d.]+)\)$")


def normalize_sets(raw: dict | None) -> dict[str, dict[str, str]]:
    """Both colour sets, complete: a missing or unusable value is the neutral one."""
    sets: dict[str, dict[str, str]] = {}
    for mode in MODES:
        given = (raw or {}).get(mode)
        given = given if isinstance(given, dict) else {}
        sets[mode] = {
            key: normalize_hex(given.get(key) if isinstance(given.get(key), str) else None) or NEUTRAL[mode][key]
            for key in FIELD_KEYS
        }
    return sets


def sets_from_base(preset: Preset, base: BaseColors) -> dict[str, dict[str, str]]:
    """The colour sets four base colours used to stand for (settings from before the "own" theme)."""
    tokens = derive_tokens(preset, base)
    sets: dict[str, dict[str, str]] = {}
    for mode in MODES:
        values = {key: tokens[mode].get(css[0], "") for key, css in FIELD_VARS.items()}
        if match := _RGBA_RE.match(values["header_line"]):  # a see-through border: as it shows on the header
            r, g, b, alpha = match.groups()
            values["header_line"] = mix(values["header"], _hex((int(r), int(g), int(b))), float(alpha))
        values["header_active"] = values["header_ink"]
        values["idle"] = NEUTRAL[mode]["idle"]
        sets[mode] = values
    return normalize_sets(sets)


def base_of(sets: dict[str, dict[str, str]]) -> BaseColors:
    """The four colours reports and mails are drawn in, from the light set."""
    light = sets["light"]
    return BaseColors(primary=light["header"], accent=light["accent"], background=light["bg"], running=light["running"])


def tokens_for(sets: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """CSS tokens of a pair of colour sets (render_css turns them into a stylesheet)."""
    tokens: dict[str, dict[str, str]] = {}
    for mode in MODES:
        values = {css: sets[mode][key] for key, names in FIELD_VARS.items() for css in names}
        run = sets[mode]["running"]
        values["--running-soft"] = rgba(run, 0.10)
        values["--running-fill"] = rgba(run, 0.20 if mode == "light" else 0.22)
        tokens[mode] = values
    return tokens


# (text, the surface it stands on, least contrast): what must stay readable.
CONTRAST_PAIRS: tuple[tuple[str, str, float], ...] = (
    ("ink", "panel", 4.5),
    ("ink", "bg", 4.5),
    ("muted", "panel", 3.0),
    ("sage_ink", "sage", 4.5),
    ("header_ink", "header", 4.5),
    ("header_active", "header", 3.0),
    ("btn_ink", "btn", 4.5),
    ("accent_ink", "accent", 4.5),
    ("running", "panel", 3.0),
)


def check_sets(sets: dict[str, dict[str, str]]) -> list[ContrastWarning]:
    """Pairs of an own theme that read badly; the key is "<mode>.<field>"."""
    warnings = []
    for mode in MODES:
        for ink, surface, minimum in CONTRAST_PAIRS:
            ratio = contrast_ratio(sets[mode][ink], sets[mode][surface])
            if ratio < minimum:
                warnings.append(ContrastWarning(f"{mode}.{ink}", round(ratio, 2), minimum))
    return warnings
