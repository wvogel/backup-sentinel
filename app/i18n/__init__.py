from __future__ import annotations

import contextvars
import json
import os

_translations: dict[str, dict[str, str]] = {}
_i18n_dir = os.path.dirname(__file__)

SUPPORTED_LANGUAGES = ["en", "de"]
DEFAULT_LANGUAGE = "de"

_current_lang: contextvars.ContextVar[str] = contextvars.ContextVar("current_lang", default=DEFAULT_LANGUAGE)


def _load_lang(lang: str) -> dict[str, str]:
    if lang not in SUPPORTED_LANGUAGES:  # the name becomes a file name: only the languages that exist
        return {}
    if lang not in _translations:
        path = os.path.join(_i18n_dir, f"{lang}.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                _translations[lang] = json.load(f)
        else:
            _translations[lang] = {}
    return _translations[lang]


def t(key: str, **kwargs) -> str:
    """Translate into the current request's language (cookie-based)."""
    return tl(_current_lang.get(), key, **kwargs)


def ts(key: str, **kwargs) -> str:
    """Translate into the server language (`BSENTINEL_REPORT_LANGUAGE`).

    For text produced outside a request — notifications, sync logs, PDFs —
    where there is no user to take the language from.
    """
    from app.config import REPORT_LANGUAGE

    return tl(REPORT_LANGUAGE, key, **kwargs)


def tl(lang: str, key: str, **kwargs) -> str:
    """Translate into an explicit language, falling back to English, then the key."""
    strings = _load_lang(lang)
    text = strings.get(key)
    if text is None and lang != "en":
        text = _load_lang("en").get(key)
    if text is None:
        text = key
    if kwargs:
        for k, v in kwargs.items():
            text = text.replace("{" + k + "}", str(v))
    return text


def get_translations(lang: str | None = None) -> dict[str, str]:
    if lang is None:
        lang = _current_lang.get()
    return dict(_load_lang(lang))


def set_language(lang: str) -> None:
    if lang in SUPPORTED_LANGUAGES:
        _current_lang.set(lang)
    else:
        _current_lang.set(DEFAULT_LANGUAGE)


def get_language() -> str:
    return _current_lang.get()
