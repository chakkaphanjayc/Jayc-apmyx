"""Proactive Apple Music audio format discovery for applemusicdecrypt."""

from __future__ import annotations

import re

if __package__.startswith("backend."):
    from ...shared.quality import normalize_quality, quality_ladder
else:
    from shared.quality import normalize_quality, quality_ladder

_ATMOS_RE = re.compile(r"^audio-(?:atmos|ec3)-\d{4}$", re.I)
_AC3_RE = re.compile(r"^audio-ac3-\d{3}$", re.I)
_ALAC_RE = re.compile(r"^audio-alac-stereo-(\d{5,6})-(\d{2})$", re.I)
_BINAURAL_RE = re.compile(r"^audio-stereo-\d{3}-binaural$", re.I)
_DOWNMIX_RE = re.compile(r"^audio-stereo-\d{3}-downmix$", re.I)
_AAC_RE = re.compile(r"^audio-stereo-\d{3}$", re.I)

_GROUP_ID_RE = re.compile(r'GROUP-ID="([^"]+)"', re.I)
_AUDIO_ATTR_RE = re.compile(r'AUDIO="([^"]+)"', re.I)
_SAMPLE_RATE_RE = re.compile(r'SAMPLE-RATE=(\d+)', re.I)
_BIT_DEPTH_RE = re.compile(r'BIT-DEPTH=(\d+)', re.I)

_TRAIT_TO_QUALITIES = {
    "atmos": ("ATMOS",),
    "spatial": ("ATMOS",),
    "dolby-atmos": ("ATMOS",),
    "lossless": ("ALAC",),
    "hi-res-lossless": ("ALAC",),
    "lossy-stereo": ("AAC", "AAC-LC"),
}


def _classify_audio_group_id(
    group_id: str,
    *,
    max_bit_depth: int = 24,
    max_sample_rate: int = 192000,
    sample_rate: int | None = None,
    bit_depth: int | None = None,
) -> str | None:
    """Map an Apple Music HLS audio group ID to a canonical quality name."""
    gid = (group_id or "").strip()
    if not gid:
        return None
    if _ATMOS_RE.match(gid) or _AC3_RE.match(gid):
        return "ATMOS"
    alac_match = _ALAC_RE.match(gid)
    if alac_match:
        sr = sample_rate if sample_rate is not None else int(alac_match.group(1))
        bd = bit_depth if bit_depth is not None else int(alac_match.group(2))
        if bd <= max_bit_depth and sr <= max_sample_rate:
            return "ALAC"
        return None
    if _BINAURAL_RE.match(gid):
        return "AAC-BINAURAL"
    if _DOWNMIX_RE.match(gid):
        return "AAC-DOWNMIX"
    if _AAC_RE.match(gid):
        return "AAC"
    return None


def parse_m3u8_qualities(
    m3u8_text: str,
    *,
    max_bit_depth: int = 24,
    max_sample_rate: int = 192000,
) -> list[str]:
    """Extract canonical downloadable qualities from an Apple Music master m3u8."""
    if not m3u8_text:
        return []
    media_extras: dict[str, tuple[int | None, int | None]] = {}
    stream_groups: list[str] = []

    for raw_line in m3u8_text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            gid_match = _GROUP_ID_RE.search(line)
            if gid_match:
                sr_match = _SAMPLE_RATE_RE.search(line)
                bd_match = _BIT_DEPTH_RE.search(line)
                media_extras[gid_match.group(1)] = (
                    int(sr_match.group(1)) if sr_match else None,
                    int(bd_match.group(1)) if bd_match else None,
                )
        elif line.startswith("#EXT-X-STREAM-INF:"):
            audio_match = _AUDIO_ATTR_RE.search(line)
            if audio_match:
                stream_groups.append(audio_match.group(1))

    # Fall back to #EXT-X-MEDIA groups if no #EXT-X-STREAM-INF AUDIO= attributes exist.
    candidates = stream_groups or list(media_extras.keys())
    found: list[str] = []
    for gid in candidates:
        sr, bd = media_extras.get(gid, (None, None))
        quality = _classify_audio_group_id(
            gid,
            max_bit_depth=max_bit_depth,
            max_sample_rate=max_sample_rate,
            sample_rate=sr,
            bit_depth=bd,
        )
        if quality and quality not in found:
            found.append(quality)
    return found


def qualities_from_audio_traits(audio_traits: list[str] | tuple[str, ...] | None) -> set[str]:
    """Map Apple Music catalog audioTraits to canonical quality hints."""
    qualities: set[str] = set()
    for trait in audio_traits or ():
        mapped = _TRAIT_TO_QUALITIES.get(str(trait or "").strip().lower(), ())
        qualities.update(mapped)
    return qualities


async def resolve_track_quality_candidates(
    raw_track: dict,
    requested_quality: str,
    settings: dict,
    *,
    ripper=None,
    api=None,
) -> tuple[tuple[str, ...], list[str]]:
    """Return (ordered_candidate_qualities, discovered_qualities) for a song track.

    When ``auto-downgrade-quality`` is disabled, returns ``((requested_quality,), [])``.
    When enabled, probes the wrapper's ``/m3u8`` (cached on ``ripper``) and the
    catalog ``extendedAssetUrls.enhancedHls`` master playlist to pick the highest
    downloadable quality in the fallback ladder on the first attempt.
    """
    canonical = normalize_quality(requested_quality, settings)
    auto_downgrade = bool((settings or {}).get("auto-downgrade-quality", True))
    if not auto_downgrade:
        return (canonical,), []

    ladder = quality_ladder(canonical, settings)
    attrs = raw_track.get("attributes") or {}
    ext_urls = attrs.get("extendedAssetUrls")
    enhanced_hls = ext_urls.get("enhancedHls") if isinstance(ext_urls, dict) else None
    audio_traits = attrs.get("audioTraits")

    checked_m3u8_source = False
    m3u8_url = None
    if ripper is not None and hasattr(ripper, "_get_m3u8_cached"):
        checked_m3u8_source = True
        m3u8_url = await ripper._get_m3u8_cached(raw_track["id"])
    if not m3u8_url and enhanced_hls:
        checked_m3u8_source = True
        m3u8_url = enhanced_hls
    elif isinstance(ext_urls, dict):
        checked_m3u8_source = True

    if m3u8_url and api is not None and hasattr(api, "download_m3u8"):
        try:
            m3u8_text = await api.download_m3u8(m3u8_url)
        except Exception:
            m3u8_text = ""
        if m3u8_text:
            max_bd = int((settings or {}).get("amd-max-bit-depth") or 24)
            max_sr = int((settings or {}).get("alac-max") or 192000)
            discovered = parse_m3u8_qualities(
                m3u8_text,
                max_bit_depth=max_bd,
                max_sample_rate=max_sr,
            )
            if discovered:
                candidates = [q for q in ladder if q in discovered]
                if "AAC-LC" in ladder and "AAC-LC" not in candidates:
                    candidates.append("AAC-LC")
                if candidates:
                    return tuple(candidates), discovered

    if checked_m3u8_source and not m3u8_url:
        if "AAC-LC" in ladder:
            return ("AAC-LC",), ["AAC-LC"]
        return ladder, []

    if isinstance(audio_traits, list) and audio_traits:
        trait_qualities = qualities_from_audio_traits(audio_traits)
        if trait_qualities:
            preferred = [q for q in ladder if q in trait_qualities]
            remaining = [q for q in ladder if q not in preferred]
            if preferred:
                return tuple(preferred + remaining), sorted(trait_qualities)

    return ladder, []
