"""Single-user browser service for apmyx."""

from __future__ import annotations

import hmac
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import Body, Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from backend.router.common import BackendError
from backend.shared.lyric_sources import catalog_ttml, wrapper_ttml
from backend.shared.lyrics import extras_for, render_lyrics
from backend.shared.quality import (
    AUTO_DOWNGRADE_QUALITY_KEY,
    apply_quality_to_settings,
    is_codec_unavailable_error,
    next_fallback_quality,
    normalize_quality,
)
from src.core.bridge_client import request_for, run_request

from . import apple
from .library_categorize import (
    CATEGORIZE_SCHEMES,
    CATEGORIZE_SCOPES,
    apply_library_categorization,
    plan_library_categorization,
)
from .library_duplicates import (
    audio_mime_type,
    clean_library_duplicates,
    find_library_duplicates,
    resolve_library_audio_path,
)
from .track_filters import (
    PREVENT_DUPLICATE_SONGS_KEY,
    REFUSE_INSTRUMENTAL_KEY,
    REFUSE_TV_VERSION_KEY,
    canonical_song_url,
    evaluate_track,
    evaluate_tracks_for_download,
    extract_track_id,
    filter_flags_from_settings,
)
from .wrapper_auth import WrapperAuthManager
from .service import (
    WebService,
    check_music_dir,
    data_dir,
    default_settings,
    load_settings,
    music_dir,
    parse_hhmm,
    save_settings,
    validate_output_settings,
    validate_timezone,
    validate_webhook_url,
)


security = HTTPBasic(auto_error=False)
app = FastAPI(title="apmyx", docs_url=None, redoc_url=None)
service = WebService()
wrapper_auth = WrapperAuthManager()


def require_login(credentials: HTTPBasicCredentials | None = Depends(security)):
    username = os.environ.get("APMYX_WEB_USER")
    password = os.environ.get("APMYX_WEB_PASSWORD")
    if not username or not password:
        raise HTTPException(
            status_code=503,
            detail="Set APMYX_WEB_USER and APMYX_WEB_PASSWORD before starting the service.",
        )
    if (
        credentials is None
        or not hmac.compare_digest(credentials.username, username)
        or not hmac.compare_digest(credentials.password, password)
    ):
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="apmyx"'},
        )


def current_settings():
    return load_settings()


def require_music_mount():
    try:
        check_music_dir()
    except OSError as exc:
        raise HTTPException(503, str(exc)) from exc


class SearchRequest(BaseModel):
    term: str = Field(min_length=1, max_length=200)
    storefront: str = Field(default="us", min_length=2, max_length=2)
    offset: int = Field(default=0, ge=0, le=500)


class MediaRequest(BaseModel):
    url: str
    settings: dict | None = None


class DownloadRequest(MediaRequest):
    quality: str | None = None
    profile_id: str | None = None
    storefront: str | None = None
    track_ids: list[str] | None = None
    title: str | None = None
    artist: str | None = None
    artwork_url: str | None = None
    force: bool = False


class DownloadBatchItem(BaseModel):
    url: str
    title: str | None = None
    artist: str | None = None
    artwork_url: str | None = None
    type: str | None = None


class BatchDownloadRequest(BaseModel):
    items: list[DownloadBatchItem] = Field(..., min_length=1, max_length=500)
    quality: str | None = None
    profile_id: str | None = None
    storefront: str | None = None
    force: bool = False


class WatchBatchItem(BaseModel):
    url: str
    name: str | None = None
    kind: str = "catalog"


class BatchWatchRequest(BaseModel):
    items: list[WatchBatchItem] = Field(..., min_length=1, max_length=200)
    interval_seconds: int = Field(default=900, ge=60, le=86400)
    quality: str | None = None
    profile_id: str | None = None


class LibraryDuplicatesCleanRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1, max_length=5000)


class LibraryCategorizePreviewRequest(BaseModel):
    scheme: str = Field(default="artist_album")
    scope: str = Field(default="all")
    rebuild: bool = Field(default=False)


class LibraryCategorizeApplyRequest(BaseModel):
    scheme: str = Field(default="artist_album")
    scope: str = Field(default="all")
    paths: list[str] | None = Field(default=None, max_length=5000)


class ProfileCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    settings: dict = Field(default_factory=dict)


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    settings: dict | None = None


class BatchPasteRequest(BaseModel):
    urls_text: str = Field(..., min_length=1, max_length=50000)
    quality: str | None = None
    profile_id: str | None = None
    storefront: str | None = None


class BackfillRequest(BaseModel):
    dry_run: bool = False


SECRET_SETTING_KEYS = ("applemusicdecrypt-api-key", "media-user-token")
FOLDER_SETTING_KEYS = (
    "alac-save-folder",
    "aac-save-folder",
    "atmos-save-folder",
    "mv-save-folder",
    "output-dir",
)
MAX_DIRECT_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
MAX_DIRECT_DOWNLOAD_FILES = 200


def _validate_media_url(url: str) -> str:
    try:
        apple.validate_music_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return str(url).strip()


def _redact_settings(settings: dict | None) -> dict | None:
    if not isinstance(settings, dict):
        return settings
    for secret in SECRET_SETTING_KEYS:
        if settings.get(secret):
            settings[secret] = "[configured]"
    return settings


def _redact_watch(watch: dict | None) -> dict | None:
    if isinstance(watch, dict):
        _redact_settings(watch.get("settings"))
    return watch


def _redact_profile(profile: dict | None) -> dict | None:
    if isinstance(profile, dict):
        _redact_settings(profile.get("settings"))
    return profile


def _resolve_profile_settings(
    base_settings: dict,
    profile_id: str | None = None,
    override_settings: dict | None = None,
    explicit_quality: str | None = None,
    validate_paths: bool = True,
) -> tuple[dict, str, dict | None]:
    resolved = dict(base_settings)
    profile = None
    if profile_id:
        profile = service.store.get_profile(profile_id)
        if not profile:
            raise HTTPException(404, "Profile not found.")
        for key, value in (profile.get("settings") or {}).items():
            if value is not None:
                resolved[key] = value
        resolved["profile-id"] = profile["id"]
        resolved["profile-name"] = profile["name"]
    if override_settings:
        for key, value in override_settings.items():
            if value is not None:
                resolved[key] = value
    quality = (
        explicit_quality
        or (profile["settings"].get("watch-quality") if profile else None)
        or (profile["settings"].get("quality") if profile else None)
        or "ALAC"
    )
    if validate_paths:
        resolved = validate_output_settings(resolved)
    return resolved, quality, profile


def _settings_reference_folder(settings: dict | None, target: Path) -> str | None:
    if not isinstance(settings, dict):
        return None
    for key in FOLDER_SETTING_KEYS:
        raw = settings.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            configured = Path(raw).expanduser().resolve()
        except (OSError, ValueError):
            continue
        if configured.is_relative_to(target):
            return key
    return None


def _find_folder_rename_conflict(target: Path) -> str | None:
    if key := _settings_reference_folder(current_settings(), target):
        return f"Cannot rename folder because it is used by current settings ({key}). Update your output folder settings first."
    for watch in service.store.list_watches():
        if _settings_reference_folder(watch.get("settings"), target):
            label = watch.get("name") or watch.get("id")
            return f"Cannot rename folder because it is referenced by watch '{label}'."
    for job in service.store.list_jobs(limit=1000):
        if job.get("state") in {"pending", "running"}:
            request = job.get("request") or {}
            if _settings_reference_folder(request.get("settings"), target):
                return "Cannot rename folder while a pending or running job targets it."
    return None


class WatchRequest(BaseModel):
    url: str = ""
    kind: str = "catalog"
    interval_seconds: int = Field(default=900, ge=60, le=86400)
    quality: str | None = None
    profile_id: str | None = None


class WatchControl(BaseModel):
    enabled: bool | None = None
    backfill: bool = False


class SettingsRequest(BaseModel):
    settings: dict


class LyricsRequest(BaseModel):
    track_id: str | None = Field(default=None, pattern=r"^[0-9]+$")
    filepath: str
    format: str = "lrc"


class BatchLyricsRequest(BaseModel):
    tracks: list[LyricsRequest] = Field(min_length=1, max_length=50)


class ArtworkRequest(BaseModel):
    item_id: str
    artwork_url: str


@app.on_event("startup")
def startup():
    data_dir().mkdir(parents=True, exist_ok=True)
    if os.environ.get("APMYX_REQUIRE_MOUNT") == "1":
        check_music_dir()
    service.start()
    if os.environ.get("APMYX_AUTOSTART_WRAPPER") == "1":
        wrapper_auth.ensure_started()


@app.on_event("shutdown")
def shutdown():
    service.stop()


app.mount("/static", StaticFiles(directory=Path(__file__).with_name("static")), name="static")


@app.get("/", dependencies=[Depends(require_login)])
def home():
    from fastapi.responses import FileResponse

    return FileResponse(Path(__file__).with_name("static") / "index.html")


@app.get("/api/health", dependencies=[Depends(require_login)])
def health():
    root = music_dir()
    return {
        "ok": True,
        "music_mount": str(root),
        "music_mount_available": root.is_dir() and os.access(root, os.W_OK),
        "pending_jobs": service.store.pending_count(),
        **service.health_status(),
    }


