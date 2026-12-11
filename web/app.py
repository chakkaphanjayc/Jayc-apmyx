"""Single-user browser service for apmyx."""

from __future__ import annotations

import hmac
import os
import re
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from backend.router.common import BackendError
from backend.shared.lyric_sources import catalog_ttml, wrapper_ttml
from backend.shared.lyrics import extras_for, render_lyrics
from src.core.bridge_client import request_for, run_request

from . import apple
from .wrapper_auth import WrapperAuthManager
from .service import (
    WebService,
    check_music_dir,
    data_dir,
    default_settings,
    load_settings,
    music_dir,
    save_settings,
    validate_output_settings,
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
    quality: str = "ALAC"
    track_ids: list[str] | None = None
    title: str | None = None
    artist: str | None = None
    artwork_url: str | None = None


class WatchRequest(BaseModel):
    url: str = ""
    kind: str = "catalog"
    interval_seconds: int = Field(default=900, ge=60, le=86400)
    quality: str = "ALAC"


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

@app.post("/api/probe", dependencies=[Depends(require_login)])
def probe(body: MediaRequest):
    try:
        apple.validate_music_url(body.url)
        settings = body.settings or current_settings()
        return run_request(request_for("probe", body.url, settings))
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
            events.put({"event": "result", "data": result})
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
def download(body: DownloadRequest):
    require_music_mount()
    try:
        apple.validate_music_url(body.url)
        settings = validate_output_settings(body.settings or current_settings())
        request = request_for(
            "download",
            body.url,
            settings,
            quality=body.quality,
            **({"track_ids": body.track_ids} if body.track_ids is not None else {}),
        )
        if body.title:
            request["title"] = body.title
        if body.artist:
            request["artist"] = body.artist
        if body.artwork_url:
            request["artwork_url"] = body.artwork_url
        job_id = service.store.enqueue(request)
        service.wake()
        return {"id": job_id, "state": "pending"}
    except (ValueError, BackendError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/jobs", dependencies=[Depends(require_login)])
def jobs():
    records = service.store.list_jobs()
    for record in records:
        record["progress"] = service.job_progress(record["id"])
        settings = record["request"].get("settings", {})
        for secret in ("applemusicdecrypt-api-key", "media-user-token"):
            if settings.get(secret):
                settings[secret] = "[configured]"
    return {"jobs": records}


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


@app.get("/api/watches", dependencies=[Depends(require_login)])
def watches():
    return {"watches": service.store.list_watches()}


@app.post("/api/watches", dependencies=[Depends(require_login)])
def create_watch(body: WatchRequest):
    require_music_mount()
    if body.kind not in {"catalog", "library", "favorites"}:
        raise HTTPException(400, "Invalid watch source.")
    try:
        settings = validate_output_settings(current_settings())
        url = body.url
        if body.kind == "favorites":
            favorite = apple.favorite_songs_availability(settings)
            if not favorite["available"]:
                raise ValueError(favorite["message"])
            url = favorite["url"]
        parts = apple.validate_music_url(url)
        if "/playlist/" not in parts.path:
            raise ValueError("Paste an Apple Music playlist link.")
        settings["watch-quality"] = body.quality
        if body.kind == "library" and settings.get("wrapper") != "wrapper-v2":
            raise ValueError("Authenticated library watches currently require Wrapper v2.")
        name = "Apple Music playlist"
        watch_id = service.store.create_watch(
            url,
            body.kind,
            name,
            body.interval_seconds,
            settings,
        )
        service.wake()
        return {"id": watch_id, "state": "baseline_pending"}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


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
    return {"watch": service.store.get_watch(watch_id)}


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
        settings = snapshot(settings)
        settings["queue-max-attempts"] = max(1, min(20, int(queue_max)))
        settings["queue-retry-interval"] = max(10, min(86400, int(queue_retry)))
    except (ValueError, BackendError) as exc:
        raise HTTPException(400, str(exc)) from exc
    save_settings(settings)
    return {"saved": True}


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


@app.post("/api/direct-download", dependencies=[Depends(require_login)])
async def direct_download(payload: DownloadRequest):
    import io
    import zipfile

    url = _validate_media_url(payload.url)
    settings = current_settings()
    settings["storefront"] = payload.storefront or settings.get("storefront") or "us"

    def _run_temp():
        with tempfile.TemporaryDirectory(prefix="apmyx-direct-") as tmp:
            temp_root = Path(tmp)
            for key in ("alac-save-folder", "aac-save-folder", "atmos-save-folder", "mv-save-folder"):
                settings[key] = str(temp_root)
            request = request_for(
                "download",
                url=url,
                quality=payload.quality,
                track_ids=payload.track_ids,
                settings=settings,
            )
            artifacts = []

            def on_event(event):
                if event.get("event") == "artifact" and event.get("path"):
                    artifacts.append(Path(event["path"]))

            run_request(request, callback=on_event)
            files = [p for p in artifacts if p.is_file() and p.stat().st_size > 0]
            if not files:
                files = [
                    p
                    for p in sorted(temp_root.rglob("*"))
                    if p.is_file() and p.suffix.lower() in {".m4a", ".mp3", ".flac", ".mp4", ".mov", ".lrc", ".ttml"}
                ]
            if not files:
                raise BackendError("download_failed", "No downloadable files were produced.", False)
            if len(files) == 1:
                return files[0].name, files[0].read_bytes(), "application/octet-stream"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path in files:
                    arcname = str(file_path.relative_to(temp_root)) if file_path.is_relative_to(temp_root) else file_path.name
                    zf.write(file_path, arcname)
            return "apmyx-download.zip", buf.getvalue(), "application/zip"

    try:
        filename, content, media_type = await run_in_threadpool(_run_temp)
    except BackendError as exc:
        raise HTTPException(502, str(exc)) from exc
    safe_name = filename.replace('"', "")
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.get("/api/library", dependencies=[Depends(require_login)])
def local_library():
    require_music_mount()
    try:
        from mutagen import File
    except ImportError as exc:
        raise HTTPException(503, "Install the project's Python requirements first.") from exc
    supported = {".m4a", ".mp3", ".flac", ".opus", ".ogg"}
    result = []
    root = music_dir().resolve()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in supported or not path.resolve().is_relative_to(root):
            continue
        try:
            audio = File(path, easy=True)
            if not audio:
                continue
            track_id = None
            if path.suffix.lower() == ".m4a":
                from mutagen.mp4 import MP4

                ids = MP4(path).get("cnID", [])
                if ids and str(ids[0]).isdigit():
                    track_id = str(ids[0])
            base = path.with_suffix("")
            result.append(
                {
                    "filepath": str(path),
                    "track_id": track_id,
                    "title": (audio.get("title") or [path.stem])[0],
                    "artist": (audio.get("artist") or ["Unknown Artist"])[0],
                    "album": (audio.get("album") or ["Unknown Album"])[0],
                    "has_lyrics": any(Path(str(base) + ext).is_file() for ext in (".lrc", ".ttml", ".txt")),
                }
            )
        except Exception:
            continue
    return {"tracks": result}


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

