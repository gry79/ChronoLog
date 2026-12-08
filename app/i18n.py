"""JSON catalogs. A new language is a file in app/translations named <code>.json."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

_DIR = Path(__file__).resolve().parent / "translations"
FALLBACK_LANGUAGE = "en"
# Direct service calls have no request. They keep the original German wording.
_SOURCE_LANGUAGE = "de"

_EN_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _load() -> dict[str, dict[str, str]]:
    catalogs: dict[str, dict[str, str]] = {}
    if not _DIR.is_dir():
        return catalogs
    for path in sorted(_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            catalogs[path.stem] = {str(key): str(value) for key, value in data.items()}
    return catalogs


CATALOGS: dict[str, dict[str, str]] = _load()


def available_languages() -> list[str]:
    return sorted(CATALOGS)


def language_label(code: str) -> str:
    """Endonym of a catalog language. The same name in every UI language.

    Catalogs store it under ``lang.<code>``. An identity value (the key itself)
    is skipped, so a German catalog that only mirrors its keys still shows
    Deutsch and English.
    """
    key = f"lang.{code}"
    seen: set[str] = set()
    for lang in (code, FALLBACK_LANGUAGE, *available_languages()):
        if lang in seen:
            continue
        seen.add(lang)
        label = (CATALOGS.get(lang) or {}).get(key)
        if label and label != key:
            return label
    return code


def negotiate(header: str | None) -> str:
    """Pick a catalog from an Accept-Language header. Unknown lists fall back to English."""
    available = set(CATALOGS)
    fallback = FALLBACK_LANGUAGE if FALLBACK_LANGUAGE in available else next(iter(available), FALLBACK_LANGUAGE)
    if not header or not available:
        return fallback
    for tag in _accept_language_tags(header):
        if tag in available:
            return tag
        base = tag.split("-", 1)[0]
        if base in available:
            return base
    return fallback


def current_language() -> str:
    try:
        from flask import g, has_request_context

        if has_request_context():
            lang = getattr(g, "lang", None)
            if isinstance(lang, str) and lang in CATALOGS:
                return lang
    except Exception:
        pass
    if _SOURCE_LANGUAGE in CATALOGS:
        return _SOURCE_LANGUAGE
    return FALLBACK_LANGUAGE


def t(message: str | None, **kwargs) -> str:
    """Translate a German source string. Unknown messages are returned unchanged."""
    if not message:
        return ""
    lang = current_language()
    catalog = CATALOGS.get(lang) or {}
    text = catalog.get(message)
    if text is None and lang != FALLBACK_LANGUAGE:
        text = CATALOGS.get(FALLBACK_LANGUAGE, {}).get(message)
    if text is None:
        text = message
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text


def format_date(value: date) -> str:
    if current_language() == "de":
        return f"{value.day:02d}.{value.month:02d}.{value.year}"
    return f"{_EN_MONTHS[value.month - 1]} {value.day}, {value.year}"


def format_timestamp(value) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(value, datetime):
        return "—"
    if current_language() == "de":
        return value.strftime("%d.%m.%Y %H:%M")
    return f"{_EN_MONTHS[value.month - 1]} {value.day}, {value.year} {value.strftime('%H:%M')}"


def javascript_catalog() -> dict[str, str]:
    """Every catalog entry in the active language, for same-origin scripts."""
    lang = current_language()
    catalog = CATALOGS.get(lang) or CATALOGS.get(FALLBACK_LANGUAGE) or {}
    return dict(catalog)


def _accept_language_tags(header: str) -> list[str]:
    ranked: list[tuple[float, int, str]] = []
    for index, part in enumerate(header.split(",")):
        pieces = [piece.strip() for piece in part.split(";") if piece.strip()]
        if not pieces:
            continue
        tag = pieces[0].lower().replace("_", "-")
        quality = 1.0
        for extra in pieces[1:]:
            if extra.lower().startswith("q="):
                try:
                    quality = float(extra[2:].strip())
                except ValueError:
                    quality = 0.0
        if tag and quality > 0:
            ranked.append((-quality, index, tag))
    ranked.sort()
    return [tag for _, _, tag in ranked]