@app.post("/api/search", dependencies=[Depends(require_login)])
def search(body: SearchRequest):
    storefront = body.storefront.lower()
    if not storefront.isascii() or not storefront.isalpha():
        raise HTTPException(422, "Storefront must be a two-letter code.")
    try:
        return apple.search(body.term.strip(), storefront, offset=body.offset)
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/discover/suggestions", dependencies=[Depends(require_login)])
def discover_suggestions(storefront: str = "us"):
    clean_storefront = storefront.strip().lower()
    if not re.fullmatch(r"[a-z]{2}", clean_storefront):
        raise HTTPException(422, "Storefront must be a two-letter code.")
    try:
        return apple.suggestions(clean_storefront)
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/artists/{artist_id}", dependencies=[Depends(require_login)])
def artist(artist_id: str, storefront: str = "us"):
    if not artist_id.isdigit():
        raise HTTPException(422, "Invalid Apple Music artist ID.")
    try:
        return {"releases": apple.artist_discography(artist_id, storefront)}
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/videos/{video_id}/preview", dependencies=[Depends(require_login)])
def video_preview(video_id: str, storefront: str = "us"):
    from src.core.parsers.catalog import parse_api_item

    if not re.fullmatch(r"[0-9]+", video_id) or not re.fullmatch(r"[a-z]{2}", storefront):
        raise HTTPException(422, "Invalid music video ID or storefront.")
    try:
        body = apple._catalog_get(f"music-videos/{video_id}", storefront)
    except Exception as exc:
        raise HTTPException(502, "Could not load the Apple Music video preview.") from exc
    item = parse_api_item((body.get("data") or [None])[0])
    if not item or not item.get("previewUrl"):
        raise HTTPException(404, "Apple Music did not provide a video preview.")
    if urlsplit(item["previewUrl"]).scheme != "https":
        raise HTTPException(502, "Apple Music returned an invalid preview URL.")
    return item

def _annotate_probe_result(result: dict, settings: dict) -> dict:
    """Attach duplicate/instrumental/TV-version classification flags to probed tracks."""
    if not isinstance(result, dict):
        return result
    tracks = result.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        return result
    flags = filter_flags_from_settings(settings, default=True)
    known = service.store.get_known_song_index(include_pending=True)
    for entry in tracks:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("trackData") if isinstance(entry.get("trackData"), dict) else entry
        ev = evaluate_track(
            raw,
            known_track_ids=known["track_ids"],
            known_urls=known["urls"],
            known_song_keys=known["song_keys"],
            flags=flags,
        )
        entry["filter_flags"] = {
            "is_duplicate": ev["is_duplicate"],
            "duplicate_reason": ev["duplicate_reason"],
            "is_instrumental": ev["is_instrumental"],
            "is_tv_version": ev["is_tv_version"],
            "refuse_reasons": ev["refuse_reasons"],
            "auto_uncheck": bool(ev["refuse_reasons"]),
        }
    result["filter_settings"] = flags
    return result


def _prepare_filtered_download(
    *,
    url: str,
    settings: dict,
    track_ids: list[str] | None = None,
    title: str | None = None,
    artist: str | None = None,
    force: bool = False,
    known_index: dict | None = None,
) -> dict:
    """Apply duplicate & version filtering to a download target.

    Returns a dict with:
      - allowed: bool
      - track_ids: list[str] | None
      - skipped_duplicates: list[dict]
      - skipped_filtered: list[dict]
    """
    if force:
        return {
            "allowed": True,
            "track_ids": track_ids,
            "skipped_duplicates": [],
            "skipped_filtered": [],
        }

    flags = filter_flags_from_settings(settings, default=True)
    if not any(flags.values()):
        return {
            "allowed": True,
            "track_ids": track_ids,
            "skipped_duplicates": [],
            "skipped_filtered": [],
        }

    known = known_index or service.store.get_known_song_index(include_pending=True)
    parts = urlsplit(url)
    is_collection = ("/album/" in parts.path or "/playlist/" in parts.path) and "i=" not in parts.query

    # Expand album/playlist tracks when track_ids were not explicitly chosen
    if is_collection and track_ids is None:
        try:
            storefront = settings.get("storefront", "us")
            _, expanded_tracks = apple._snapshot_public(url, storefront)
        except Exception:
            expanded_tracks = None
        if expanded_tracks:
            eval_res = evaluate_tracks_for_download(
                expanded_tracks,
                known_track_ids=known["track_ids"],
                known_urls=known["urls"],
                known_song_keys=known["song_keys"],
                settings=settings,
                default_enabled=True,
            )
            allowed_ids = [str(t["id"]) for t in eval_res["allowed"] if t.get("id")]
            if not allowed_ids:
                return {
                    "allowed": False,
                    "track_ids": [],
                    "skipped_duplicates": eval_res["skipped_duplicates"],
                    "skipped_filtered": eval_res["skipped_filtered"],
                }
            # Update known index in-place for batch callers
            if flags["prevent_duplicate_songs"]:
                for t in eval_res["allowed"]:
                    if t.get("id"):
                        known["track_ids"].add(str(t["id"]))
                    t_url = canonical_song_url(t.get("url"))
                    if t_url:
                        known["urls"].add(t_url)
            return {
                "allowed": True,
                "track_ids": allowed_ids,
                "skipped_duplicates": eval_res["skipped_duplicates"],
                "skipped_filtered": eval_res["skipped_filtered"],
            }

    # Single song or explicit track_ids
    synthetic_tracks: list[dict] = []
    if track_ids:
        for tid in track_ids:
            synthetic_tracks.append(
                {
                    "id": str(tid),
                    "url": url if len(track_ids) == 1 else None,
                    "name": title if len(track_ids) == 1 else "",
                    "artist": artist if len(track_ids) == 1 else "",
                }
            )
    else:
        synthetic_tracks.append(
            {
                "id": extract_track_id(url),
                "url": url,
                "name": title or "",
                "artist": artist or "",
            }
        )

    eval_res = evaluate_tracks_for_download(
        synthetic_tracks,
        known_track_ids=known["track_ids"],
        known_urls=known["urls"],
        known_song_keys=known["song_keys"],
        settings=settings,
        default_enabled=True,
    )
    if not eval_res["allowed"]:
        return {
            "allowed": False,
            "track_ids": [],
            "skipped_duplicates": eval_res["skipped_duplicates"],
            "skipped_filtered": eval_res["skipped_filtered"],
        }
    if flags["prevent_duplicate_songs"]:
        for t in eval_res["allowed"]:
            if t.get("id"):
                known["track_ids"].add(str(t["id"]))
            t_url = canonical_song_url(t.get("url"))
            if t_url:
                known["urls"].add(t_url)
    allowed_ids = [str(t["id"]) for t in eval_res["allowed"] if t.get("id")] if track_ids is not None else track_ids
    return {
        "allowed": True,
        "track_ids": allowed_ids,
        "skipped_duplicates": eval_res["skipped_duplicates"],
        "skipped_filtered": eval_res["skipped_filtered"],
    }


