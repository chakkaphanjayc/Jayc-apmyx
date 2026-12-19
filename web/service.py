"""Background poller and queue runner; all downloads go through the JSON bridge."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from backend.router.common import BackendError, snapshot
from backend.shared.quality import (
    AUTO_DOWNGRADE_QUALITY_KEY,
    apply_quality_to_settings,
    is_codec_unavailable_error,
    next_fallback_quality,
    normalize_quality,
)
from src.core.bridge_client import consume, request_for, start_process, terminate_tree

from . import apple
from .store import Store

LOGGER = logging.getLogger("apmyx.web")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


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
            "wrapper-v2-url": "http://127.0.0.1",
            "wrapper-v2-decrypt-host": "127.0.0.1",
            "wrapper-v2-decrypt-port": 10020,
            "queue-max-attempts": 3,
            "queue-retry-interval": 60,
            "queue-retry-multiplier": 2,
            "queue-concurrency": 2,
            "download-connections": 4,
            "quiet-hours-enabled": False,
            "quiet-hours-start": "23:00",
            "quiet-hours-end": "07:00",
            "quiet-hours-tz": "UTC",
            "notify-webhook-url": "",
            "prevent-duplicate-songs": True,
            "refuse-instrumental": True,
            "refuse-tv-version": True,
            AUTO_DOWNGRADE_QUALITY_KEY: True,
        },
    )
    return settings


def parse_hhmm(value: str) -> int:
    match = _HHMM_RE.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError("Time must be in HH:MM 24-hour format (00:00 to 23:59).")
    return int(match.group(1)) * 60 + int(match.group(2))


def validate_timezone(tz_name: str) -> str:
    clean = str(tz_name or "").strip()
    if not clean:
        raise ValueError("Timezone is required.")
    try:
        ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown IANA timezone: {clean}") from exc
    return clean


def is_quiet_hours(settings: dict, now: float | None = None) -> bool:
    if not settings or not settings.get("quiet-hours-enabled"):
        return False
    try:
        start_min = parse_hhmm(settings.get("quiet-hours-start", "23:00"))
        end_min = parse_hhmm(settings.get("quiet-hours-end", "07:00"))
        tz_name = validate_timezone(settings.get("quiet-hours-tz", "UTC"))
    except ValueError:
        return False
    if start_min == end_min:
        return False
    ts = time.time() if now is None else now
    dt = datetime.fromtimestamp(ts, tz=ZoneInfo(tz_name))
    current_min = dt.hour * 60 + dt.minute
    if start_min < end_min:
        return start_min <= current_min < end_min
    return current_min >= start_min or current_min < end_min


def validate_webhook_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    parts = urlsplit(clean)
    if parts.scheme not in {"http", "https"}:
        raise ValueError("Webhook URL must use http or https.")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL must include a hostname.")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Webhook URL cannot target local hostnames.")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None and (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise ValueError("Webhook URL cannot target private, loopback, or link-local addresses.")
    return clean


class WebService:
    def __init__(self, store=None, catalog_snapshot=None, bridge_runner=None, notify_hook=None):
        self.store = store or Store(data_dir() / "state.sqlite3")
        self.catalog_snapshot = catalog_snapshot or apple.playlist_snapshot
        self.bridge_runner = bridge_runner
        self.notify_hook = notify_hook
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._active_lock = threading.Lock()
        self._active = {}
        self._workers = set()
        self._progress = {}
        self._speed_samples = {}
        self._scanning_watches = set()
        self._queued_watches = set()
        self._watch_pool = None
        self._last_worker_error = None
        self._started = False

    def health_status(self, now=None):
        cfg = load_settings()
        try:
            max_parallel = max(1, min(8, int(cfg.get("queue-concurrency") or 1)))
        except (TypeError, ValueError):
            max_parallel = 1
        with self._active_lock:
            active_downloads = len(self._workers)
        return {
            "worker_alive": bool(self._thread and self._thread.is_alive()),
            "active_downloads": active_downloads,
            "max_parallel": max_parallel,
            "quiet_hours_paused": is_quiet_hours(cfg, now=now),
            "last_worker_error": self._last_worker_error,
        }

    def job_progress(self, job_id):
        with self._active_lock:
            return self._progress.get(job_id)

    def _record_progress(self, job_id, event):
        if event.get("event") == "progress":
            data = event.get("data") or {}
            now = time.monotonic()
            with self._active_lock:
                dl_bytes = data.get("downloaded_bytes")
                speed_bps = data.get("speed_bps")
                if speed_bps is None and isinstance(dl_bytes, (int, float)) and dl_bytes >= 0:
                    samples = self._speed_samples.setdefault(job_id, [])
                    if not samples or dl_bytes >= samples[-1][1]:
                        samples.append((now, int(dl_bytes)))
                    else:
                        samples[:] = [(now, int(dl_bytes))]
                    cutoff = now - 2.0
                    while len(samples) > 1 and samples[0][0] < cutoff:
                        samples.pop(0)
                    if len(samples) >= 2:
                        dt = max(0.25, samples[-1][0] - samples[0][0])
                        db = max(0, samples[-1][1] - samples[0][1])
                        speed_bps = db / dt
                self._progress[job_id] = {
                    key: data.get(key)
                    for key in (
                        "phase",
                        "percent",
                        "name",
                        "track_num",
                        "total_tracks",
                        "downloaded_bytes",
                        "total_bytes",
                        "connections",
                    )
                }
                if speed_bps is not None:
                    self._progress[job_id]["speed_bps"] = float(speed_bps)

    def start(self):
        if self._thread and self._thread.is_alive():
            self._started = True
            return
        self._stop.clear()
        self._started = True
        if self._watch_pool is None:
            self._watch_pool = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="apmyx-watch-scan"
            )
        self._thread = threading.Thread(
            target=self._run, name="apmyx-web-worker", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._started = False
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        if self._watch_pool is not None:
            self._watch_pool.shutdown(wait=False, cancel_futures=True)
            self._watch_pool = None

    def wake(self):
        if self._started and not self._stop.is_set() and not (self._thread and self._thread.is_alive()):
            LOGGER.warning("Background worker thread was not alive on wake(); restarting.")
            self.start()
        self._wake.set()

    def _scan_watch(self, watch) -> bool:
        watch_id = watch["id"]
        with self._active_lock:
            if watch_id in self._scanning_watches:
                return False
            self._scanning_watches.add(watch_id)
        started_at = time.time()
        try:
            playlist, tracks = self.catalog_snapshot(watch)
            name = (playlist.get("attributes") or {}).get("name") or watch["name"]
            self.store.observe_snapshot(
                {**watch, "name": name}, tracks, started_at=started_at
            )
            latest = self.store.list_watch_runs(watch_id, limit=1)
            if latest:
                run = latest[0]
                if run["new_count"] > 0 or run["error_count"] > 0:
                    self._notify_watch_run({**watch, "name": name}, run)
        except Exception as exc:
            LOGGER.exception("Playlist scan failed for watch %s", watch_id)
            self.store.fail_watch_scan(
                watch_id, self._friendly_error(exc), started_at=started_at
            )
            latest = self.store.list_watch_runs(watch_id, limit=1)
            if latest:
                self._notify_watch_run(watch, latest[0])
        finally:
            with self._active_lock:
                self._scanning_watches.discard(watch_id)
                self._queued_watches.discard(watch_id)
            self.wake()
        return True

    def _dispatch_watch(self, watch) -> bool:
        watch_id = watch["id"]
        with self._active_lock:
            if watch_id in self._scanning_watches or watch_id in self._queued_watches:
                return False
            self._queued_watches.add(watch_id)
            pool = self._watch_pool
            if pool is None:
                pool = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="apmyx-watch-scan"
                )
                self._watch_pool = pool

        def _run_watch():
            try:
                if not self._stop.is_set():
                    self._scan_watch(watch)
            finally:
                with self._active_lock:
                    self._queued_watches.discard(watch_id)

        try:
            pool.submit(_run_watch)
        except RuntimeError:
            with self._active_lock:
                self._queued_watches.discard(watch_id)
            return False
        return True

    def _notify_watch_run(self, watch, run):
        payload = {
            "event": "watch_run",
            "watch_id": watch["id"],
            "watch_name": watch.get("name") or "",
            "status": run.get("status"),
            "new_count": run.get("new_count", 0),
            "duplicate_count": run.get("duplicate_count", 0),
            "error_count": run.get("error_count", 0),
            "error_message": run.get("error_message"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"),
        }
        if self.notify_hook:
            try:
                self.notify_hook(payload)
            except Exception:
                LOGGER.exception("Notification hook failed for watch %s", watch["id"])
            return
        webhook_url = (load_settings().get("notify-webhook-url") or "").strip()
        if not webhook_url:
            return
        try:
            validated = validate_webhook_url(webhook_url)
            requests.post(validated, json=payload, timeout=10)
        except Exception:
            LOGGER.exception("Webhook notification failed for watch %s", watch["id"])

    def _step(self, now=None) -> bool:
        did_work = False
        cfg = load_settings()
        if not is_quiet_hours(cfg, now=now):
            try:
                max_parallel = max(1, min(8, int(cfg.get("queue-concurrency") or 1)))
            except (TypeError, ValueError):
                max_parallel = 1
            while not self._stop.is_set():
                with self._active_lock:
                    if len(self._workers) >= max_parallel:
                        break
                job = self.store.claim_job(now=now)
                if not job:
                    break
                did_work = True
                with self._active_lock:
                    self._workers.add(job["id"])

                def _worker(target_job=job):
                    try:
                        self._run_job(target_job)
                    except Exception as exc:
                        LOGGER.exception(
                            "Unhandled worker error for job %s", target_job.get("id")
                        )
                        try:
                            self._fail(target_job, exc, stage="worker")
                        except Exception:
                            LOGGER.exception(
                                "Failed to record error for job %s", target_job.get("id")
                            )
                    finally:
                        with self._active_lock:
                            self._workers.discard(target_job["id"])
                        self.wake()

                try:
                    threading.Thread(target=_worker, daemon=True).start()
                except Exception as exc:
                    with self._active_lock:
                        self._workers.discard(job["id"])
                    LOGGER.exception("Failed to start worker thread for job %s", job.get("id"))
                    try:
                        self._fail(job, exc, stage="worker")
                    except Exception:
                        LOGGER.exception("Failed to record thread start error for job %s", job.get("id"))
        for watch in self.store.due_watches(now=now):
            if self._stop.is_set():
                break
            if self._dispatch_watch(watch):
                did_work = True
        return did_work

    def _run(self):
        while not self._stop.is_set():
            try:
                did_work = self._step()
                self._last_worker_error = None
            except Exception as exc:
                LOGGER.exception("Worker loop step failed")
                self._last_worker_error = str(exc)[:500]
                did_work = False
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            if not did_work:
                self._wake.wait(timeout=2)
                self._wake.clear()

    @staticmethod
    def _friendly_error(exc, truncate=True):
        text = str(exc)
        if any(token in text.lower() for token in ("logged out", "not authenticated", "401", "403")):
            text = f"Authentication required: {text}"
        return text[:1000] if truncate else text

    def _run_job(self, job):
        try:
            check_music_dir()
        except OSError as exc:
            self._fail(job, BackendError("music_unavailable", str(exc), True), stage="preflight")
            return
        request = job.get("request")
        if not isinstance(request, dict):
            request = {}
        base_settings = request.get("settings")
        if not isinstance(base_settings, dict):
            base_settings = {}
        if AUTO_DOWNGRADE_QUALITY_KEY in base_settings:
            auto_downgrade = bool(base_settings.get(AUTO_DOWNGRADE_QUALITY_KEY))
        else:
            auto_downgrade = bool(load_settings().get(AUTO_DOWNGRADE_QUALITY_KEY, True))
        requested_quality = normalize_quality(request.get("quality", "ALAC"), base_settings)
        current_quality = requested_quality
        attempted = set()

        while True:
            if self.store.job_state(job["id"]) == "cancelled":
                return
            attempt_settings = apply_quality_to_settings(current_quality, base_settings)
            attempt_settings[AUTO_DOWNGRADE_QUALITY_KEY] = auto_downgrade
            attempt_request = {**request, "quality": current_quality, "settings": attempt_settings}
            last_stage = "download"
            try:
                if self.bridge_runner:
                    result = self.bridge_runner(attempt_request)
                else:
                    operation = attempt_request.get("operation", "download")
                    bridge_request = request_for(
                        operation,
                        attempt_request.get("url", ""),
                        attempt_settings,
                        quality=current_quality,
                        **({"track_ids": attempt_request["track_ids"]} if "track_ids" in attempt_request else {}),
                    )
                    with tempfile.TemporaryDirectory(prefix="apmyx-watch-") as scratch:
                        process = start_process(bridge_request, scratch)
                        with self._active_lock:
                            self._active[job["id"]] = process
                            if self.store.job_state(job["id"]) == "cancelled":
                                terminate_tree(process)
                        try:
                            result = consume(
                                process,
                                lambda event: self._record_progress(job["id"], event),
                                bridge_request["request_id"],
                            )
                        finally:
                            with self._active_lock:
                                self._active.pop(job["id"], None)
                                self._speed_samples.pop(job["id"], None)
                                prog = self._progress.pop(job["id"], None)
                                if isinstance(prog, dict) and prog.get("phase") and prog.get("phase") != "complete":
                                    last_stage = str(prog["phase"])
                if self.store.job_state(job["id"]) == "cancelled":
                    return
                self._complete(
                    job,
                    result,
                    requested_quality=requested_quality,
                    attempt_quality=current_quality,
                )
                return
            except Exception as exc:
                if self.store.job_state(job["id"]) == "cancelled":
                    return
                if auto_downgrade and is_codec_unavailable_error(exc, code=getattr(exc, "code", None)):
                    attempted.add(current_quality)
                    next_quality = next_fallback_quality(
                        current_quality, attempted=attempted, settings=base_settings
                    )
                    if next_quality:
                        LOGGER.warning(
                            "Job %s: %s unavailable (%s); retrying with %s",
                            job["id"],
                            current_quality,
                            exc,
                            next_quality,
                        )
                        current_quality = next_quality
                        continue
                self._fail(job, exc, stage=last_stage)
                return

    def _complete(self, job, result, requested_quality=None, attempt_quality=None):
        artifacts = result.get("artifacts", []) if isinstance(result, dict) else []
        published = [
            str(item.get("path") or item.get("final_path") or "")
            for item in artifacts
            if isinstance(item, dict)
        ]
        skipped_raw = result.get("skipped") if isinstance(result, dict) else None
        skipped_names = (
            [str(item) for item in skipped_raw if item]
            if isinstance(skipped_raw, list)
            else []
        )
        skipped_existing = int(
            (result.get("skipped_existing") if isinstance(result, dict) else 0) or 0
        )
        if isinstance(skipped_raw, int) and not isinstance(skipped_raw, bool):
            skipped_existing = max(skipped_existing, skipped_raw)
        completed_count = (
            int(result["completed"] or 0)
            if isinstance(result, dict)
            and "completed" in result
            and result["completed"] is not None
            else None
        )
        already_exists = (
            not published
            and completed_count in (None, 0)
            and (bool(skipped_names) or skipped_existing > 0)
        )
        root = music_dir().resolve()
        verified = bool(published) and all(
            path and Path(path).resolve().is_relative_to(root)
            and Path(path).is_file() and Path(path).stat().st_size > 0
            for path in published
        )
        if not verified and not already_exists:
            msg = "The bridge did not report a published audio file that could be verified."
            if isinstance(result, dict):
                diag = (
                    f"completed={result.get('completed')!r}, "
                    f"skipped={result.get('skipped')!r}, "
                    f"skipped_existing={result.get('skipped_existing')!r}, "
                    f"keys={sorted(str(k) for k in result.keys())!r}"
                )
            else:
                diag = f"Result type: {type(result).__name__}"
            self.store.finish_job(
                job["id"],
                False,
                msg,
                error_details={
                    "message": msg,
                    "code": "verification_failed",
                    "type": "VerificationError",
                    "stage": "verification",
                    "retryable": False,
                    "attempt": job.get("attempts"),
                    "timestamp": time.time(),
                    "details": f"Reported artifacts: {published!r}\n{diag}",
                },
            )
            return
        req_obj = job.get("request") or {}
        req_quality = requested_quality or normalize_quality(
            req_obj.get("quality", "ALAC"), req_obj.get("settings")
        )
        res_actual = result.get("actual_quality") if isinstance(result, dict) else None
        actual_quality = res_actual or attempt_quality or req_quality
        downgraded_from = (
            (result.get("downgraded_from") if isinstance(result, dict) else None)
            or (req_quality if actual_quality != req_quality else None)
        )
        quality_info = {
            "requested_quality": req_quality,
            "actual_quality": actual_quality,
            "downgraded_from": downgraded_from,
        }
        if already_exists:
            quality_info["already_exists"] = True
            quality_info["status_note"] = "Already exists"
        if skipped_names or skipped_existing > 0:
            if skipped_names:
                quality_info["skipped"] = skipped_names
            quality_info["skipped_count"] = len(skipped_names) or skipped_existing
        self.store.finish_job(
            job["id"],
            True,
            quality_info=quality_info,
        )

    @staticmethod
    def _is_missing_or_not_found(exc) -> bool:
        code = getattr(exc, "code", "") or ""
        if is_codec_unavailable_error(exc, code=code):
            return False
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

    def _fail(self, job, exc, stage=None):
        if self.store.job_state(job["id"]) == "cancelled":
            return
        full_msg = self._friendly_error(exc, truncate=False)
        raw_msg = str(exc)
        code = getattr(exc, "code", None)
        exc_type = type(exc).__name__
        tb_text = None
        if not isinstance(exc, BackendError):
            formatted = traceback.format_exc()
            if formatted and formatted.strip() != "NoneType: None":
                tb_text = formatted.strip()
        extra_details = getattr(exc, "details", None) or tb_text
        base_details = {
            "message": full_msg,
            "raw_message": raw_msg if raw_msg != full_msg else None,
            "code": code,
            "type": exc_type,
            "stage": stage or "download",
            "attempt": job.get("attempts"),
            "timestamp": time.time(),
            "details": extra_details,
        }
        if self._is_missing_or_not_found(exc):
            base_details["retryable"] = False
            self.store.finish_job(
                job["id"],
                False,
                self._friendly_error(exc),
                retryable=False,
                skipped=True,
                error_details=base_details,
            )
            return
        retryable = isinstance(exc, BackendError) and exc.retryable
        base_details["retryable"] = bool(retryable)
        cfg = load_settings()
        self.store.finish_job(
            job["id"],
            False,
            self._friendly_error(exc),
            retryable=retryable,
            max_attempts=cfg.get("queue-max-attempts", 3),
            retry_delay=cfg.get("queue-retry-interval", 60),
            retry_multiplier=cfg.get("queue-retry-multiplier", 2),
            error_details=base_details,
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
