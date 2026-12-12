"""Shared track version classification and duplicate-song detection helpers."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlsplit

PREVENT_DUPLICATE_SONGS_KEY = "prevent-duplicate-songs"
REFUSE_INSTRUMENTAL_KEY = "refuse-instrumental"
REFUSE_TV_VERSION_KEY = "refuse-tv-version"

_OPEN_BRACKETS = r"[\(\[\{（【「『]"
_CLOSE_BRACKETS = r"[\)\]}）】」』]"
_SEPARATORS = r"(?:[-–—~:/／|｜]|^|\s-\s)"

# Tokens that indicate an instrumental / off-vocal / karaoke track.
_INSTRUMENTAL_TOKENS = (
    r"instrumental",
    r"inst\.?",
    r"off[\s\-_]?vocal",
    r"karaoke",
    r"minus[\s\-_]?one",
    r"backing\s+track",
    r"no\s+vocals?",
    r"インスト(?:ゥルメンタル)?",
    r"オフ[\s・]?ボーカル",
    r"カラオケ",
    r"歌なし",
    r"伴奏",
    r"純音樂",
    r"纯音乐",
    r"無人聲",
    r"无人声",
    r"반주",
)

# Tokens that indicate a TV-size / anime-size / TV edit version.
_TV_VERSION_TOKENS = (
    r"tv[\s\-_]?size",
    r"tv[\s\-_]?version",
    r"tv[\s\-_]?ver\.?",
    r"tv[\s\-_]?edit",
    r"tv[\s\-_]?mix",
    r"anime[\s\-_]?size",
    r"anime[\s\-_]?ver\.?",
    r"anime[\s\-_]?version",
    r"anime[\s\-_]?edit",
    r"tv(?:アニメ)?サイズ",
    r"アニメサイズ",
    r"テレビサイズ",
)


def _build_version_patterns(tokens: tuple[str, ...]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    joined = "|".join(tokens)
    # 1. Inside brackets/parentheses anywhere in the title, allowing prefixes/suffixes like
    #    "(Original Instrumental)", "[TV Size Ver.]", "(off vocal, 2024)", "【インスト】"
    bracketed = re.compile(
        rf"{_OPEN_BRACKETS}[^()\[\]（）【】「」]*?(?<![a-z0-9])(?:{joined})(?![a-z0-9])[^()\[\]（）【】「」]*?{_CLOSE_BRACKETS}",
        re.IGNORECASE,
    )
    # 2. Trailing after a separator like " - Instrumental", " / TV Size", " - Inst.",
    #    or standalone at the very end of the title after whitespace.
    suffixed = re.compile(
        rf"(?:\s*[-–—~:/／|｜]\s*|\s+)(?:{joined})(?:\s+(?:ver\.?|version|mix|edit))?\s*$",
        re.IGNORECASE,
    )
    return bracketed, suffixed


_INST_BRACKET_RE, _INST_SUFFIX_RE = _build_version_patterns(_INSTRUMENTAL_TOKENS)
_TV_BRACKET_RE, _TV_SUFFIX_RE = _build_version_patterns(_TV_VERSION_TOKENS)

_FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[（【](?:feat\.?|ft\.?|featuring|with)\s+[^)\]）】]+[\)\]）】]",
    re.IGNORECASE,
)
_FEAT_SUFFIX_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s()\[\]]+", re.UNICODE)


def filter_flags_from_settings(settings: dict | None, *, default: bool = True) -> dict[str, bool]:
    """Return boolean filter flags from a settings dictionary."""
    cfg = settings if isinstance(settings, dict) else {}
    return {
        "prevent_duplicate_songs": bool(
            cfg.get(PREVENT_DUPLICATE_SONGS_KEY, default)
        ),
        "refuse_instrumental": bool(
            cfg.get(REFUSE_INSTRUMENTAL_KEY, default)
        ),
        "refuse_tv_version": bool(
            cfg.get(REFUSE_TV_VERSION_KEY, default)
        ),
    }


def classify_track_version(title: str | None, attributes: dict | None = None) -> dict:
    """Classify whether a track title represents an instrumental or TV-size version.

    Uses strict bracketed and separator/suffix patterns so normal titles like
    "The Instrument", "MTV Unplugged", or "TV Party" are not false-positived.
    """
    raw_title = str(title or "").strip()
    if not raw_title and isinstance(attributes, dict):
        raw_title = str(attributes.get("name") or "").strip()
    normalized = unicodedata.normalize("NFKC", raw_title)

    is_instrumental = bool(
        normalized
        and (_INST_BRACKET_RE.search(normalized) or _INST_SUFFIX_RE.search(normalized))
    )
    is_tv_version = bool(
        normalized
        and (_TV_BRACKET_RE.search(normalized) or _TV_SUFFIX_RE.search(normalized))
    )

    reasons: list[str] = []
    if is_instrumental:
        reasons.append("instrumental")
    if is_tv_version:
        reasons.append("tv_version")

    return {
        "is_instrumental": is_instrumental,
        "is_tv_version": is_tv_version,
        "reasons": reasons,
    }


def normalize_text(value: str | None) -> str:
    """Unicode-normalize, lowercase, and collapse whitespace."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return _WHITESPACE_RE.sub(" ", text)