@app.post("/api/probe", dependencies=[Depends(require_login)])
def probe(body: MediaRequest):
    try:
        apple.validate_music_url(body.url)
        settings = body.settings or current_settings()
        result = run_request(request_for("probe", body.url, settings))
        return _annotate_probe_result(result, settings)
    except (ValueError, BackendError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/probe/stream", dependencies=[Depends(require_login)])
def probe_stream(body: MediaRequest):
    import json
    import queue
    import threading
    from fastapi.responses import StreamingResponse

    try:
        apple.validate_music_url(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    settings = body.settings or current_settings()
    events: queue.Queue = queue.Queue()

    def worker():
        try:
            events.put({"event": "status", "message": "Connecting to Apple Music & wrapper…"})

            def on_event(ev):
                kind = ev.get("event")
                if kind in {"progress", "log", "metadata"}:
                    events.put(ev)

            result = run_request(request_for("probe", body.url, settings), callback=on_event)
            events.put({"event": "result", "data": _annotate_probe_result(result, settings)})
        except Exception as exc:
            events.put({"event": "error", "message": str(exc)})
        finally:
            events.put(None)

    threading.Thread(target=worker, daemon=True).start()

    def generate():
        while True:
            item = events.get()
            if item is None:
                break
            yield json.dumps(item) + "\n"

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@app.post("/api/download", dependencies=[Depends(require_login)])
@app.post("/api/downloads", dependencies=[Depends(require_login)])
def download(body: DownloadRequest):
    require_music_mount()
    try:
        apple.validate_music_url(body.url)
        settings, quality, profile = _resolve_profile_settings(
            current_settings(),
            profile_id=body.profile_id,
            override_settings=body.settings,
            explicit_quality=body.quality,
            validate_paths=True,
        )
        if body.storefront:
            sf = body.storefront.strip().lower()
            if len(sf) == 2 and sf.isascii() and sf.isalpha():
                settings["storefront"] = sf
        filtered = _prepare_filtered_download(
            url=body.url,
            settings=settings,
            track_ids=body.track_ids,
            title=body.title,
            artist=body.artist,
            force=body.force,
        )
        if not filtered["allowed"]:
            return {
                "id": None,
                "state": "skipped",
                "skipped_duplicates": filtered["skipped_duplicates"],
                "skipped_filtered": filtered["skipped_filtered"],
            }
        effective_track_ids = filtered["track_ids"]
        request = request_for(
            "download",
            body.url,
            settings,
            quality=quality,
            **({"track_ids": effective_track_ids} if effective_track_ids is not None else {}),
        )
        if profile:
            request["profile_id"] = profile["id"]
            request["profile_name"] = profile["name"]
        if body.title:
            request["title"] = body.title
        if body.artist:
            request["artist"] = body.artist
        if body.artwork_url:
            request["artwork_url"] = body.artwork_url
        job_id = service.store.enqueue(request)
        service.wake()
        return {
            "id": job_id,
            "state": "pending",
            "skipped_duplicates": filtered["skipped_duplicates"],
            "skipped_filtered": filtered["skipped_filtered"],
        }
    except (ValueError, BackendError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/downloads/batch", dependencies=[Depends(require_login)])
def batch_downloads(body: BatchDownloadRequest):
    require_music_mount()
    try:
        resolved_settings, quality, profile = _resolve_profile_settings(
            current_settings(),
            profile_id=body.profile_id,
            explicit_quality=body.quality,
            validate_paths=True,
        )
        if body.storefront:
            sf = body.storefront.strip().lower()
            if len(sf) != 2 or not sf.isascii() or not sf.isalpha():
                raise HTTPException(422, "Storefront must be a two-letter code.")
            resolved_settings["storefront"] = sf
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    known_index = service.store.get_known_song_index(include_pending=True)
    seen_in_batch: set[str] = set()
    queued = []
    skipped_duplicates = []
    skipped_filtered = []
    invalid = []

    for item in body.items:
        raw_url = (item.url or "").strip()
        if not raw_url:
            invalid.append({"url": raw_url, "error": "Empty URL"})
            continue
        norm = canonical_song_url(raw_url)
        if norm in seen_in_batch:
            skipped_duplicates.append({"url": raw_url, "name": item.title or raw_url, "reason": "batch_duplicate"})
            continue
        seen_in_batch.add(norm)
        try:
            url = _validate_media_url(raw_url)
        except HTTPException as exc:
            invalid.append({"url": raw_url, "error": exc.detail})
            continue
        if service.store.has_active_job(url, quality=quality, profile_id=body.profile_id):
            skipped_duplicates.append({"url": url, "name": item.title or url, "reason": "active_job"})
            continue

        job_settings = dict(resolved_settings)
        filtered = _prepare_filtered_download(
            url=url,
            settings=job_settings,
            title=item.title,
            artist=item.artist,
            force=body.force,
            known_index=known_index,
        )
        skipped_duplicates.extend(filtered["skipped_duplicates"])
        skipped_filtered.extend(filtered["skipped_filtered"])
        if not filtered["allowed"]:
            continue

        effective_track_ids = filtered["track_ids"]
        request = request_for(
            "download",
            url,
            job_settings,
            quality=quality,
            **({"track_ids": effective_track_ids} if effective_track_ids is not None else {}),
        )
        if profile:
            request["profile_id"] = profile["id"]
            request["profile_name"] = profile["name"]
        if item.title:
            request["title"] = item.title
        if item.artist:
            request["artist"] = item.artist
        if item.artwork_url:
            request["artwork_url"] = item.artwork_url
        job_id = service.store.enqueue(request)
        queued.append({"id": job_id, "url": url, "title": item.title, "state": "pending"})

    if queued:
        service.wake()
    return {
        "queued": queued,
        "skipped_duplicates": skipped_duplicates,
        "skipped_filtered": skipped_filtered,
        "invalid": invalid,
    }


class BatchJobsRequest(BaseModel):
    job_ids: list[str] = Field(..., min_length=1, max_length=5000)


def _default_max_attempts() -> int:
    raw = current_settings().get("queue-max-attempts", 3)
    try:
        return max(1, int(raw or 3))
    except (TypeError, ValueError):
        return 3


def _enrich_job(record: dict, default_max: int | None = None, compact: bool = False) -> dict:
    if default_max is None:
        default_max = _default_max_attempts()
    request = record.get("request")
    if not isinstance(request, dict):
        request = {}
        record["request"] = request
    job_settings = request.get("settings")
    if not isinstance(job_settings, dict):
        job_settings = {}
    try:
        max_attempts = max(1, int(job_settings.get("queue-max-attempts") or default_max))
    except (TypeError, ValueError):
        max_attempts = default_max
    record["progress"] = service.job_progress(record["id"])
    record["max_attempts"] = max_attempts
    record["next_run_at"] = record.get("available_at") if record.get("state") == "pending" else None
    record.setdefault("requested_quality", request.get("quality"))
    record.setdefault("actual_quality", None)
    record.setdefault("downgraded_from", None)
    if compact:
        compact_req = {
            k: request[k]
            for k in (
                "url",
                "title",
                "name",
                "artist",
                "album",
                "artwork_url",
                "quality",
                "operation",
                "profile_id",
                "profile_name",
            )
            if k in request
        }
        record["request"] = compact_req
        err_details = record.get("error_details")
        if isinstance(err_details, dict):
            has_details = bool(err_details.get("details") or err_details.get("raw_message"))
            record["error_details"] = {
                k: err_details[k]
                for k in ("message", "code", "type", "stage", "retryable", "attempt", "timestamp")
                if k in err_details
            }
            if has_details:
                record["error_details"]["has_details"] = True
        record["_compact"] = True
    else:
        _redact_settings(request.get("settings"))
    return record


@app.get("/api/jobs", dependencies=[Depends(require_login)])
def jobs(
    limit: int = 0,
    offset: int = 0,
    tab: str | None = None,
    q: str | None = None,
    compact: bool = False,
):
    default_max = _default_max_attempts()
    if tab is None and q is None and offset == 0 and not compact:
        records = [_enrich_job(record, default_max) for record in service.store.list_jobs(limit=limit)]
        return {"jobs": records, "total": len(records)}
    res = service.store.query_jobs(limit=limit, offset=offset, tab=tab or "all", query=q)
    counts = res["counts"]
    return {
        "jobs": [_enrich_job(r, default_max, compact=compact) for r in res["jobs"]],
        "error_jobs": [_enrich_job(r, default_max, compact=compact) for r in res["error_jobs"]],
        "total": res["total"],
        "main_total": res["main_total"],
        "error_total": res["error_total"],
        "counts": counts,
        "active_count": counts["downloading"] + counts["queued"] + counts["waiting"],
        "complete_count": counts["complete"],
        "queue_status": service.health_status(),
    }


@app.get("/api/jobs/ids", dependencies=[Depends(require_login)])
def job_ids(tab: str = "all", q: str | None = None):
    pairs = service.store.list_job_ids(tab=tab, query=q)
    return {
        "ids": [jid for jid, _ in pairs],
        "states": {jid: state for jid, state in pairs},
    }


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_login)])
def get_job(job_id: str):
    job = service.store.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return _enrich_job(job)


@app.post("/api/jobs/batch-paste", dependencies=[Depends(require_login)])
def batch_paste_jobs(body: BatchPasteRequest):
    require_music_mount()
    try:
        resolved_settings, quality, profile = _resolve_profile_settings(
            current_settings(),
            profile_id=body.profile_id,
            explicit_quality=body.quality,
            validate_paths=True,
        )
        if body.storefront:
            sf = body.storefront.strip().lower()
            if len(sf) != 2 or not sf.isascii() or not sf.isalpha():
                raise HTTPException(422, "Storefront must be a two-letter code.")
            resolved_settings["storefront"] = sf
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    known_index = service.store.get_known_song_index(include_pending=True)
    seen_in_batch: set[str] = set()
    queued = []
    invalid = []
    duplicate_skipped = []
    filtered_skipped = []

    for raw_line in body.urls_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line in seen_in_batch:
            duplicate_skipped.append(line)
            continue
        seen_in_batch.add(line)
        try:
            url = _validate_media_url(line)
        except HTTPException as exc:
            invalid.append({"url": line, "error": exc.detail})
            continue
        if service.store.has_active_job(url, quality=quality, profile_id=body.profile_id):
            duplicate_skipped.append(url)
            continue
        job_settings = dict(resolved_settings)
        filtered = _prepare_filtered_download(
            url=url,
            settings=job_settings,
            known_index=known_index,
        )
        if not filtered["allowed"]:
            if filtered["skipped_duplicates"]:
                duplicate_skipped.append(url)
            else:
                filtered_skipped.extend(filtered["skipped_filtered"])
            continue
        effective_track_ids = filtered["track_ids"]
        request = request_for(
            "download",
            url,
            job_settings,
            quality=quality,
            **({"track_ids": effective_track_ids} if effective_track_ids is not None else {}),
        )
        if profile:
            request["profile_id"] = profile["id"]
            request["profile_name"] = profile["name"]
        job_id = service.store.enqueue(request)
        queued.append({"id": job_id, "url": url, "state": "pending"})

    if queued:
        service.wake()
    return {
        "queued": queued,
        "invalid": invalid,
        "duplicate_skipped": duplicate_skipped,
        "filtered_skipped": filtered_skipped,
    }


@app.post("/api/jobs/batch-retry", dependencies=[Depends(require_login)])
def batch_retry_jobs(body: BatchJobsRequest):
    unique_ids = list(dict.fromkeys(body.job_ids))
    retried = service.store.retry_jobs(unique_ids)
    retried_set = set(retried)
    skipped = [job_id for job_id in unique_ids if job_id not in retried_set]
    if retried:
        service.wake()
    default_max = _default_max_attempts()
    jobs_by_id = {job["id"]: job for job in service.store.get_jobs_by_ids(unique_ids)}
    updated_jobs = [
        _enrich_job(jobs_by_id[job_id], default_max)
        for job_id in unique_ids
        if job_id in jobs_by_id
    ]
    return {
        "updated": len(retried),
        "retried": retried,
        "skipped": skipped,
        "jobs": updated_jobs,
    }


@app.post("/api/jobs/batch-cancel", dependencies=[Depends(require_login)])
def batch_cancel_jobs(body: BatchJobsRequest):
    unique_ids = list(dict.fromkeys(body.job_ids))
    cancelled = []
    skipped = []
    for job_id in unique_ids:
        if service.cancel(job_id):
            cancelled.append(job_id)
        else:
            skipped.append(job_id)
    default_max = _default_max_attempts()
    jobs_by_id = {job["id"]: job for job in service.store.get_jobs_by_ids(unique_ids)}
    updated_jobs = [
        _enrich_job(jobs_by_id[job_id], default_max)
        for job_id in unique_ids
        if job_id in jobs_by_id
    ]
    return {
        "updated": len(cancelled),
        "cancelled": cancelled,
        "skipped": skipped,
        "jobs": updated_jobs,
    }


