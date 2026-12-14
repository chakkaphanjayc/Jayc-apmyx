"""Canonical audio quality downgrade ladder and codec-unavailable detection."""

from __future__ import annotations

import re

AUTO_DOWNGRADE_QUALITY_KEY = "auto-downgrade-quality"

SUPPORTED_QUALITIES = (
    "ALAC",
    "ATMOS",
    "AAC-BINAURAL",
    "AAC-DOWNMIX",
    "AAC",
    "AAC-LC",
)

QUALITY_FALLBACK_LADDERS = {
    "ATMOS": ("ATMOS", "ALAC", "AAC", "AAC-LC"),
    "ALAC": ("ALAC", "AAC", "AAC-LC"),
    "AAC-BINAURAL": ("AAC-BINAURAL", "AAC", "AAC-LC"),
    "AAC-DOWNMIX": ("AAC-DOWNMIX", "AAC", "AAC-LC"),
    "AAC": ("AAC", "AAC-LC"),
    "AAC-LC": ("AAC-LC",),
}

_NON_CODEC_ERROR_RE = re.compile(
    r"(?:"
    r"authentication required|not authenticated|logged[\s._-]?out|not logged|"
    r"no such account|sign in to wrapper|"
    r"unauthenticated|HTTP\s*(?:401|403|429)|rate\s*limit|too many requests|"
    r"timed out|timeout|connection refused|connection reset|actively refused|"
    r"no connection could be made|connecterror|wrapper_unavailable|invalid ckc|playback error|"
    r"no space left|permission denied|read-only file system|music mount|"
    r"song not found on apple music|track not found|no matching tracks|"
    r"no tracks found|unavailable in|region[- ]locked|removed from|"
    r"media is not streamable|this (?:song|track|album|playlist|music-video) does not exist|"
    r"does not exist in all available storefronts|found no supported media|"
    r"selected tracks are absent"
    r")",
    re.I,
)

_CODEC_UNAVAILABLE_RE = re.compile(
    r"(?:"
    r"audio codec\s+['\"]?[a-z0-9_.-]+['\"]?\s+not found|"
    r"\bcodec\s+['\"]?[a-z0-9_.-]+['\"]?\s+not found|"
    r"(?:lossless|atmos|dolby\s*atmos|spatial|binaural|downmix|aac(?:-lc|-binaural|-downmix)?|alac|ec3|ac3)\s+(?:audio\s+)?does not exist|"
    r"\baudio\s+does not exist|"
    r"no media segment found in (?:legacy\s+)?playlist|"
    r"(?:requested\s+)?(?:format|codec)\s+(?:['\"]?[a-z0-9_.-]+['\"]?\s+)?(?:is\s+)?(?:not available|unavailable)|"
    r"no audio track found|no stream info|"
    r"no (?:downloadable|playable|matching|supported) audio (?:stream|format|codec|variant)|"
    r"enhancedhls\s+(?:is\s+)?(?:missing|unavailable|not found|does not exist)"
    r")",
    re.I,
)

_NON_CODEC_CODES = frozenset(
    {
        "authentication_required",
        "wrapper_unavailable",
        "network_error",
        "music_unavailable",
        "missing_dependency",
        "incompatible_wrapper",
        "invalid_url",
        "invalid_request",
        "invalid_wrapper",
        "invalid_endpoint",
        "invalid_storefront",
        "unsupported_storefront",
        "unsupported_setting",
        "no_tracks",
        "not_found",
        "track_not_found",
        "missing",
        "unavailable",
    }
)


def normalize_quality(quality: str | None, settings: dict | None = None) -> str:
    """Return a canonical uppercase quality name."""
    raw = str(quality or "ALAC").strip().upper() or "ALAC"
    if raw == "AAC" and isinstance(settings, dict):
        aac_type = str(settings.get("aac-type") or "").strip().lower()
        if aac_type in {"aac-binaural", "aac-downmix"}:
            return aac_type.upper()
    if raw in QUALITY_FALLBACK_LADDERS:
        return raw
    return "ALAC"


def is_supported_quality(quality: str | None) -> bool:
    """Return True if quality is a recognized canonical quality name."""
    return str(quality or "").strip().upper() in QUALITY_FALLBACK_LADDERS


def quality_ladder(quality: str | None, settings: dict | None = None) -> tuple[str, ...]:
    """Return the ordered fallback ladder starting with the requested quality."""
    canonical = normalize_quality(quality, settings)
    return QUALITY_FALLBACK_LADDERS[canonical]


def next_fallback_quality(
    current_quality: str | None,
    attempted: set[str] | list[str] | tuple[str, ...] | None = None,
    settings: dict | None = None,
) -> str | None:
    """Return the next lower quality in the ladder, or None if exhausted."""
    canonical = normalize_quality(current_quality, settings)
    seen = {normalize_quality(item) for item in (attempted or ())}
    seen.add(canonical)
    for candidate in QUALITY_FALLBACK_LADDERS[canonical]:
        if candidate not in seen:
            return candidate
    return None


def apply_quality_to_settings(quality: str, settings: dict | None) -> dict:
    """Return a shallow-copied settings dict aligned with the given canonical quality."""
    updated = dict(settings or {})
    canonical = normalize_quality(quality)
    if canonical in {"AAC-BINAURAL", "AAC-DOWNMIX", "AAC-LC"}:
        updated["aac-type"] = canonical.lower()
    elif canonical == "AAC":
        updated["aac-type"] = "aac"
    return updated


def is_codec_unavailable_error(exc_or_message, code: str | None = None) -> bool:
    """Return True when an error indicates the requested audio codec is unavailable."""
    err_code = str(code if code is not None else getattr(exc_or_message, "code", "") or "").strip().lower()
    if err_code in _NON_CODEC_CODES:
        return False
    message = str(exc_or_message or "").strip()
    if not message and err_code not in {"codec_unavailable", "unsupported_quality"}:
        return False
    if _NON_CODEC_ERROR_RE.search(message):
        return False
    if err_code == "codec_unavailable":
        return True
    if err_code == "unsupported_quality" and _CODEC_UNAVAILABLE_RE.search(message):
        return True
    return bool(_CODEC_UNAVAILABLE_RE.search(message))
