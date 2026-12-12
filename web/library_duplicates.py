"""Local library duplicate finder, keep-best ranker, and safe cleaner."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from web.track_filters import normalize_song_identity

AUDIO_EXTENSIONS = {".m4a", ".flac", ".mp3", ".opus", ".ogg", ".wav", ".aiff", ".aac"}
SIDECAR_EXTENSIONS = {".lrc", ".ttml", ".txt"}

AUDIO_MIME_TYPES = {
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".opus": "audio/opus",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
}


def audio_mime_type(path: Path | str) -> str:
    """Return the browser-accurate MIME type for a supported audio file."""
    suffix = Path(path).suffix.lower()
    return AUDIO_MIME_TYPES.get(suffix, "application/octet-stream")


def resolve_library_audio_path(raw_path: str, root_dir: Path | str) -> Path:
    """Resolve a relative library audio path and ensure it stays strictly inside root_dir."""
    raw_str = str(raw_path or "").strip()
    if not raw_str or "\x00" in raw_str:
        raise ValueError("Audio path is required.")
    if raw_str.startswith(("/", "\\")):
        raise ValueError("Audio path must be relative to the music library root.")

    candidate = Path(raw_str)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("Audio path must be a relative path without parent traversal.")

    root = Path(root_dir).resolve()
    try:
        resolved = (root / candidate).resolve(strict=False)
    except OSError as exc:
        raise ValueError(f"Invalid audio path: {exc}") from exc

    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("Audio path escapes the music library root.")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError("Audio file not found.")
    if resolved.suffix.lower() not in AUDIO_EXTENSIONS:
        raise ValueError("Unsupported audio file extension.")
    return resolved

_DUP_FILENAME_RE = re.compile(
    r"(?:\s*\(\d+\)|\s*-\s*copy(?:\s*\(\d+\))?|_dup(?:licate)?|\s+copy)$",
    re.IGNORECASE,
)

_TIER_SCORES = {
    "lossless": 400,
    "atmos": 300,
    "lossy": 100,
    "unknown": 50,
}

_MATCH_PRIORITY = {
    "exact_hash": 3,
    "same_track_id": 2,
    "normalized_metadata": 1,
}


def compute_file_sha256(path: Path) -> str | None:
    """Compute SHA-256 hex digest for a file, returning None on OSError."""
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _durations_compatible(d1: float | None, d2: float | None) -> bool:
    if not d1 or not d2 or d1 <= 0 or d2 <= 0:
        return True
    tolerance = max(5.0, 0.05 * min(d1, d2))
    return abs(d1 - d2) <= tolerance


def score_track_for_keep(track: dict) -> tuple:
    """Return a comparable score tuple where higher means a better copy to keep."""
    tier = str(track.get("quality_tier") or "unknown").lower()
    tier_score = _TIER_SCORES.get(tier, 50)
    codec = str(track.get("codec") or "").upper()
    lossless_bonus = 10 if codec in {"ALAC", "FLAC"} else 0

    bits = int(track.get("bits_per_sample") or 0)
    sample_rate = int(track.get("sample_rate") or 0)
    bitrate = int(track.get("bitrate") or 0)
    size_bytes = int(track.get("size_bytes") or 0)

    metadata_score = 0
    if track.get("track_id"):
        metadata_score += 20
    album = str(track.get("album") or "").strip()
    if album and album.lower() != "unknown album":
        metadata_score += 10
    artist = str(track.get("artist") or "").strip()
    if artist and artist.lower() != "unknown artist":
        metadata_score += 10

    rel_path = str(track.get("rel_path") or track.get("filepath") or "")
    stem = Path(rel_path).stem
    filename_penalty = -50 if _DUP_FILENAME_RE.search(stem) else 0

    return (
        tier_score + lossless_bonus,
        bits,
        sample_rate,
        bitrate,
        metadata_score,
        filename_penalty,
        size_bytes,
        -len(rel_path),
    )


def find_library_duplicates(tracks: list[dict], root_dir: Path | str | None = None) -> dict:
    """Group duplicate tracks in the local library and recommend the best copy to keep."""
    n = len(tracks)
    if n < 2:
        return {
            "groups": [],
            "summary": {
                "group_count": 0,
                "total_duplicate_files": 0,
                "removable_count": 0,
                "reclaimable_bytes": 0,
            },
        }

    root = Path(root_dir).resolve() if root_dir else None
    enriched: list[dict] = []
    for track in tracks:
        item = dict(track)
        if item.get("size_bytes") is None:
            fp = item.get("filepath")
            if fp:
                try:
                    item["size_bytes"] = Path(fp).stat().st_size
                except OSError:
                    item["size_bytes"] = 0
            elif root and item.get("rel_path"):
                try:
                    item["size_bytes"] = (root / item["rel_path"]).stat().st_size
                except OSError:
                    item["size_bytes"] = 0
            else:
                item["size_bytes"] = 0
        enriched.append(item)

    parent = list(range(n))
    group_reasons: dict[int, set[str]] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int, reason: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            group_reasons.setdefault(ra, set()).add(reason)
            return
        parent[rb] = ra
        merged = group_reasons.pop(rb, set())
        group_reasons.setdefault(ra, set()).update(merged)
        group_reasons[ra].add(reason)

    # Pass 1: Exact content hash (SHA-256) for files with matching non-zero sizes.
    by_size: dict[int, list[int]] = {}
    for idx, item in enumerate(enriched):
        sz = int(item.get("size_bytes") or 0)
        if sz > 0:
            by_size.setdefault(sz, []).append(idx)

    for sz, indices in by_size.items():
        if len(indices) < 2:
            continue
        by_hash: dict[str, list[int]] = {}
        for idx in indices:
            fp = enriched[idx].get("filepath")
            if not fp and root and enriched[idx].get("rel_path"):
                fp = str(root / enriched[idx]["rel_path"])
            if not fp:
                continue
            digest = compute_file_sha256(Path(fp))
            if digest:
                enriched[idx]["sha256"] = digest
                by_hash.setdefault(digest, []).append(idx)
        for hash_indices in by_hash.values():
            if len(hash_indices) >= 2:
                first = hash_indices[0]
                for other in hash_indices[1:]:
                    union(first, other, "exact_hash")

    # Pass 2: Same Apple Music track_id.
    by_track_id: dict[str, list[int]] = {}
    for idx, item in enumerate(enriched):
        tid = str(item.get("track_id") or "").strip()
        if tid:
            by_track_id.setdefault(tid, []).append(idx)
    for tid_indices in by_track_id.values():
        if len(tid_indices) >= 2:
            first = tid_indices[0]
            for other in tid_indices[1:]:
                union(first, other, "same_track_id")

    # Pass 3: Same normalized (artist, title) with compatible duration.
    by_song_key: dict[tuple[str, str], list[int]] = {}
    for idx, item in enumerate(enriched):
        key = normalize_song_identity(item.get("artist"), item.get("title"))
        if key:
            by_song_key.setdefault(key, []).append(idx)
    for key_indices in by_song_key.values():
        if len(key_indices) < 2:
            continue
        for i, idx_a in enumerate(key_indices):
            for idx_b in key_indices[i + 1 :]:
                if _durations_compatible(
                    enriched[idx_a].get("duration"),
                    enriched[idx_b].get("duration"),
                ):
                    union(idx_a, idx_b, "normalized_metadata")

    components: dict[int, list[int]] = {}
    for idx in range(n):
        components.setdefault(find(idx), []).append(idx)

    groups: list[dict] = []
    total_duplicate_files = 0
    removable_count = 0
    reclaimable_bytes = 0

    for root_idx, indices in components.items():
        if len(indices) < 2:
            continue
        reasons = sorted(
            group_reasons.get(root_idx, {"normalized_metadata"}),
            key=lambda r: _MATCH_PRIORITY.get(r, 0),
            reverse=True,
        )
        primary_reason = reasons[0]
        ranked_indices = sorted(
            indices,
            key=lambda i: (score_track_for_keep(enriched[i]), enriched[i].get("rel_path") or ""),
            reverse=True,
        )

        group_items: list[dict] = []
        group_reclaimable = 0
        for pos, idx in enumerate(ranked_indices):
            item = dict(enriched[idx])
            is_keep = pos == 0
            item["keep"] = is_keep
            item["recommended_action"] = "keep" if is_keep else "remove"
            if not is_keep:
                group_reclaimable += int(item.get("size_bytes") or 0)
            group_items.append(item)

        best = group_items[0]
        total_duplicate_files += len(group_items)
        removable_count += len(group_items) - 1
        reclaimable_bytes += group_reclaimable
        groups.append(
            {
                "group_id": f"dup-{len(groups) + 1}",
                "title": best.get("title") or "Untitled",
                "artist": best.get("artist") or "Unknown Artist",
                "match_reason": primary_reason,
                "match_reasons": reasons,
                "reclaimable_bytes": group_reclaimable,
                "items": group_items,
            }
        )

    groups.sort(
        key=lambda g: (-int(g["reclaimable_bytes"]), str(g["title"]).lower(), str(g["artist"]).lower())
    )

    return {
        "groups": groups,
        "summary": {
            "group_count": len(groups),
            "total_duplicate_files": total_duplicate_files,
            "removable_count": removable_count,
            "reclaimable_bytes": reclaimable_bytes,
        },
    }


def clean_library_duplicates(paths: list[str], root_dir: Path | str) -> dict:
    """Safely delete confirmed duplicate audio files inside root_dir and clean orphaned sidecars/dirs."""
    root = Path(root_dir).resolve()
    deleted: list[str] = []
    sidecars_deleted: list[str] = []
    dirs_removed: list[str] = []
    errors: list[dict] = []
    freed_bytes = 0

    affected_stems: list[tuple[Path, str]] = []
    affected_dirs: set[Path] = set()
    seen_targets: set[Path] = set()

    for raw_path in paths:
        raw_str = str(raw_path or "").strip()
        if not raw_str:
            errors.append({"path": raw_str, "error": "Empty path."})
            continue
        candidate = Path(raw_str)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            errors.append({"path": raw_str, "error": str(exc)})
            continue

        if resolved == root or not resolved.is_relative_to(root):
            errors.append({"path": raw_str, "error": "Path is outside the music library root."})
            continue
        if not resolved.exists() or not resolved.is_file():
            errors.append({"path": raw_str, "error": "File does not exist."})
            continue
        if resolved.suffix.lower() not in AUDIO_EXTENSIONS:
            errors.append({"path": raw_str, "error": "Refusing to delete non-audio file."})
            continue
        if resolved in seen_targets:
            continue
        seen_targets.add(resolved)

        try:
            size = resolved.stat().st_size
            resolved.unlink()
            freed_bytes += size
            rel = resolved.relative_to(root).as_posix()
            deleted.append(rel)
            affected_stems.append((resolved.parent, resolved.stem))
            affected_dirs.add(resolved.parent)
        except OSError as exc:
            errors.append({"path": raw_str, "error": str(exc)})

    # Clean orphaned companion sidecars when no remaining audio file shares the stem.
    for parent_dir, stem in affected_stems:
        if not parent_dir.exists() or not parent_dir.is_dir():
            continue
        try:
            has_sibling_audio = any(
                entry.is_file()
                and entry.suffix.lower() in AUDIO_EXTENSIONS
                and entry.stem == stem
                for entry in parent_dir.iterdir()
            )
        except OSError:
            continue
        if has_sibling_audio:
            continue
        for ext in SIDECAR_EXTENSIONS:
            sidecar = parent_dir / f"{stem}{ext}"
            try:
                resolved_sidecar = sidecar.resolve(strict=False)
                if (
                    resolved_sidecar.is_relative_to(root)
                    and resolved_sidecar.exists()
                    and resolved_sidecar.is_file()
                ):
                    size = resolved_sidecar.stat().st_size
                    resolved_sidecar.unlink()
                    freed_bytes += size
                    sidecars_deleted.append(resolved_sidecar.relative_to(root).as_posix())
            except OSError:
                continue

    # Remove empty parent directories up to (but never including) root.
    for start_dir in sorted(affected_dirs, key=lambda p: len(p.parts), reverse=True):
        cur = start_dir
        while cur != root and cur.is_relative_to(root):
            try:
                if not cur.exists() or not cur.is_dir():
                    break
                if any(cur.iterdir()):
                    break
                cur.rmdir()
                dirs_removed.append(cur.relative_to(root).as_posix())
                cur = cur.parent
            except OSError:
                break

    return {
        "deleted": deleted,
        "deleted_count": len(deleted),
        "freed_bytes": freed_bytes,
        "sidecars_deleted": sidecars_deleted,
        "dirs_removed": dirs_removed,
        "errors": errors,
    }