@app.post("/api/jobs/batch-delete", dependencies=[Depends(require_login)])
def batch_delete_jobs(body: BatchJobsRequest):
    unique_ids = list(dict.fromkeys(body.job_ids))
    deleted = service.store.delete_jobs(unique_ids)
    deleted_set = set(deleted)
    skipped = [job_id for job_id in unique_ids if job_id not in deleted_set]
    return {
        "updated": len(deleted),
        "deleted": deleted,
        "skipped": skipped,
    }


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_login)])
def cancel_job(job_id: str):
    if not service.cancel(job_id):
        raise HTTPException(404, "Job is not active.")
    return {"id": job_id, "state": "cancelled"}


@app.post("/api/jobs/{job_id}/retry", dependencies=[Depends(require_login)])
def retry_job(job_id: str):
    if not service.store.retry_job(job_id):
        raise HTTPException(409, "Job is not in a retryable state.")
    service.wake()
    return {"id": job_id, "state": "pending"}


@app.get("/api/profiles", dependencies=[Depends(require_login)])
def list_profiles():
    return {"profiles": [_redact_profile(profile) for profile in service.store.list_profiles()]}


@app.post("/api/profiles", dependencies=[Depends(require_login)])
def create_profile(body: ProfileCreateRequest):
    if not isinstance(body.settings, dict):
        raise HTTPException(422, "Profile settings must be an object.")
    try:
        validate_output_settings({**current_settings(), **body.settings})
        profile = service.store.create_profile(body.name, body.settings)
        return {"profile": _redact_profile(profile)}
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "A profile with this name already exists.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.patch("/api/profiles/{profile_id}", dependencies=[Depends(require_login)])
def update_profile(profile_id: str, body: ProfileUpdateRequest):
    if body.settings is not None:
        if not isinstance(body.settings, dict):
            raise HTTPException(422, "Profile settings must be an object.")
        try:
            validate_output_settings({**current_settings(), **body.settings})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    try:
        updated = service.store.update_profile(profile_id, name=body.name, settings=body.settings)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "A profile with this name already exists.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Profile not found.")
    return {"profile": _redact_profile(updated)}


@app.delete("/api/profiles/{profile_id}", dependencies=[Depends(require_login)])
def delete_profile(profile_id: str):
    if not service.store.delete_profile(profile_id):
        raise HTTPException(404, "Profile not found.")
    return {"deleted": profile_id}


@app.get("/api/watches", dependencies=[Depends(require_login)])
def watches():
    return {"watches": [_redact_watch(watch) for watch in service.store.list_watches()]}


@app.post("/api/watches", dependencies=[Depends(require_login)])
def create_watch(body: WatchRequest):
    require_music_mount()
    if body.kind not in {"catalog", "library", "favorites"}:
        raise HTTPException(400, "Invalid watch source.")
    try:
        settings, quality, profile = _resolve_profile_settings(
            current_settings(),
            profile_id=body.profile_id,
            explicit_quality=body.quality,
            validate_paths=True,
        )
        url = body.url
        if body.kind == "favorites":
            favorite = apple.favorite_songs_availability(settings)
            if not favorite["available"]:
                raise ValueError(favorite["message"])
            url = favorite["url"]
        parts = apple.validate_music_url(url)
        if "/playlist/" not in parts.path and "/album/" not in parts.path:
            raise ValueError("Paste an Apple Music playlist or album link.")
        settings["watch-quality"] = quality
        if body.kind == "library" and settings.get("wrapper") != "wrapper-v2":
            raise ValueError("Authenticated library watches currently require Wrapper v2.")
        name = "Apple Music playlist"
        watch_id = service.store.create_watch(
            url,
            body.kind,
            name,
            body.interval_seconds,
            settings,
            profile_id=profile["id"] if profile else None,
        )
        service.wake()
        return {"id": watch_id, "state": "baseline_pending"}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/watches/batch", dependencies=[Depends(require_login)])
def batch_create_watches(body: BatchWatchRequest):
    require_music_mount()
    try:
        settings, quality, profile = _resolve_profile_settings(
            current_settings(),
            profile_id=body.profile_id,
            explicit_quality=body.quality,
            validate_paths=True,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    settings["watch-quality"] = quality
    existing_watches = service.store.list_watches()
    existing_urls = {canonical_song_url(w.get("url")) for w in existing_watches if w.get("url")}
    existing_keys = set(service.store.get_catalog_status().get("watchlisted_keys") or [])

    created = []
    skipped_existing = []
    skipped_non_watchable = []
    invalid = []
    seen_in_batch: set[str] = set()

    for item in body.items:
        raw_url = (item.url or "").strip()
        if not raw_url:
            invalid.append({"url": raw_url, "error": "Empty URL"})
            continue
        kind = item.kind or "catalog"
        if kind not in {"catalog", "library", "favorites"}:
            invalid.append({"url": raw_url, "error": "Invalid watch source."})
            continue
        if kind == "library" and settings.get("wrapper") != "wrapper-v2":
            invalid.append({"url": raw_url, "error": "Authenticated library watches require Wrapper v2."})
            continue
        try:
            parts = apple.validate_music_url(raw_url)
        except ValueError as exc:
            invalid.append({"url": raw_url, "error": str(exc)})
            continue
        if "/playlist/" not in parts.path and "/album/" not in parts.path:
            skipped_non_watchable.append({"url": raw_url, "name": item.name or raw_url})
            continue
        norm_url = canonical_song_url(raw_url)
        if norm_url in existing_urls or norm_url in seen_in_batch:
            skipped_existing.append({"url": raw_url, "name": item.name or raw_url})
            continue
        # Also check canonical playlist/album key
        segs = [s for s in parts.path.split("/") if s]
        item_key = None
        for idx, seg in enumerate(segs):
            if seg in ("album", "playlist") and idx + 1 < len(segs) and segs[-1]:
                item_key = f"{seg}:{segs[-1]}"
                break
        if item_key and item_key in existing_keys:
            skipped_existing.append({"url": raw_url, "name": item.name or raw_url})
            continue

        seen_in_batch.add(norm_url)
        watch_id = service.store.create_watch(
            raw_url,
            kind,
            item.name or "Apple Music playlist",
            body.interval_seconds,
            dict(settings),
            profile_id=profile["id"] if profile else None,
        )
        existing_urls.add(norm_url)
        if item_key:
            existing_keys.add(item_key)
        created.append({"id": watch_id, "url": raw_url, "name": item.name or "Apple Music playlist"})

    if created:
        service.wake()
    return {
        "created": created,
        "skipped_existing": skipped_existing,
        "skipped_non_watchable": skipped_non_watchable,
        "invalid": invalid,
    }


@app.get("/api/watches/{watch_id}/runs", dependencies=[Depends(require_login)])
def list_watch_runs(watch_id: str, limit: int = 50):
    if not service.store.get_watch(watch_id):
        raise HTTPException(404, "Watch not found.")
    return {"runs": service.store.list_watch_runs(watch_id, limit=max(1, min(200, limit)))}


@app.post("/api/watches/{watch_id}/backfill", dependencies=[Depends(require_login)])
def backfill_watch(
    watch_id: str,
    dry_run: bool = False,
    body: BackfillRequest | None = Body(default=None),
):
    watch = service.store.get_watch(watch_id)
    if not watch:
        raise HTTPException(404, "Watch not found.")
    is_dry_run = dry_run or bool(body and body.dry_run)
    if is_dry_run:
        try:
            _playlist, tracks = service.catalog_snapshot(watch)
        except Exception as exc:
            raise HTTPException(502, service._friendly_error(exc)) from exc
        return service.store.preview_backfill(watch, tracks)
    service.scan_watch(watch_id, backfill=True)
    return {"watch": _redact_watch(service.store.get_watch(watch_id)), "backfill_queued": True}


@app.patch("/api/watches/{watch_id}", dependencies=[Depends(require_login)])
def control_watch(watch_id: str, body: WatchControl):
    watch = service.store.get_watch(watch_id)
    if not watch:
        raise HTTPException(404, "Watch not found.")
    if body.enabled is not None:
        service.store.set_watch_enabled(watch_id, body.enabled)
    if body.backfill:
        service.scan_watch(watch_id, backfill=True)
    elif body.enabled is not False:
        service.scan_watch(watch_id)
    return {"watch": _redact_watch(service.store.get_watch(watch_id))}


@app.delete("/api/watches/{watch_id}", dependencies=[Depends(require_login)])
def delete_watch(watch_id: str):
    if not service.store.delete_watch(watch_id):
        raise HTTPException(404, "Watch not found.")
    return {"deleted": watch_id}


@app.get("/api/favorites", dependencies=[Depends(require_login)])
def favorite_songs():
    return apple.favorite_songs_availability(current_settings())


@app.get("/api/library-playlists", dependencies=[Depends(require_login)])
def list_library_playlists():
    try:
        return {"playlists": apple.library_playlists(current_settings())}
    except Exception as exc:
        raise HTTPException(502, service._friendly_error(exc)) from exc


@app.get("/api/library-playlists/{playlist_id}", dependencies=[Depends(require_login)])
def get_library_playlist(playlist_id: str):
    settings = current_settings()
    url = f"https://music.apple.com/{settings.get('storefront', 'us')}/playlist/{playlist_id}"
    try:
        playlist, tracks = apple._snapshot_library(url, settings)
        return {"id": playlist_id, "name": playlist.get("attributes", {}).get("name"),
                "tracks": [{key: track[key] for key in ("id", "name", "artist", "url")}
                           for track in tracks]}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, service._friendly_error(exc)) from exc


