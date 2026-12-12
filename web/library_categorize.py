"""Pure, path-safe library auto-categorization planner and executor."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from .library_duplicates import AUDIO_EXTENSIONS, find_library_duplicates

CATEGORIZE_SCHEMES = {
    "artist_album",
    "genre_artist_album",
    "format_artist_album",
    "artist",
}
CATEGORIZE_SCOPES = {"all", "duplicates"}
CATEGORIZE_SIDECAR_EXTENSIONS = {".lrc", ".ttml"}

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*]+')
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_path_component(value: str | None, fallback: str) -> str:
    """Sanitize a single folder or filename component so it cannot traverse or use illegal chars."""
    text = str(value or "")
    text = _CONTROL_CHARS_RE.sub("", text)
    text = _ILLEGAL_CHARS_RE.sub("_", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" .")
    if not text or text in {".", ".."}:
        return fallback
    return text


def _read_extra_tags(path: Path) -> tuple[str | None, str | None]:
    """Best-effort read of album_artist and genre using mutagen if available."""
    try:
        from mutagen import File
        from mutagen.mp4 import MP4
    except ImportError:
        return None, None

    album_artist: str | None = None
    genre: str | None = None
    suffix = path.suffix.lower()

    if suffix == ".m4a":
        try:
            mp4 = MP4(path)
            album_artist = (mp4.get("aART") or [None])[0]
            genre = (mp4.get("©gen") or [None])[0]
        except Exception:
            pass
    if album_artist is None or genre is None:
        try:
            audio = File(path, easy=True)
            if audio:
                if album_artist is None:
                    album_artist = (audio.get("albumartist") or [None])[0]
                if genre is None:
                    genre = (audio.get("genre") or [None])[0]
        except Exception:
            pass

    return (
        str(album_artist).strip() if album_artist else None,
        str(genre).strip() if genre else None,
    )


def _format_folder_name(track: dict) -> str:
    tier = str(track.get("quality_tier") or "").strip().lower()
    codec = str(track.get("codec") or "").strip()
    codec_lower = codec.lower()

    if tier == "atmos" or "atmos" in codec_lower or "dolby" in codec_lower:
        return "Atmos"
    if "alac" in codec_lower:
        return "ALAC"
    if "flac" in codec_lower:
        return "FLAC"
    if "aac" in codec_lower:
        return "AAC"
    if "mp3" in codec_lower:
        return "MP3"
    if "opus" in codec_lower:
        return "Opus"
    if "vorbis" in codec_lower:
        return "Vorbis"
    if codec:
        return sanitize_path_component(codec, "Other")
    return "Other"


def target_relative_path(track: dict, scheme: str, root_dir: Path | str | None = None) -> tuple[str, str]:
    """Compute (target_rel_path, category_label) for a track under the given scheme."""
    if scheme not in CATEGORIZE_SCHEMES:
        raise ValueError(f"Unsupported categorization scheme: {scheme}")

    rel_path = str(track.get("rel_path") or "").strip()
    if not rel_path:
        raise ValueError("Track is missing rel_path.")

    filename = sanitize_path_component(Path(rel_path).name, "track" + Path(rel_path).suffix.lower())
    raw_album_artist = track.get("album_artist")
    raw_genre = track.get("genre")

    if (raw_album_artist is None or raw_genre is None) and root_dir is not None:
        try:
            candidate = Path(root_dir).resolve() / rel_path
            if candidate.is_file():
                extra_aa, extra_gen = _read_extra_tags(candidate)
                if raw_album_artist is None:
                    raw_album_artist = extra_aa
                if raw_genre is None:
                    raw_genre = extra_gen
        except OSError:
            pass

    artist_raw = raw_album_artist or track.get("artist")
    artist_dir = sanitize_path_component(str(artist_raw) if artist_raw else None, "Unknown Artist")
    album_dir = sanitize_path_component(
        str(track.get("album")) if track.get("album") else None,
        "Unknown Album",
    )
    genre_dir = sanitize_path_component(
        str(raw_genre) if raw_genre else None,
        "Unknown Genre",
    )

    if scheme == "artist_album":
        parts = [artist_dir, album_dir, filename]
        category = f"{artist_dir}/{album_dir}"
    elif scheme == "genre_artist_album":
        parts = [genre_dir, artist_dir, album_dir, filename]
        category = f"{genre_dir}/{artist_dir}/{album_dir}"
    elif scheme == "format_artist_album":
        fmt_dir = _format_folder_name(track)
        parts = [fmt_dir, artist_dir, album_dir, filename]
        category = f"{fmt_dir}/{artist_dir}/{album_dir}"
    else:  # "artist"
        parts = [artist_dir, filename]
        category = artist_dir

    return "/".join(parts), category


def _validate_rel_inside_root(rel_str: str, root: Path) -> Path:
    raw = str(rel_str or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("/", "\\")):
        raise ValueError(f"Path must be relative to music root: {rel_str}")
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"Path escapes music root: {rel_str}")
    resolved = (root / candidate).resolve(strict=False)
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(f"Path resolves outside music root: {rel_str}")
    return resolved


def _filter_tracks_by_scope(tracks: list[dict], scope: str, root: Path) -> list[dict]:
    if scope not in CATEGORIZE_SCOPES:
        raise ValueError(f"Unsupported categorization scope: {scope}")
    if scope == "all":
        return list(tracks)
    dup_result = find_library_duplicates(tracks, root)
    dup_paths = {
        str(item.get("rel_path") or "")
        for grp in dup_result.get("groups", [])
        for item in grp.get("items", [])
        if item.get("rel_path")
    }
    return [t for t in tracks if str(t.get("rel_path") or "") in dup_paths]


def plan_library_categorization(
    tracks: list[dict],
    root_dir: Path | str,
    scheme: str = "artist_album",
    scope: str = "all",
    selected_paths: list[str] | None = None,
) -> dict:
    """Build a non-destructive categorization preview plan for tracks inside root_dir."""
    if scheme not in CATEGORIZE_SCHEMES:
        raise ValueError(f"Unsupported categorization scheme: {scheme}")
    if scope not in CATEGORIZE_SCOPES:
        raise ValueError(f"Unsupported categorization scope: {scope}")

    root = Path(root_dir).resolve()
    scoped_tracks = _filter_tracks_by_scope(tracks, scope, root)
    selected_set = {str(p).strip() for p in selected_paths if str(p).strip()} if selected_paths is not None else None

    provisional: list[dict] = []
    target_counts: dict[Path, int] = {}

    for track in scoped_tracks:
        rel_path = str(track.get("rel_path") or "").strip()
        if not rel_path:
            continue
        if selected_set is not None and rel_path not in selected_set:
            continue

        try:
            src_resolved = _validate_rel_inside_root(rel_path, root)
        except ValueError as exc:
            provisional.append(
                {
                    "from": rel_path,
                    "to": rel_path,
                    "category": "",
                    "status": "conflict",
                    "reason": str(exc),
                    "sidecars": [],
                }
            )
            continue

        if not src_resolved.exists() or not src_resolved.is_file():
            continue
        if src_resolved.suffix.lower() not in AUDIO_EXTENSIONS:
            continue

        dst_rel, category = target_relative_path(track, scheme, root)
        try:
            dst_resolved = _validate_rel_inside_root(dst_rel, root)
        except ValueError as exc:
            provisional.append(
                {
                    "from": rel_path,
                    "to": dst_rel,
                    "category": category,
                    "status": "conflict",
                    "reason": str(exc),
                    "sidecars": [],
                }
            )
            continue

        if src_resolved != dst_resolved:
            target_counts[dst_resolved] = target_counts.get(dst_resolved, 0) + 1

        provisional.append(
            {
                "from": src_resolved.relative_to(root).as_posix(),
                "to": dst_resolved.relative_to(root).as_posix(),
                "category": category,
                "_src": src_resolved,
                "_dst": dst_resolved,
                "sidecars": [],
            }
        )

    # Identify source directories/stems that will be vacated by planned moves.
    moving_sources: set[Path] = set()
    for item in provisional:
        src = item.get("_src")
        dst = item.get("_dst")
        if src is None or dst is None or src == dst:
            continue
        if not dst.exists() and target_counts.get(dst, 0) == 1:
            moving_sources.add(src)

    items: list[dict] = []
    move_count = 0
    unchanged_count = 0
    conflict_count = 0

    for item in provisional:
        src = item.pop("_src", None)
        dst = item.pop("_dst", None)
        if src is None or dst is None:
            conflict_count += 1
            items.append(item)
            continue

        if src == dst:
            item["status"] = "unchanged"
            item["reason"] = "Already in target folder."
            unchanged_count += 1
            items.append(item)
            continue

        if dst.exists():
            item["status"] = "conflict"
            item["reason"] = "Destination file already exists."
            conflict_count += 1
            items.append(item)
            continue

        if target_counts.get(dst, 0) > 1:
            item["status"] = "conflict"
            item["reason"] = "Multiple tracks map to the same destination."
            conflict_count += 1
            items.append(item)
            continue

        # Check companion sidecars (.lrc, .ttml) if no remaining audio file shares the stem.
        sidecars: list[dict] = []
        src_dir = src.parent
        stem = src.stem
        try:
            remaining_sibling_audio = any(
                entry.is_file()
                and entry.suffix.lower() in AUDIO_EXTENSIONS
                and entry.stem == stem
                and entry.resolve(strict=False) not in moving_sources
                for entry in src_dir.iterdir()
            )
        except OSError:
            remaining_sibling_audio = True

        if not remaining_sibling_audio:
            for ext in sorted(CATEGORIZE_SIDECAR_EXTENSIONS):
                sc_src = src_dir / f"{stem}{ext}"
                try:
                    sc_src_res = sc_src.resolve(strict=False)
                    if (
                        sc_src_res.is_relative_to(root)
                        and sc_src_res.exists()
                        and sc_src_res.is_file()
                    ):
                        sc_dst = dst.parent / f"{dst.stem}{ext}"
                        sc_dst_res = sc_dst.resolve(strict=False)
                        if sc_dst_res.is_relative_to(root) and not sc_dst_res.exists():
                            sidecars.append(
                                {
                                    "from": sc_src_res.relative_to(root).as_posix(),
                                    "to": sc_dst_res.relative_to(root).as_posix(),
                                }
                            )
                except OSError:
                    continue

        item["status"] = "move"
        item["sidecars"] = sidecars
        move_count += 1
        items.append(item)

    return {
        "scheme": scheme,
        "scope": scope,
        "items": items,
        "summary": {
            "total": len(items),
            "move_count": move_count,
            "unchanged_count": unchanged_count,
            "conflict_count": conflict_count,
        },
    }


def apply_library_categorization(
    tracks: list[dict],
    root_dir: Path | str,
    scheme: str = "artist_album",
    scope: str = "all",
    paths: list[str] | None = None,
) -> dict:
    """Execute safe non-overwriting categorization moves, move sidecars, and clean empty dirs."""
    root = Path(root_dir).resolve()
    plan = plan_library_categorization(
        tracks,
        root,
        scheme=scheme,
        scope=scope,
        selected_paths=paths,
    )

    moved: list[dict] = []
    sidecars_moved: list[dict] = []
    skipped_unchanged = 0
    skipped_conflict = 0
    errors: list[dict] = []
    affected_dirs: set[Path] = set()

    for item in plan["items"]:
        status = item["status"]
        if status == "unchanged":
            skipped_unchanged += 1
            continue
        if status == "conflict":
            skipped_conflict += 1
            continue

        try:
            src = _validate_rel_inside_root(item["from"], root)
            dst = _validate_rel_inside_root(item["to"], root)
        except ValueError as exc:
            errors.append({"from": item["from"], "to": item["to"], "error": str(exc)})
            continue

        if not src.exists() or not src.is_file():
            errors.append({"from": item["from"], "to": item["to"], "error": "Source file missing."})
            continue
        if dst.exists():
            skipped_conflict += 1
            continue

        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append({"from": item["from"], "to": item["to"], "category": item["category"]})
            affected_dirs.add(src.parent)
        except OSError as exc:
            errors.append({"from": item["from"], "to": item["to"], "error": str(exc)})
            continue

        # Move companion sidecars if no remaining audio file shares the stem in src.parent.
        try:
            has_sibling_audio = any(
                entry.is_file()
                and entry.suffix.lower() in AUDIO_EXTENSIONS
                and entry.stem == src.stem
                for entry in src.parent.iterdir()
            )
        except OSError:
            has_sibling_audio = True

        if not has_sibling_audio:
            for sc in item.get("sidecars") or []:
                try:
                    sc_src = _validate_rel_inside_root(sc["from"], root)
                    sc_dst = _validate_rel_inside_root(sc["to"], root)
                    if sc_src.exists() and sc_src.is_file() and not sc_dst.exists():
                        sc_dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(sc_src), str(sc_dst))
                        sidecars_moved.append({"from": sc["from"], "to": sc["to"]})
                except (OSError, ValueError):
                    continue

    # Clean up empty source directories without ever removing root.
    dirs_removed: list[str] = []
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
        "scheme": scheme,
        "scope": scope,
        "moved": moved,
        "moved_count": len(moved),
        "unchanged_count": skipped_unchanged,
        "conflict_count": skipped_conflict,
        "skipped_count": skipped_unchanged + skipped_conflict,
        "sidecars_moved": sidecars_moved,
        "dirs_removed": dirs_removed,
        "errors": errors,
    }
