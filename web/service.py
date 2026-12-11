"""Background poller and queue runner; all downloads go through the JSON bridge."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from backend.router.common import BackendError, snapshot
from src.core.bridge_client import consume, request_for, start_process, terminate_tree

from . import apple
from .store import Store

LOGGER = logging.getLogger("apmyx.web")


def data_dir():
    return Path(os.environ.get("APMYX_DATA_DIR", "/var/lib/apmyx")).expanduser()


def music_dir():
    return Path(os.environ.get("APMYX_MUSIC_DIR", "/music")).expanduser()


def check_music_dir():
    root = music_dir()
    if not root.is_dir() or (
        os.environ.get("APMYX_REQUIRE_MOUNT") == "1" and not _is_mount(root)
    ):
        raise OSError(f"Music mount is missing: expected writable directory at {root}.")
    try:
        with tempfile.NamedTemporaryFile(prefix=".apmyx-write-check-", dir=root):
            pass
    except OSError as exc:
        raise OSError(f"Music mount is not writable at {root}: {exc}") from exc


def _is_mount(path):
    mountinfo = Path("/proc/self/mountinfo")
    if not mountinfo.is_file():
        return path.is_mount()
    target = os.fsencode(path.resolve())
    return any(
        re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), line.split()[4])
        == target
        for line in mountinfo.read_bytes().splitlines()
    )


def default_settings():
    settings = snapshot({})
    default_wrapper = os.environ.get("APMYX_DEFAULT_WRAPPER", "").strip()
    if default_wrapper in {"applemusicdecrypt", "wrapper-v2", "legacy"}:
        settings["wrapper"] = default_wrapper
    settings.update(
        storefront=os.environ.get("APMYX_STOREFRONT", "us"),
        **{
            "alac-save-folder": str(music_dir() / "ALAC"),
            "aac-save-folder": str(music_dir() / "AAC"),
            "atmos-save-folder": str(music_dir() / "Atmos"),
            "mv-save-folder": str(music_dir() / "Music Videos"),
            "artist-folder-format": "{UrlArtistName}",
            "album-folder-format": "{AlbumName} ({ReleaseYear})",
            "song-file-format": "{TrackNumber}. {SongName}",
            "playlist-folder-format": "{PlaylistName}",
            "playlist-song-file-format": "{SongNumber}. {ArtistName} - {SongName}",
            "mv-file-format": "{ArtistName} - {VideoName} ({ReleaseYear})",
            "cover-size": "1500x1500",
            "cover-format": "jpg",
            "embed-cover": True,
            "save-cover-file": True,
            "lrc-format": "lrc",
            "lyrics-mode": "synced",
            "embed-lrc": True,
            "save-lrc-file": True,
            "alac-max": 192000,
            "atmos-max": 2768,
            "mv-max": 2160,
            "queue-max-attempts": 3,
            "queue-retry-interval": 60,
        },
    )
    return settings


class WebService:
    def __init__(self, store=None, catalog_snapshot=None, bridge_runner=None):
        self.store = store or Store(data_dir() / "state.sqlite3")
        self.catalog_snapshot = catalog_snapshot or apple.playlist_snapshot
        self.bridge_runner = bridge_runner
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._active_lock = threading.Lock()
        self._active = {}
        self._progress = {}

    def job_progress(self, job_id):
        with self._active_lock:
            return self._progress.get(job_id)

    def _record_progress(self, job_id, event):
        if event.get("event") == "progress":
            data = event.get("data") or {}
            with self._active_lock:
                self._progress[job_id] = {
                    key: data.get(key) for key in ("phase", "percent", "name", "track_num", "total_tracks")
                }

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="apmyx-web-worker", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def wake(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            did_work = False
            for watch in self.store.due_watches():
                if self._stop.is_set():
                    break
                try:
                    playlist, tracks = self.catalog_snapshot(watch)
                    name = (playlist.get("attributes") or {}).get("name") or watch["name"]
                    self.store.observe_snapshot(
                        {**watch, "name": name}, tracks
                    )
                except Exception as exc:
                    LOGGER.exception("Playlist scan failed for watch %s", watch["id"])
                    self.store.fail_watch_scan(watch["id"], self._friendly_error(exc))
                did_work = True
            job = self.store.claim_job()
            if job:
                did_work = True
                self._run_job(job)
            if not did_work:
                self._wake.wait(timeout=2)
                self._wake.clear()

    @staticmethod
    def _friendly_error(exc):
        text = str(exc)
        if any(token in text.lower() for token in ("logged out", "not authenticated", "401", "403")):
            return f"Authentication required: {text}"
        return text[:1000]

    def _run_job(self, job):
        try:
            check_music_dir()
        except OSError as exc:
            self._fail(job, BackendError("music_unavailable", str(exc), True))
            return
        if self.bridge_runner:
            try:
                result = self.bridge_runner(job["request"])
                self._complete(job, result)
            except Exception as exc:
                self._fail(job, exc)
            return

        request = job["request"]
        operation = request.get("operation", "download")
        bridge_request = request_for(
            operation,
            request.get("url", ""),
            request.get("settings"),
            quality=request.get("quality", "ALAC"),
            **({"track_ids": request["track_ids"]} if "track_ids" in request else {}),
        )
        try:
            with tempfile.TemporaryDirectory(prefix="apmyx-watch-") as scratch:
                process = start_process(bridge_request, scratch)
                with self._active_lock:
                    self._active[job["id"]] = process
                    if self.store.job_state(job["id"]) == "cancelled":
                        terminate_tree(process)
                try:
                    result = consume(process, lambda event: self._record_progress(job["id"], event),
                                     bridge_request["request_id"])
                finally:
                    with self._active_lock:
                        self._active.pop(job["id"], None)
                        self._progress.pop(job["id"], None)
            if self.store.job_state(job["id"]) == "cancelled":
                return
            self._complete(job, result)
        except Exception as exc:
            self._fail(job, exc)

    def _complete(self, job, result):
        artifacts = result.get("artifacts", []) if isinstance(result, dict) else []
        published = [
            str(item.get("path") or item.get("final_path") or "")
            for item in artifacts
            if isinstance(item, dict)
        ]
        root = music_dir().resolve()
        verified = bool(published) and all(
            path and Path(path).resolve().is_relative_to(root)
            and Path(path).is_file() and Path(path).stat().st_size > 0
            for path in published
        )
        if not verified:
            self.store.finish_job(
                job["id"],
                False,
                "The bridge did not report a published audio file that could be verified.",
            )
            return
        self.store.finish_job(job["id"], True)

    @staticmethod
    def _is_missing_or_not_found(exc) -> bool:
        code = getattr(exc, "code", "") or ""
        text = str(exc).lower()
        if code in {"not_found", "track_not_found", "missing", "unavailable"}:
            return True
        return any(
            token in text
            for token in (
                "404",
                "not found",
                "no matching tracks",
                "no tracks found",
                "unavailable in",
                "not available",
                "does not exist",
                "missing track",
                "removed from",
            )
        )

    def _fail(self, job, exc):
        if self.store.job_state(job["id"]) == "cancelled":
            return
        if self._is_missing_or_not_found(exc):
            self.store.finish_job(
                job["id"], False, self._friendly_error(exc), retryable=False, skipped=True
            )
            return
        retryable = isinstance(exc, BackendError) and exc.retryable
        cfg = load_settings()
        self.store.finish_job(
            job["id"],
            False,
            self._friendly_error(exc),
            retryable=retryable,
            max_attempts=cfg.get("queue-max-attempts", 3),
            retry_delay=cfg.get("queue-retry-interval", 60),
        )

    def cancel(self, job_id):
        changed = self.store.cancel_job(job_id)
        with self._active_lock:
            process = self._active.get(job_id)
        if process:
            terminate_tree(process)
        return changed

    def scan_watch(self, watch_id, backfill=False):
        if not self.store.request_poll(watch_id, backfill):
            return False
        self.wake()
        return True


def load_settings():
    path = data_dir() / "settings.json"
    settings = default_settings()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            settings.update(loaded)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        LOGGER.exception("Could not read service settings")
    return settings


def save_settings(settings):
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "settings.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def validate_output_settings(settings):
    root = music_dir().resolve()
    for key in ("alac-save-folder", "aac-save-folder", "atmos-save-folder", "mv-save-folder"):
        path = Path(settings.get(key) or root).expanduser().resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"{key} must remain inside the mounted music directory ({root}).")
        settings[key] = str(path)
    return settings