@app.get("/api/settings", dependencies=[Depends(require_login)])
def get_settings():
    from backend.shared.settings import INTEGER_RANGES
    from src.ui.settings_schema import CATEGORIES, DEFAULTS, LABELS

    settings = load_settings()
    secrets = {
        "applemusicdecrypt-api-key": bool(settings.get("applemusicdecrypt-api-key")),
        "media-user-token": bool(settings.get("media-user-token")),
    }
    return {
        "settings": {
            key: value
            for key, value in settings.items()
            if key not in secrets
        },
        "secrets": secrets,
        "music_mount": str(music_dir()),
        "advanced_fields": {
            group: [
                {"key": key, "default": True if key.startswith("tag-options.") else DEFAULTS[key],
                 "range": INTEGER_RANGES.get(key), "label": LABELS.get(key)}
                for key in CATEGORIES[group]
                if key != "check-updates" and (key in DEFAULTS or key.startswith("tag-options."))
            ]
            for group in ("Metadata Tagging", "Advanced", "Playlist Settings", "Music Video Settings")
        },
    }


@app.put("/api/settings", dependencies=[Depends(require_login)])
def put_settings(body: SettingsRequest):
    from backend.shared.settings import INTEGER_RANGES
    from src.ui.settings_schema import DEFAULTS

    settings = current_settings()
    allowed_secrets = ("applemusicdecrypt-api-key", "media-user-token")
    for key, value in body.settings.items():
        if key in allowed_secrets and not value:
            continue
        if key == "tag-options":
            defaults = DEFAULTS["tag-options"]
            if not isinstance(value, dict) or any(
                name not in defaults or type(enabled) is not bool for name, enabled in value.items()
            ):
                raise HTTPException(422, "Invalid metadata tagging options.")
            settings[key] = {**defaults, **(settings.get(key) or {}), **value}
            continue
        if key in INTEGER_RANGES and value is not None:
            low, high = INTEGER_RANGES[key]
            if type(value) is not int or not low <= value <= high:
                raise HTTPException(422, f"{key} must be an integer from {low} to {high}.")
        if key in (
            "quiet-hours-enabled",
            PREVENT_DUPLICATE_SONGS_KEY,
            REFUSE_INSTRUMENTAL_KEY,
            REFUSE_TV_VERSION_KEY,
            AUTO_DOWNGRADE_QUALITY_KEY,
        ) and value is not None:
            if type(value) is not bool:
                raise HTTPException(422, f"{key} must be a boolean.")
        if key in ("quiet-hours-start", "quiet-hours-end") and value is not None:
            try:
                parse_hhmm(value)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if key == "quiet-hours-tz" and value is not None:
            try:
                value = validate_timezone(value)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if key == "notify-webhook-url" and value is not None:
            try:
                value = validate_webhook_url(value)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
    try:
        settings = validate_output_settings(settings)
        # Validate wrapper/quality settings using the same bridge contract as desktop.
        from backend.router.common import snapshot

        queue_max = settings.get("queue-max-attempts", 3)
        queue_retry = settings.get("queue-retry-interval", 60)
        queue_mult = settings.get("queue-retry-multiplier", 2)
        queue_conc = settings.get("queue-concurrency", 2)
        dl_conns = settings.get("download-connections", 4)
        if not str(settings.get("wrapper-v2-url") or "").strip():
            settings["wrapper-v2-url"] = "http://127.0.0.1"
        settings = snapshot(settings)
        settings["queue-max-attempts"] = max(1, min(20, int(queue_max)))
        settings["queue-retry-interval"] = max(10, min(86400, int(queue_retry)))
        settings["queue-retry-multiplier"] = max(1, min(5, int(queue_mult)))
        settings["queue-concurrency"] = max(1, min(8, int(queue_conc)))
        settings["download-connections"] = max(1, min(16, int(dl_conns)))
    except (ValueError, BackendError) as exc:
        raise HTTPException(400, str(exc)) from exc
    save_settings(settings)
    return {"saved": True}


_TEMPLATE_SAMPLE_VALUES = {
    "UrlArtistName": "Daft Punk",
    "ArtistName": "Daft Punk",
    "ArtistId": "5468295",
    "AlbumName": "Random Access Memories",
    "AlbumId": "617154241",
    "ReleaseYear": "2013",
    "ReleaseDate": "2013-05-17",
    "UPC": "886443927087",
    "Copyright": "2013 Columbia Records",
    "RecordLabel": "Columbia",
    "Quality": "24-bit/88.2kHz ALAC",
    "Codec": "ALAC",
    "Tag": "[E]",
    "TrackNumber": "08",
    "SongNumber": "08",
    "DiscNumber": "1",
    "SongName": "Get Lucky (feat. Pharrell Williams)",
    "SongId": "617154366",
    "PlaylistName": "Electronic Essentials",
    "PlaylistId": "pl.u-6mo4lN8tB9",
    "VideoName": "Instant Crush",
    "VideoID": "782461844",
}


def _validate_template_value(value: str, allowed_tokens: set[str]) -> list[str]:
    issues = []
    if ".." in re.split(r"[/\\]", value):
        issues.append("Path traversal ('..') is not allowed.")
    names = re.findall(r"\{([^{}]+)\}", value)
    if value.count("{") != len(names) or value.count("}") != len(names):
        issues.append("Malformed template brace syntax.")
    unknown = [f"{{{name}}}" for name in names if f"{{{name}}}" not in allowed_tokens]
    if unknown:
        issues.append(f"Unknown token(s): {', '.join(dict.fromkeys(unknown))}.")
    return issues


def _render_template_value(template: str) -> str:
    return re.sub(
        r"\{([^{}]+)\}",
        lambda match: _TEMPLATE_SAMPLE_VALUES.get(match.group(1), match.group(0)),
        template,
    )


def _join_rendered_path(base: str, segments: list[str], filename: str, ext: str) -> str:
    parts = [base.rstrip("/\\")]
    for segment in segments:
        cleaned = _render_template_value(segment).strip().strip("/\\")
        if cleaned:
            parts.append(cleaned)
    leaf = _render_template_value(filename).strip().strip("/\\")
    parts.append(f"{leaf}{ext}")
    return "/".join(parts)


@app.post("/api/settings/preview-templates", dependencies=[Depends(require_login)])
def preview_templates(body: SettingsRequest):
    from src.ui.settings_schema import PLACEHOLDERS

    merged = current_settings()
    for key, value in body.settings.items():
        if value is not None:
            merged[key] = value

    errors: dict[str, list[str]] = {}
    root = music_dir().resolve()
    for folder_key in ("alac-save-folder", "aac-save-folder", "atmos-save-folder", "mv-save-folder"):
        raw_folder = merged.get(folder_key)
        if not isinstance(raw_folder, str) or not raw_folder.strip():
            continue
        if ".." in re.split(r"[/\\]", raw_folder):
            errors.setdefault(folder_key, []).append("Path traversal ('..') is not allowed.")
            continue
        try:
            resolved = Path(raw_folder).expanduser().resolve()
        except (OSError, ValueError):
            errors.setdefault(folder_key, []).append("Invalid folder path.")
            continue
        if not resolved.is_relative_to(root):
            errors.setdefault(folder_key, []).append(
                f"{folder_key} must remain inside the mounted music directory ({root})."
            )

    for template_key, allowed_list in PLACEHOLDERS.items():
        raw_tpl = merged.get(template_key, "")
        if raw_tpl is None:
            raw_tpl = ""
        if not isinstance(raw_tpl, str):
            errors.setdefault(template_key, []).append("Template must be a string.")
            continue
        if issues := _validate_template_value(raw_tpl, set(allowed_list)):
            errors.setdefault(template_key, []).extend(issues)

    artist_fmt = str(merged.get("artist-folder-format") or "")
    album_fmt = str(merged.get("album-folder-format") or "")
    song_fmt = str(merged.get("song-file-format") or "{TrackNumber}. {SongName}")
    playlist_fmt = str(merged.get("playlist-folder-format") or "")
    playlist_song_fmt = str(merged.get("playlist-song-file-format") or "") or song_fmt
    mv_fmt = str(merged.get("mv-file-format") or "{ArtistName} - {VideoName} ({ReleaseYear})")

    alac_base = str(merged.get("alac-save-folder") or (root / "ALAC"))
    mv_base = str(merged.get("mv-save-folder") or (root / "Music Videos"))

    previews = {
        "album_song": _join_rendered_path(alac_base, [artist_fmt, album_fmt], song_fmt, ".m4a"),
        "playlist_song": _join_rendered_path(alac_base, [playlist_fmt], playlist_song_fmt, ".m4a"),
        "music_video": _join_rendered_path(mv_base, [artist_fmt], mv_fmt, ".mp4"),
    }

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "previews": previews,
        "allowed_tokens": PLACEHOLDERS,
    }


class MusicDirRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)


class MusicDirRenameRequest(BaseModel):
    path: str = Field(..., min_length=1)
    new_name: str = Field(..., min_length=1, max_length=120)