def normalize_artist(artist: str | None) -> str:
    """Normalize artist name for duplicate comparison."""
    text = normalize_text(artist)
    if not text:
        return ""
    text = text.replace("＆", "&").replace(" and ", " & ")
    text = _PUNCT_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def normalize_title(title: str | None, *, strip_feat: bool = True) -> str:
    """Normalize song title while preserving distinct version tags like (Live)/(Remix)."""
    text = normalize_text(title)
    if not text:
        return ""
    if strip_feat:
        text = _FEAT_BRACKET_RE.sub("", text)
        text = _FEAT_SUFFIX_RE.sub("", text)
    text = _PUNCT_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def normalize_song_identity(artist: str | None, title: str | None) -> tuple[str, str] | None:
    """Return normalized (artist, title) tuple if both are meaningful."""
    norm_title = normalize_title(title)
    norm_artist = normalize_artist(artist)
    if not norm_title or not norm_artist:
        return None
    if norm_artist in {"unknown artist", "unknown"} or norm_title in {"unknown", "untitled"}:
        return None
    return (norm_artist, norm_title)


def canonical_song_url(url: str | None) -> str:
    """Normalize an Apple Music URL for duplicate comparison."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw.rstrip("/")
    query = [(k, v) for k, v in parse_qsl(parts.query) if k == "i"]
    qs = f"?{query[0][0]}={query[0][1]}" if query else ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}{qs}"


def extract_track_id(item: dict | str | None) -> str | None:
    """Extract an Apple Music track ID from a track dict or URL."""
    if isinstance(item, str):
        parts = urlsplit(item.strip())
        query = dict(parse_qsl(parts.query))
        if query.get("i"):
            return str(query["i"])
        segs = [s for s in parts.path.split("/") if s]
        for idx, seg in enumerate(segs):
            if seg == "song" and idx + 1 < len(segs):
                candidate = segs[-1]
                if candidate:
                    return candidate
        return None

    if not isinstance(item, dict):
        return None

    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    play_params = attrs.get("playParams") if isinstance(attrs.get("playParams"), dict) else {}
    for candidate in (
        item.get("track_id"),
        item.get("id"),
        play_params.get("catalogId"),
    ):
        if candidate is not None and str(candidate).strip():
            return str(candidate).strip()

    for url_field in (item.get("url"), item.get("appleMusicUrl"), attrs.get("url")):
        tid = extract_track_id(url_field)
        if tid:
            return tid
    return None


def track_metadata_fields(track: dict) -> tuple[str, str]:
    """Extract (title, artist) from a track or catalog item dict."""
    attrs = track.get("attributes") if isinstance(track.get("attributes"), dict) else {}
    title = str(
        track.get("name")
        or track.get("title")
        or attrs.get("name")
        or ""
    ).strip()
    artist = str(
        track.get("artist")
        or attrs.get("artistName")
        or ""
    ).strip()
    return title, artist


def evaluate_track(
    track: dict,
    *,
    known_track_ids: set[str] | None = None,
    known_urls: set[str] | None = None,
    known_song_keys: set[tuple[str, str]] | None = None,
    flags: dict[str, bool] | None = None,
) -> dict:
    """Evaluate a single track against version filters and duplicate indexes."""
    cfg = flags or filter_flags_from_settings(None, default=True)
    title, artist = track_metadata_fields(track)
    attrs = track.get("attributes") if isinstance(track.get("attributes"), dict) else None
    tid = extract_track_id(track)
    url = canonical_song_url(
        track.get("url")
        or track.get("appleMusicUrl")
        or (attrs.get("url") if attrs else None)
    )
    song_key = normalize_song_identity(artist, title)

    version = classify_track_version(title, attrs)
    is_duplicate = False
    duplicate_reason = None
    if tid and known_track_ids and tid in known_track_ids:
        is_duplicate = True
        duplicate_reason = "track_id"
    elif url and known_urls and url in known_urls:
        is_duplicate = True
        duplicate_reason = "url"
    elif song_key and known_song_keys and song_key in known_song_keys:
        is_duplicate = True
        duplicate_reason = "artist_title"

    refuse_reasons: list[str] = []
    if cfg.get("prevent_duplicate_songs") and is_duplicate:
        refuse_reasons.append("duplicate")
    if cfg.get("refuse_instrumental") and version["is_instrumental"]:
        refuse_reasons.append("instrumental")
    if cfg.get("refuse_tv_version") and version["is_tv_version"]:
        refuse_reasons.append("tv_version")

    return {
        "track_id": tid,
        "title": title,
        "artist": artist,
        "url": url,
        "song_key": song_key,
        "is_duplicate": is_duplicate,
        "duplicate_reason": duplicate_reason,
        "is_instrumental": version["is_instrumental"],
        "is_tv_version": version["is_tv_version"],
        "refuse_reasons": refuse_reasons,
        "allowed": not refuse_reasons,
    }


def evaluate_tracks_for_download(
    tracks: list[dict],
    *,
    known_track_ids: set[str] | None = None,
    known_urls: set[str] | None = None,
    known_song_keys: set[tuple[str, str]] | None = None,
    settings: dict | None = None,
    default_enabled: bool = True,
) -> dict:
    """Filter a list of tracks for download, deduplicating against known items and within the batch."""
    flags = filter_flags_from_settings(settings, default=default_enabled)
    seen_ids = set(known_track_ids or ())
    seen_urls = set(known_urls or ())
    seen_keys = set(known_song_keys or ())

    allowed: list[dict] = []
    skipped_duplicates: list[dict] = []
    skipped_filtered: list[dict] = []

    for track in tracks:
        ev = evaluate_track(
            track,
            known_track_ids=seen_ids,
            known_urls=seen_urls,
            known_song_keys=seen_keys,
            flags=flags,
        )
        if not ev["allowed"]:
            entry = {
                "id": ev["track_id"],
                "name": ev["title"],
                "artist": ev["artist"],
                "url": ev["url"],
                "reasons": list(ev["refuse_reasons"]),
            }
            if "duplicate" in ev["refuse_reasons"]:
                entry["duplicate_reason"] = ev["duplicate_reason"]
                skipped_duplicates.append(entry)
            else:
                skipped_filtered.append(entry)
            continue

        allowed.append(track)
        if flags["prevent_duplicate_songs"]:
            if ev["track_id"]:
                seen_ids.add(ev["track_id"])
            if ev["url"]:
                seen_urls.add(ev["url"])
            if ev["song_key"]:
                seen_keys.add(ev["song_key"])

    return {
        "allowed": allowed,
        "skipped_duplicates": skipped_duplicates,
        "skipped_filtered": skipped_filtered,
        "flags": flags,
    }