@app.get("/api/music-dirs", dependencies=[Depends(require_login)])
def list_music_dirs():
    require_music_mount()
    root = music_dir().resolve()
    audio_exts = {".m4a", ".mp3", ".flac", ".opus", ".ogg", ".mp4", ".mov"}
    dirs = {root}
    for default_sub in ("ALAC", "AAC", "Atmos", "Music Videos"):
        dirs.add((root / default_sub).resolve())
    for path in root.iterdir():
        if path.is_dir() and not path.name.startswith("."):
            dirs.add(path.resolve())
    details = []
    for d in sorted(dirs):
        files = 0
        size_bytes = 0
        exists = d.is_dir()
        empty = True
        if exists:
            for item in d.rglob("*"):
                empty = False
                if item.is_file():
                    size_bytes += item.stat().st_size
                    if item.suffix.lower() in audio_exts:
                        files += 1
        details.append(
            {
                "path": str(d),
                "exists": exists,
                "empty": empty,
                "is_root": d == root,
                "tracks": files,
                "size_bytes": size_bytes,
            }
        )
    return {"root": str(root), "dirs": [item["path"] for item in details], "details": details}


@app.post("/api/music-dirs", dependencies=[Depends(require_login)])
def create_music_dir(payload: MusicDirRequest):
    require_music_mount()
    root = music_dir().resolve()
    cleaned = payload.name.strip().lstrip("/")
    if not cleaned or ".." in Path(cleaned).parts:
        raise HTTPException(400, "Enter a valid subfolder name under /music.")
    target = (root / cleaned).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(400, "Folder must stay inside /music.")
    target.mkdir(parents=True, exist_ok=True)
    return {"path": str(target)}


@app.patch("/api/music-dirs", dependencies=[Depends(require_login)])
def rename_music_dir(payload: MusicDirRenameRequest):
    require_music_mount()
    root = music_dir().resolve()
    src = Path(payload.path).resolve()
    if src == root or not src.is_relative_to(root) or not src.is_dir():
        raise HTTPException(400, "Select an existing subfolder inside /music.")
    cleaned = payload.new_name.strip().lstrip("/")
    if not cleaned or ".." in Path(cleaned).parts:
        raise HTTPException(400, "Enter a valid new folder name.")
    dst = (src.parent / cleaned).resolve()
    if not dst.is_relative_to(root) or dst.exists():
        raise HTTPException(400, "Target folder is invalid or already exists.")
    if conflict := _find_folder_rename_conflict(src):
        raise HTTPException(409, conflict)
    src.rename(dst)
    return {"path": str(dst)}


@app.delete("/api/music-dirs", dependencies=[Depends(require_login)])
def delete_music_dir(path: str):
    require_music_mount()
    root = music_dir().resolve()
    target = Path(path).resolve()
    if target == root or not target.is_relative_to(root) or not target.is_dir():
        raise HTTPException(400, "Select an existing subfolder inside /music.")
    if any(target.iterdir()):
        raise HTTPException(409, "Folder is not empty. Move or remove its files first.")
    target.rmdir()
    return {"deleted": str(target)}


class WrapperLoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class Wrapper2FARequest(BaseModel):
    code: str = Field(..., min_length=6)


@app.get("/api/wrapper", dependencies=[Depends(require_login)])
def wrapper_status():
    try:
        return run_request(request_for("status", settings=current_settings()))
    except BackendError as exc:
        return {"online": False, "code": exc.code, "message": str(exc)}


@app.get("/api/wrapper/auth-status", dependencies=[Depends(require_login)])
async def wrapper_auth_status():
    return await run_in_threadpool(wrapper_auth.status)


@app.post("/api/wrapper/start", dependencies=[Depends(require_login)])
def wrapper_start():
    return wrapper_auth.ensure_started()


@app.post("/api/wrapper/login", dependencies=[Depends(require_login)])
def wrapper_login(payload: WrapperLoginRequest):
    try:
        return wrapper_auth.start_login(payload.username, payload.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/wrapper/2fa", dependencies=[Depends(require_login)])
def wrapper_2fa(payload: Wrapper2FARequest):
    try:
        return wrapper_auth.submit_2fa(payload.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/library/file", dependencies=[Depends(require_login)])
def library_file(filepath: str):
    from fastapi.responses import FileResponse

    require_music_mount()
    root = music_dir().resolve()
    target = Path(filepath).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(404, "File not found.")
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@app.get("/api/library/audio", dependencies=[Depends(require_login)])
def library_audio(path: str, transcode: bool = False):
    require_music_mount()
    try:
        target = resolve_library_audio_path(path, music_dir())
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if not transcode:
        return FileResponse(
            target,
            media_type=audio_mime_type(target),
            filename=target.name,
        )

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise HTTPException(
            503,
            "Audio transcoding requires ffmpeg, which is not installed on the server.",
        )

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(target),
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        "-f",
        "mp3",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    first_chunk = proc.stdout.read(8192)
    if not first_chunk and proc.poll() not in (None, 0):
        stderr_text = (proc.stderr.read().decode("utf-8", "replace") if proc.stderr else "").strip()
        proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        proc.wait()
        raise HTTPException(502, stderr_text or "ffmpeg failed to transcode audio.")

    def _stream():
        try:
            if first_chunk:
                yield first_chunk
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            if proc.stderr:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            else:
                proc.wait()

    return StreamingResponse(
        _stream(),
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/api/direct-download", dependencies=[Depends(require_login)])
async def direct_download(payload: DownloadRequest):
    url = _validate_media_url(payload.url)
    settings, quality, _profile = _resolve_profile_settings(
        current_settings(),
        profile_id=payload.profile_id,
        override_settings=payload.settings,
        explicit_quality=payload.quality,
        validate_paths=False,
    )
    storefront = (payload.storefront or settings.get("storefront") or "us").strip().lower()
    if len(storefront) != 2 or not storefront.isascii() or not storefront.isalpha():
        raise HTTPException(422, "Storefront must be a two-letter code.")
    settings["storefront"] = storefront

    def _run_temp():
        temp_root = Path(tempfile.mkdtemp(prefix="apmyx-direct-"))
        try:
            for key in ("alac-save-folder", "aac-save-folder", "atmos-save-folder", "mv-save-folder"):
                settings[key] = str(temp_root)
            auto_downgrade = bool(settings.get(AUTO_DOWNGRADE_QUALITY_KEY, True))
            requested_quality = normalize_quality(quality, settings)
            current_quality = requested_quality
            attempted = set()
            artifacts = []

            def on_event(event):
                if event.get("event") == "artifact" and event.get("path"):
                    artifacts.append(Path(event["path"]))

            while True:
                attempt_settings = apply_quality_to_settings(current_quality, settings)
                attempt_settings[AUTO_DOWNGRADE_QUALITY_KEY] = auto_downgrade
                request = request_for(
                    "download",
                    url=url,
                    settings=attempt_settings,
                    quality=current_quality,
                    **({"track_ids": payload.track_ids} if payload.track_ids is not None else {}),
                )
                artifacts.clear()
                try:
                    result = run_request(request, callback=on_event)
                    break
                except Exception as exc:
                    if auto_downgrade and is_codec_unavailable_error(exc, code=getattr(exc, "code", None)):
                        attempted.add(current_quality)
                        next_quality = next_fallback_quality(
                            current_quality, attempted=attempted, settings=settings
                        )
                        if next_quality:
                            current_quality = next_quality
                            continue
                    raise

            actual_quality = (
                (result.get("actual_quality") if isinstance(result, dict) else None)
                or current_quality
            )
            downgraded_from = (
                (result.get("downgraded_from") if isinstance(result, dict) else None)
                or (requested_quality if actual_quality != requested_quality else None)
            )
            if not artifacts and isinstance(result, dict):
                for item in result.get("artifacts", []):
                    if isinstance(item, dict) and (p := item.get("path") or item.get("final_path")):
                        artifacts.append(Path(p))
            files = list(dict.fromkeys(p for p in artifacts if p.is_file() and p.stat().st_size > 0))
            if not files:
                files = [
                    p
                    for p in sorted(temp_root.rglob("*"))
                    if p.is_file()
                    and p.stat().st_size > 0
                    and p.suffix.lower() in {".m4a", ".mp3", ".flac", ".mp4", ".mov", ".lrc", ".ttml"}
                ]
            if not files:
                if isinstance(result, dict) and (
                    result.get("skipped") or result.get("skipped_existing")
                ):
                    raise BackendError(
                        "download_failed",
                        "All selected tracks were skipped (already exist) and no downloadable files were produced.",
                        False,
                    )
                raise BackendError("download_failed", "No downloadable files were produced.", False)
            total_bytes = sum(file_path.stat().st_size for file_path in files)
            if len(files) > MAX_DIRECT_DOWNLOAD_FILES or total_bytes > MAX_DIRECT_DOWNLOAD_BYTES:
                raise HTTPException(
                    413,
                    "Direct download exceeds the maximum size or track count; queue it to the library instead.",
                )
            quality_headers = {
                "X-Requested-Quality": requested_quality,
                "X-Actual-Quality": actual_quality,
            }
            if downgraded_from:
                quality_headers["X-Downgraded-From"] = downgraded_from
            if len(files) == 1:
                return temp_root, files[0], files[0].name, "application/octet-stream", quality_headers
            zip_path = temp_root / "apmyx-download.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path in files:
                    arcname = (
                        str(file_path.relative_to(temp_root))
                        if file_path.is_relative_to(temp_root)
                        else file_path.name
                    )
                    zf.write(file_path, arcname)
            return temp_root, zip_path, "apmyx-download.zip", "application/zip", quality_headers
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    try:
        temp_root, file_path, filename, media_type, quality_headers = await run_in_threadpool(_run_temp)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (BackendError, OSError) as exc:
        raise HTTPException(502, str(exc)) from exc
    safe_name = filename.replace('"', "")
    return FileResponse(
        file_path,
        filename=safe_name,
        media_type=media_type,
        headers=quality_headers,
        background=BackgroundTask(shutil.rmtree, temp_root, ignore_errors=True),
    )


_SUPPORTED_AUDIO_EXTENSIONS = {".m4a", ".mp3", ".flac", ".opus", ".ogg"}
_LYRIC_EXTENSIONS = {".lrc", ".ttml", ".txt"}


def _classify_audio_quality(suffix: str, info) -> tuple[str, str, bool, bool]:
    raw_codec = str(getattr(info, "codec", "") or "").lower()
    codec_desc = str(getattr(info, "codec_description", "") or "")
    if suffix == ".flac":
        return "FLAC", "lossless", True, False
    if suffix == ".mp3":
        return "MP3", "lossy", False, True
    if suffix == ".opus":
        return "Opus", "lossy", False, True
    if suffix == ".ogg":
        return "Vorbis", "lossy", False, True
    if suffix == ".m4a":
        if raw_codec.startswith("alac") or codec_desc.upper() == "ALAC":
            return "ALAC", "lossless", True, False
        if (
            raw_codec.startswith(("ec-3", "ac-3", "ac-4"))
            or "atmos" in codec_desc.lower()
            or "dolby" in codec_desc.lower()
        ):
            return codec_desc or raw_codec.upper() or "Atmos", "atmos", False, False
        if raw_codec.startswith("mp4a") or "aac" in codec_desc.lower():
            return codec_desc or "AAC", "lossy", False, True
        return codec_desc or raw_codec.upper() or "M4A", "unknown", False, False
    return suffix.lstrip(".").upper() or "UNKNOWN", "unknown", False, False


def _parse_audio_metadata(path: Path, rel_path: str, mtime_ns: int, size_bytes: int) -> dict | None:
    from mutagen import File
    from mutagen.mp4 import MP4

    suffix = path.suffix.lower()
    track_id = None
    title = None
    artist = None
    album = None
    info = None

    if suffix == ".m4a":
        try:
            mp4 = MP4(path)
            info = getattr(mp4, "info", None)
            title = (mp4.get("©nam") or [None])[0]
            artist = (mp4.get("©ART") or [None])[0]
            album = (mp4.get("©alb") or [None])[0]
            ids = mp4.get("cnID", [])
            if ids and str(ids[0]).isdigit():
                track_id = str(ids[0])
        except Exception:
            mp4 = None
        if info is None:
            audio = File(path, easy=True)
            if not audio:
                return None
            info = getattr(audio, "info", None)
            title = title or (audio.get("title") or [path.stem])[0]
            artist = artist or (audio.get("artist") or ["Unknown Artist"])[0]
            album = album or (audio.get("album") or ["Unknown Album"])[0]
    else:
        audio = File(path, easy=True)
        if not audio:
            return None
        info = getattr(audio, "info", None)
        title = (audio.get("title") or [path.stem])[0]
        artist = (audio.get("artist") or ["Unknown Artist"])[0]
        album = (audio.get("album") or ["Unknown Album"])[0]

    codec, quality_tier, is_lossless, below_lossless = _classify_audio_quality(suffix, info)
    bitrate = getattr(info, "bitrate", None)
    sample_rate = getattr(info, "sample_rate", None)
    bits_per_sample = getattr(info, "bits_per_sample", None)

    return {
        "rel_path": rel_path,
        "mtime_ns": mtime_ns,
        "size_bytes": size_bytes,
        "track_id": track_id,
        "title": str(title or path.stem),
        "artist": str(artist or "Unknown Artist"),
        "album": str(album or "Unknown Album"),
        "codec": codec,
        "quality_tier": quality_tier,
        "is_lossless": is_lossless,
        "below_lossless": below_lossless,
        "bitrate": int(bitrate) if isinstance(bitrate, (int, float)) else None,
        "sample_rate": int(sample_rate) if isinstance(sample_rate, (int, float)) else None,
        "bits_per_sample": int(bits_per_sample) if isinstance(bits_per_sample, (int, float)) else None,
    }


def _walk_library_files(root: Path) -> tuple[list[tuple[str, Path, int, int]], set[tuple[str, str]]]:
    audio_files: list[tuple[str, Path, int, int]] = []
    lyric_stems: set[tuple[str, str]] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            resolved = Path(entry.path).resolve()
                            if not resolved.is_relative_to(root):
                                continue
                            if resolved.is_file():
                                suffix = resolved.suffix.lower()
                                if suffix in _LYRIC_EXTENSIONS:
                                    lyric_stems.add((str(Path(entry.path).parent), Path(entry.name).stem))
                                elif suffix in _SUPPORTED_AUDIO_EXTENSIONS:
                                    st = resolved.stat()
                                    rel = Path(entry.path).relative_to(root).as_posix()
                                    audio_files.append((rel, Path(entry.path), st.st_mtime_ns, st.st_size))
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if entry.is_file(follow_symlinks=False):
                            suffix = Path(entry.name).suffix.lower()
                            if suffix in _LYRIC_EXTENSIONS:
                                lyric_stems.add((str(current), Path(entry.name).stem))
                            elif suffix in _SUPPORTED_AUDIO_EXTENSIONS:
                                st = entry.stat(follow_symlinks=False)
                                rel = Path(entry.path).relative_to(root).as_posix()
                                audio_files.append((rel, Path(entry.path), st.st_mtime_ns, st.st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    audio_files.sort(key=lambda item: item[0])
    return audio_files, lyric_stems


def _build_quality_summary(tracks: list[dict]) -> dict:
    lossless_count = 0
    atmos_count = 0
    lossy_count = 0
    unknown_count = 0
    below_target_count = 0
    by_codec: dict[str, int] = {}

    for track in tracks:
        tier = track.get("quality_tier") or "unknown"
        if tier == "lossless":
            lossless_count += 1
        elif tier == "atmos":
            atmos_count += 1
        elif tier == "lossy":
            lossy_count += 1
        else:
            unknown_count += 1
        if track.get("below_lossless"):
            below_target_count += 1
        codec = track.get("codec") or "Unknown"
        by_codec[codec] = by_codec.get(codec, 0) + 1

    return {
        "target": "lossless",
        "total_tracks": len(tracks),
        "lossless_count": lossless_count,
        "atmos_count": atmos_count,
        "lossy_count": lossy_count,
        "unknown_count": unknown_count,
        "below_target_count": below_target_count,
        "by_codec": by_codec,
    }


def _scan_library(rebuild: bool = False) -> dict:
    require_music_mount()
    try:
        import mutagen  # noqa: F401
    except ImportError as exc:
        raise HTTPException(503, "Install the project's Python requirements first.") from exc

    root = music_dir().resolve()
    audio_files, lyric_stems = _walk_library_files(root)
    existing = {} if rebuild else service.store.get_library_index_map()

    present_paths: set[str] = set()
    upserts: list[dict] = []
    tracks: list[dict] = []
    cache_hits = 0
    parsed = 0

    for rel_path, path, mtime_ns, size_bytes in audio_files:
        present_paths.add(rel_path)
        cached = existing.get(rel_path)
        if (
            not rebuild
            and cached is not None
            and cached["mtime_ns"] == mtime_ns
            and cached["size_bytes"] == size_bytes
        ):
            entry = cached
            cache_hits += 1
        else:
            try:
                entry = _parse_audio_metadata(path, rel_path, mtime_ns, size_bytes)
            except Exception:
                continue
            if entry is None:
                continue
            upserts.append(entry)
            parsed += 1

        tracks.append(
            {
                "filepath": str(path),
                "rel_path": rel_path,
                "track_id": entry["track_id"],
                "title": entry["title"],
                "artist": entry["artist"],
                "album": entry["album"],
                "codec": entry["codec"],
                "quality_tier": entry["quality_tier"],
                "is_lossless": bool(entry["is_lossless"]),
                "below_lossless": bool(entry["below_lossless"]),
                "bitrate": entry["bitrate"],
                "sample_rate": entry["sample_rate"],
                "bits_per_sample": entry["bits_per_sample"],
                "size_bytes": entry["size_bytes"],
                "has_lyrics": (str(path.parent), path.stem) in lyric_stems,
            }
        )

    missing_paths = [rel for rel in existing if rel not in present_paths] if not rebuild else []
    if rebuild or upserts or missing_paths:
        service.store.sync_library_index(upserts, missing_paths=missing_paths, rebuild=rebuild)

    return {
        "tracks": tracks,
        "quality_summary": _build_quality_summary(tracks),
        "index": {
            "rebuilt": bool(rebuild),
            "total_indexed": len(tracks),
            "cache_hits": cache_hits,
            "parsed": parsed,
            "pruned": len(missing_paths),
        },
    }


@app.get("/api/library", dependencies=[Depends(require_login)])
def local_library(rebuild: bool = False):
    return _scan_library(rebuild=rebuild)


@app.get("/api/catalog/status", dependencies=[Depends(require_login)])
def catalog_status():
    return service.store.get_catalog_status()


@app.get("/api/library/gaps", dependencies=[Depends(require_login)])
def library_quality_gaps(rebuild: bool = False):
    scanned = _scan_library(rebuild=rebuild)
    gaps = [track for track in scanned["tracks"] if track.get("below_lossless")]
    return {
        "target": "lossless",
        "read_only": True,
        "summary": scanned["quality_summary"],
        "gaps": gaps,
        "index": scanned["index"],
    }


@app.get("/api/library/duplicates", dependencies=[Depends(require_login)])
@app.post("/api/library/duplicates/scan", dependencies=[Depends(require_login)])
def library_duplicates(rebuild: bool = False):
    scanned = _scan_library(rebuild=rebuild)
    result = find_library_duplicates(scanned["tracks"], music_dir())
    return {
        "groups": result["groups"],
        "summary": result["summary"],
        "index": scanned["index"],
    }


@app.post("/api/library/duplicates/clean", dependencies=[Depends(require_login)])
def library_duplicates_clean(body: LibraryDuplicatesCleanRequest):
    require_music_mount()
    result = clean_library_duplicates(body.paths, music_dir())
    if result["deleted"]:
        service.store.sync_library_index([], missing_paths=result["deleted"], rebuild=False)
    return {
        **result,
        "catalog_status": service.store.get_catalog_status(),
    }


@app.get("/api/library/categorize/preview", dependencies=[Depends(require_login)])
def library_categorize_preview_get(
    scheme: str = "artist_album",
    scope: str = "all",
    rebuild: bool = False,
):
    return _library_categorize_preview(scheme=scheme, scope=scope, rebuild=rebuild)


@app.post("/api/library/categorize/preview", dependencies=[Depends(require_login)])
def library_categorize_preview_post(body: LibraryCategorizePreviewRequest):
    return _library_categorize_preview(scheme=body.scheme, scope=body.scope, rebuild=body.rebuild)


def _library_categorize_preview(scheme: str, scope: str, rebuild: bool) -> dict:
    if scheme not in CATEGORIZE_SCHEMES:
        raise HTTPException(400, f"Unsupported categorization scheme: {scheme}")
    if scope not in CATEGORIZE_SCOPES:
        raise HTTPException(400, f"Unsupported categorization scope: {scope}")
    scanned = _scan_library(rebuild=rebuild)
    plan = plan_library_categorization(
        scanned["tracks"],
        music_dir(),
        scheme=scheme,
        scope=scope,
    )
    return {
        **plan,
        "index": scanned["index"],
    }


@app.post("/api/library/categorize/apply", dependencies=[Depends(require_login)])
def library_categorize_apply(body: LibraryCategorizeApplyRequest):
    if body.scheme not in CATEGORIZE_SCHEMES:
        raise HTTPException(400, f"Unsupported categorization scheme: {body.scheme}")
    if body.scope not in CATEGORIZE_SCOPES:
        raise HTTPException(400, f"Unsupported categorization scope: {body.scope}")
    scanned = _scan_library(rebuild=False)
    result = apply_library_categorization(
        scanned["tracks"],
        music_dir(),
        scheme=body.scheme,
        scope=body.scope,
        paths=body.paths,
    )
    if result["moved"]:
        service.store.sync_library_index(
            [],
            missing_paths=[m["from"] for m in result["moved"]],
            rebuild=False,
        )
        _scan_library(rebuild=False)
    return {
        **result,
        "catalog_status": service.store.get_catalog_status(),
    }


@app.get("/api/library/artwork", dependencies=[Depends(require_login)])
def library_artwork(filepath: str):
    from mutagen import MutagenError
    from PIL import Image

    from .thumbnails import embedded_cover, thumbnail_png

    path = Path(filepath).resolve()
    if not path.is_relative_to(music_dir().resolve()) or not path.is_file():
        raise HTTPException(404, "Track is not in the mounted library.")
    try:
        if cover := embedded_cover(path):
            return Response(thumbnail_png(cover), media_type="image/png",
                            headers={"Cache-Control": "private, max-age=300"})
    except (MutagenError, OSError, ValueError, TypeError, Image.DecompressionBombError):
        pass
    raise HTTPException(404, "This track has no readable embedded artwork.")


@app.post("/api/library/lyrics", dependencies=[Depends(require_login)])
def sync_lyrics(body: LyricsRequest):
    require_music_mount()
    return _sync_lyrics_track(body)


def _sync_lyrics_track(body: LyricsRequest):
    path = Path(body.filepath).resolve()
    root = music_dir().resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(400, "Select an existing file inside the mounted music library.")
    if body.format not in {"lrc", "ttml", "text"}:
        raise HTTPException(422, "Lyrics format must be lrc, ttml, or text.")
    extension = "txt" if body.format == "text" else body.format
    target = path.with_suffix("." + extension).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(400, "Lyrics destination must remain inside the music library.")
    if target.is_file():
        return {"path": str(target), "saved": True, "existing": True}
    track_id = body.track_id or match_library_song(path)
    content, _ = lyrics_content(track_id, body.format)
    if not content.strip():
        raise HTTPException(404, "Apple Music returned no usable lyrics for this track.")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".apmyx-lyrics-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"path": str(target), "saved": True}


def match_library_song(path):
    from mutagen import File, MutagenError

    try:
        audio = File(path, easy=True)
        if audio is None:
            raise HTTPException(422, "This file has no readable audio metadata.")
        values = [(audio.get(key) or [""])[0] for key in ("title", "artist", "album")]
    except MutagenError as exc:
        raise HTTPException(422, "This file has no readable audio metadata.") from exc

    def normalized(value):
        return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())

    expected = tuple(map(normalized, values))
    if not all(expected):
        raise HTTPException(422, "Title, artist and album tags are required for automatic lyric matching.")
    storefront = current_settings().get("storefront", "us")
    try:
        songs = apple.search(" ".join(values), storefront, types="songs").get("songs", [])
    except Exception as exc:
        raise HTTPException(502, "Could not look up the song on Apple Music.") from exc
    ids = {
        str(song["id"]) for song in songs if str(song.get("id", "")).isdigit()
        and tuple(normalized(song.get(key)) for key in ("name", "artist", "albumName")) == expected
    }
    if len(ids) != 1:
        raise HTTPException(404, "No unique Apple Music song matched the title, artist and album tags.")
    return ids.pop()


@app.post("/api/library/lyrics/batch", dependencies=[Depends(require_login)])
def batch_sync_lyrics(body: BatchLyricsRequest):
    require_music_mount()

    def sync(track):
        try:
            result = _sync_lyrics_track(track)
        except HTTPException as exc:
            result = {"saved": False, "error": exc.detail}
        except (OSError, requests.RequestException, ValueError):
            result = {"saved": False, "error": "Could not fetch or write lyrics."}
        return {"filepath": track.filepath, **result}

    with ThreadPoolExecutor(max_workers=5) as pool:
        return {"results": list(pool.map(sync, body.tracks))}


def lyrics_content(track_id, fmt, storefront=None):
    if fmt not in {"lrc", "ttml", "text"}:
        raise HTTPException(422, "Lyrics format must be lrc, ttml, or text.")
    settings = current_settings()
    storefront = storefront or settings.get("storefront", "us")
    syllable = settings.get("lrc-type") == "syllable-lyrics"
    try:
        ttml = wrapper_ttml(settings, track_id, storefront, syllable)
    except (requests.RequestException, ValueError):
        ttml = None
    if not ttml:
        ttml = catalog_lyrics(settings, track_id, storefront, syllable)
    return (render_lyrics(ttml, "ttml" if fmt == "ttml" else "lrc",
                          "unsynced" if fmt == "text" else "synced", extras_for(settings)),
            "txt" if fmt == "text" else fmt)


def catalog_lyrics(settings, track_id, storefront, syllable):
    media_token = settings.get("media-user-token")
    if not media_token:
        raise HTTPException(400, "Lyrics were unavailable from the wrapper. Configure a media user token in Settings.")
    endpoint = "syllable-lyrics" if syllable else "lyrics"
    response = requests.get(
        f"https://amp-api.music.apple.com/v1/catalog/{storefront}/songs/{track_id}/{endpoint}",
        headers={"Authorization": f"Bearer {apple._developer_token()}"},
        cookies={"media-user-token": media_token},
        params={"l": "en", "extend": "ttmlLocalizations"},
        timeout=30,
    )
    if response.status_code in (401, 403):
        raise HTTPException(401, "Apple Music rejected the media user token.")
    if response.status_code == 404:
        raise HTTPException(404, "Apple Music did not return lyrics for this track.")
    response.raise_for_status()
    ttml = catalog_ttml(response.json())
    if not ttml:
        raise HTTPException(404, "No synced lyrics were returned for this track.")
    return ttml


@app.get("/api/lyrics/{track_id}", dependencies=[Depends(require_login)])
def download_lyrics(track_id: str, format: str = "lrc", storefront: str = "us"):
    if not re.fullmatch(r"[0-9]+", track_id) or not re.fullmatch(r"[a-z]{2}", storefront):
        raise HTTPException(422, "Invalid song ID or storefront.")
    content, extension = lyrics_content(track_id, format, storefront)
    return Response(content, media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{track_id}.{extension}"'})


@app.post("/api/artwork", dependencies=[Depends(require_login)])
def download_artwork(body: ArtworkRequest):
    from backend.shared.artwork import sized_artwork_url

    require_music_mount()
    parts = urlsplit(body.artwork_url)
    if parts.scheme != "https" or parts.hostname != "is1-ssl.mzstatic.com":
        raise HTTPException(400, "Artwork URL must use Apple's image host.")
    item_id = re.sub(r"[^A-Za-z0-9._-]", "_", body.item_id)[:100]
    target = (music_dir() / "Artwork" / f"{item_id}.jpg").resolve()
    if not target.is_relative_to(music_dir().resolve()):
        raise HTTPException(400, "Artwork destination must remain inside the music library.")
    target.parent.mkdir(parents=True, exist_ok=True)
    artwork_url = sized_artwork_url(body.artwork_url, current_settings().get("cover-size"))
    response = requests.get(artwork_url, timeout=30)
    response.raise_for_status()
    target.write_bytes(response.content)
    return {"path": str(target)}

