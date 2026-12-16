"""Durable watch, queue, profile, and delivery state for the web service."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from web.track_filters import (
    canonical_song_url,
    classify_track_version,
    evaluate_track,
    filter_flags_from_settings,
    normalize_song_identity,
    track_metadata_fields,
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_json_dict(raw):
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _profile(settings):
    profile = {
        key: value
        for key, value in settings.items()
        if key not in {
            "applemusicdecrypt-api-key",
            "media-user-token",
            "wrapper-v2-url",
            "applemusicdecrypt-url",
            "watch-quality",
        }
    }
    profile["quality"] = settings.get("watch-quality") or settings.get("quality") or "ALAC"
    return profile


def _track_dedupe_key(track_id, settings):
    return hashlib.sha256(
        f"{track_id}\0{_json(_profile(settings))}".encode("utf-8")
    ).hexdigest()


MAX_JOB_ATTEMPTS = 3
SCHEMA_VERSION = 2


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version < 1:
                    self._migrate_v1(connection)
                    connection.execute("PRAGMA user_version = 1")
                if version < 2:
                    self._migrate_v2(connection)
                    connection.execute("PRAGMA user_version = 2")
                self._ensure_library_index(connection)
                self._ensure_jobs_error_details(connection)
                self._ensure_jobs_result_details(connection)
                # A process killed during a bridge call must leave work restartable.
                connection.execute(
                    """UPDATE jobs SET state='pending', attempts=MAX(0,attempts-1),
                       updated=? WHERE state='running'""",
                    (time.time(),),
                )
        finally:
            connection.close()

    @staticmethod
    def _migrate_v1(db):
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS watches (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'catalog',
                name TEXT NOT NULL DEFAULT '',
                interval_seconds INTEGER NOT NULL DEFAULT 900,
                enabled INTEGER NOT NULL DEFAULT 1,
                baseline_done INTEGER NOT NULL DEFAULT 0,
                backfill_next INTEGER NOT NULL DEFAULT 0,
                next_poll REAL NOT NULL DEFAULT 0,
                last_checked REAL,
                last_error TEXT,
                settings_json TEXT NOT NULL,
                created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watch_tracks (
                watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
                track_id TEXT NOT NULL,
                track_json TEXT NOT NULL,
                first_seen REAL NOT NULL,
                delivered REAL,
                PRIMARY KEY (watch_id, track_id)
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                track_id TEXT,
                watch_id TEXT REFERENCES watches(id) ON DELETE SET NULL,
                request_json TEXT NOT NULL,
                dedupe_key TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at REAL NOT NULL,
                error TEXT,
                created REAL NOT NULL,
                updated REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(state, available_at, created);
            CREATE INDEX IF NOT EXISTS watches_due ON watches(enabled, next_poll);
            """
        )

    @staticmethod
    def _migrate_v2(db):
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                settings_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS watch_runs (
                id TEXT PRIMARY KEY,
                watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
                started_at REAL NOT NULL,
                finished_at REAL,
                status TEXT NOT NULL,
                new_count INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                error_message TEXT
            )
            """
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS watch_runs_by_watch ON watch_runs(watch_id, started_at DESC)"
        )
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(watches)").fetchall()
        }
        if "profile_id" not in columns:
            db.execute("ALTER TABLE watches ADD COLUMN profile_id TEXT REFERENCES profiles(id) ON DELETE SET NULL")

    @staticmethod
    def _ensure_library_index(db):
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS library_index (
                rel_path TEXT PRIMARY KEY,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                track_id TEXT,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL,
                codec TEXT NOT NULL DEFAULT '',
                quality_tier TEXT NOT NULL DEFAULT 'unknown',
                is_lossless INTEGER NOT NULL DEFAULT 0,
                below_lossless INTEGER NOT NULL DEFAULT 0,
                bitrate INTEGER,
                sample_rate INTEGER,
                bits_per_sample INTEGER,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS library_index_below_lossless
                ON library_index(below_lossless, quality_tier);
            """
        )

    @staticmethod
    def _ensure_jobs_error_details(db):
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "error_details_json" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN error_details_json TEXT")

    @staticmethod
    def _ensure_jobs_result_details(db):
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "result_details_json" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN result_details_json TEXT")

    # ---- Profiles ----

    @staticmethod
    def _profile_row(row):
        item = dict(row)
        item["settings"] = json.loads(item.pop("settings_json"))
        return item

    def create_profile(self, name, settings):
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Profile name is required.")
        profile_id = uuid.uuid4().hex
        now = time.time()
        with self.connect() as db:
            db.execute(
                """INSERT INTO profiles (id, name, settings_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (profile_id, clean_name, _json(settings or {}), now, now),
            )
            row = db.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
            return self._profile_row(row)

    def list_profiles(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM profiles ORDER BY name ASC, created_at ASC").fetchall()
            return [self._profile_row(row) for row in rows]

    def get_profile(self, profile_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
            return self._profile_row(row) if row else None

    def update_profile(self, profile_id, name=None, settings=None):
        now = time.time()
        with self.connect() as db:
            row = db.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
            if not row:
                return None
            new_name = row["name"] if name is None else name.strip()
            if not new_name:
                raise ValueError("Profile name is required.")
            new_settings_json = row["settings_json"] if settings is None else _json(settings)
            db.execute(
                """UPDATE profiles SET name=?, settings_json=?, updated_at=? WHERE id=?""",
                (new_name, new_settings_json, now, profile_id),
            )
            updated = db.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
            return self._profile_row(updated)

    def delete_profile(self, profile_id):
        with self.connect() as db:
            return db.execute("DELETE FROM profiles WHERE id=?", (profile_id,)).rowcount == 1

    # ---- Watches & Watch Runs ----

    def create_watch(self, url, kind, name, interval_seconds, settings, profile_id=None):
        watch_id = uuid.uuid4().hex
        now = time.time()
        with self.connect() as db:
            db.execute(
                """INSERT INTO watches
                   (id,url,kind,name,interval_seconds,next_poll,settings_json,created,profile_id)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (watch_id, url, kind, name, interval_seconds, now, _json(settings), now, profile_id),
            )
        return watch_id

    def list_watches(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM watches ORDER BY created DESC").fetchall()
            watches = []
            for row in rows:
                item = self._watch(row)
                last_run = db.execute(
                    "SELECT * FROM watch_runs WHERE watch_id=? ORDER BY started_at DESC LIMIT 1",
                    (item["id"],),
                ).fetchone()
                item["last_run"] = dict(last_run) if last_run else None
                item["next_check_at"] = item["next_poll"] if item["enabled"] else None
                watches.append(item)
            return watches

    @staticmethod
    def _watch(row):
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        if not item["enabled"]:
            item["next_poll"] = None
        item["baseline_done"] = bool(item["baseline_done"])
        item["settings"] = json.loads(item.pop("settings_json"))
        item["backfill_next"] = bool(item["backfill_next"])
        return item

    def get_watch(self, watch_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
            if not row:
                return None
            item = self._watch(row)
            last_run = db.execute(
                "SELECT * FROM watch_runs WHERE watch_id=? ORDER BY started_at DESC LIMIT 1",
                (watch_id,),
            ).fetchone()
            item["last_run"] = dict(last_run) if last_run else None
            item["next_check_at"] = item["next_poll"] if item["enabled"] else None
            return item

    def list_watch_runs(self, watch_id, limit=50):
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM watch_runs WHERE watch_id=? ORDER BY started_at DESC LIMIT ?",
                (watch_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def set_watch_enabled(self, watch_id, enabled):
        with self.connect() as db:
            return db.execute(
                "UPDATE watches SET enabled=?, next_poll=? WHERE id=?",
                (int(enabled), time.time() if enabled else 0, watch_id),
            ).rowcount == 1

    def delete_watch(self, watch_id):
        with self.connect() as db:
            db.execute("DELETE FROM watch_tracks WHERE watch_id=?", (watch_id,))
            db.execute("DELETE FROM watch_runs WHERE watch_id=?", (watch_id,))
            return db.execute("DELETE FROM watches WHERE id=?", (watch_id,)).rowcount == 1

    def request_poll(self, watch_id, backfill=False):
        with self.connect() as db:
            return db.execute(
                """UPDATE watches SET next_poll=CASE WHEN enabled=1 THEN ? ELSE -1 END,
                   backfill_next=MAX(backfill_next,?)
                   WHERE id=?""",
                (time.time(), int(backfill), watch_id),
            ).rowcount == 1

    def due_watches(self, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM watches WHERE (enabled=1 AND next_poll<=?)
                   OR (enabled=0 AND next_poll=-1) ORDER BY next_poll""",
                (now,),
            ).fetchall()
            return [self._watch(row) for row in rows]

    def _known_song_index_from_db(self, db, include_pending: bool = True):
        track_ids: set[str] = set()
        urls: set[str] = set()
        song_keys: set[tuple[str, str]] = set()

        for row in db.execute(
            "SELECT track_id, title, artist FROM library_index"
        ).fetchall():
            if row["track_id"]:
                track_ids.add(str(row["track_id"]))
            key = normalize_song_identity(row["artist"], row["title"])
            if key:
                song_keys.add(key)

        states = "('complete','pending','running')" if include_pending else "('complete')"
        for row in db.execute(
            f"SELECT track_id, request_json FROM jobs WHERE state IN {states}"
        ).fetchall():
            if row["track_id"]:
                track_ids.add(str(row["track_id"]))
            try:
                req = json.loads(row["request_json"])
            except ValueError:
                continue
            if not isinstance(req, dict):
                continue
            for tid in req.get("track_ids") or []:
                if tid is not None and str(tid).strip():
                    track_ids.add(str(tid).strip())
            req_url = req.get("url")
            # Only treat single-song URLs (not album/playlist URLs) as song-level URLs
            if req_url and ("/song/" in str(req_url) or "?i=" in str(req_url)):
                norm_url = canonical_song_url(req_url)
                if norm_url:
                    urls.add(norm_url)
            key = normalize_song_identity(req.get("artist"), req.get("title"))
            if key:
                song_keys.add(key)

        return track_ids, urls, song_keys

    def get_known_song_index(self, include_pending: bool = True) -> dict:
        """Return known track IDs, canonical song URLs, and normalized (artist, title) keys."""
        with self.connect() as db:
            track_ids, urls, song_keys = self._known_song_index_from_db(
                db, include_pending=include_pending
            )
        return {
            "track_ids": track_ids,
            "urls": urls,
            "song_keys": song_keys,
        }

    def preview_backfill(self, watch, tracks):
        """Read-only dry-run backfill preview; does not mutate DB state."""
        would_queue = []
        already_seen = []
        unmapped = []
        filtered = []
        with self.connect() as db:
            current = db.execute(
                "SELECT settings_json FROM watches WHERE id=?",
                (watch["id"],),
            ).fetchone()
            if not current:
                return {"dry_run": True, "would_queue": [], "already_seen": [], "unmapped": [], "filtered": []}
            settings = json.loads(current["settings_json"])
            flags = filter_flags_from_settings(settings, default=False)
            known_ids, known_urls, known_keys = (
                self._known_song_index_from_db(db, include_pending=True)
                if flags["prevent_duplicate_songs"]
                else (set(), set(), set())
            )
            for track in tracks:
                track_id = str(track.get("id") or "")
                if not track_id or not self._track_is_downloadable(track):
                    unmapped.append({
                        "id": track_id,
                        "name": track.get("name") or track_id,
                        "reason": "No catalog mapping",
                    })
                    continue
                ev = evaluate_track(
                    track,
                    known_track_ids=known_ids,
                    known_urls=known_urls,
                    known_song_keys=known_keys,
                    flags=flags,
                )
                if "instrumental" in ev["refuse_reasons"] or "tv_version" in ev["refuse_reasons"]:
                    filtered.append({
                        "id": track_id,
                        "name": track.get("name") or track_id,
                        "reasons": [r for r in ev["refuse_reasons"] if r != "duplicate"],
                    })
                    continue
                dedupe = _track_dedupe_key(track_id, settings)
                prior = db.execute(
                    "SELECT id, state FROM jobs WHERE dedupe_key=?", (dedupe,)
                ).fetchone()
                if prior:
                    already_seen.append({
                        "id": track_id,
                        "name": track.get("name") or track_id,
                        "url": track.get("url"),
                        "job_id": prior["id"],
                        "job_state": prior["state"],
                    })
                elif "duplicate" in ev["refuse_reasons"]:
                    already_seen.append({
                        "id": track_id,
                        "name": track.get("name") or track_id,
                        "url": track.get("url"),
                        "reason": ev["duplicate_reason"] or "duplicate",
                    })
                else:
                    would_queue.append({
                        "id": track_id,
                        "name": track.get("name") or track_id,
                        "url": track.get("url"),
                        "quality": settings.get("watch-quality", "ALAC"),
                    })
                    if flags["prevent_duplicate_songs"]:
                        known_ids.add(track_id)
                        if ev["url"]:
                            known_urls.add(ev["url"])
                        if ev["song_key"]:
                            known_keys.add(ev["song_key"])
        return {
            "dry_run": True,
            "would_queue": would_queue,
            "already_seen": already_seen,
            "unmapped": unmapped,
            "filtered": filtered,
        }

    def observe_snapshot(self, watch, tracks, now=None, started_at=None):
        """Commit a complete scan, watch run record, and its queued work atomically."""
        now = time.time() if now is None else now
        started_at = now if started_at is None else started_at
        jobs_added = 0
        duplicate_count = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT baseline_done,backfill_next,settings_json,profile_id FROM watches WHERE id=?",
                (watch["id"],),
            ).fetchone()
            if not current:
                return {"baseline": False, "queued": 0}
            baseline = bool(current["baseline_done"])
            backfill = bool(current["backfill_next"])
            settings = json.loads(current["settings_json"])
            flags = filter_flags_from_settings(settings, default=False)
            known_ids, known_urls, known_keys = (
                self._known_song_index_from_db(db, include_pending=True)
                if flags["prevent_duplicate_songs"]
                else (set(), set(), set())
            )
            enqueue_all = backfill
            unmapped = 0
            for track in tracks:
                track_id = str(track.get("id") or "")
                if not track_id or not self._track_is_downloadable(track):
                    unmapped += 1
                    continue
                previous = db.execute(
                    "SELECT 1 FROM watch_tracks WHERE watch_id=? AND track_id=?",
                    (watch["id"], track_id),
                ).fetchone()
                if not previous:
                    db.execute(
                        """INSERT INTO watch_tracks
                           (watch_id,track_id,track_json,first_seen)
                           VALUES (?,?,?,?)""",
                        (watch["id"], track_id, _json(track), now),
                    )
                if not baseline and not backfill:
                    continue
                if previous and not enqueue_all:
                    duplicate_count += 1
                    continue
                ev = evaluate_track(
                    track,
                    known_track_ids=known_ids,
                    known_urls=known_urls,
                    known_song_keys=known_keys,
                    flags=flags,
                )
                if "instrumental" in ev["refuse_reasons"] or "tv_version" in ev["refuse_reasons"]:
                    continue
                if "duplicate" in ev["refuse_reasons"]:
                    duplicate_count += 1
                    continue
                title, artist = track_metadata_fields(track)
                request = {
                    "operation": "download",
                    "url": track.get("url"),
                    "quality": settings.get("watch-quality", "ALAC"),
                    "track_ids": [track_id],
                    "settings": settings,
                }
                if title:
                    request["title"] = title
                if artist:
                    request["artist"] = artist
                if current["profile_id"]:
                    request["profile_id"] = current["profile_id"]
                if settings.get("profile-name"):
                    request["profile_name"] = settings["profile-name"]
                dedupe = _track_dedupe_key(track_id, settings)
                cursor = db.execute(
                    """INSERT OR IGNORE INTO jobs
                       (id,track_id,watch_id,request_json,dedupe_key,state,available_at,created,updated)
                       VALUES (?,?,?,?,?,'pending',?,?,?)""",
                    (
                        uuid.uuid4().hex,
                        track_id,
                        watch["id"],
                        _json(request),
                        dedupe,
                        now,
                        now,
                        now,
                    ),
                )
                jobs_added += cursor.rowcount
                if cursor.rowcount and flags["prevent_duplicate_songs"]:
                    known_ids.add(track_id)
                    if ev["url"]:
                        known_urls.add(ev["url"])
                    if ev["song_key"]:
                        known_keys.add(ev["song_key"])
                if not cursor.rowcount:
                    duplicate_count += 1
                    prior = db.execute(
                        "SELECT state FROM jobs WHERE dedupe_key=?", (dedupe,)
                    ).fetchone()
                    if prior and prior["state"] == "complete":
                        db.execute(
                            """UPDATE watch_tracks SET delivered=COALESCE(delivered,?)
                               WHERE watch_id=? AND track_id=?""",
                            (now, watch["id"], track_id),
                        )
            error_msg = f"{unmapped} track(s) have no catalog mapping." if unmapped else None
            db.execute(
                """UPDATE watches
                   SET baseline_done=1,backfill_next=0,last_checked=?,last_error=?,
                       name=?,next_poll=? WHERE id=?""",
                (now, error_msg, watch.get("name") or "",
                 now + int(watch["interval_seconds"]), watch["id"]),
            )
            db.execute(
                """INSERT INTO watch_runs
                   (id,watch_id,started_at,finished_at,status,new_count,duplicate_count,error_count,error_message)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    uuid.uuid4().hex,
                    watch["id"],
                    started_at,
                    now,
                    "ok",
                    jobs_added,
                    duplicate_count,
                    unmapped,
                    error_msg,
                ),
            )
        return {"baseline": not baseline, "queued": jobs_added}

    @staticmethod
    def _track_is_downloadable(track):
        url = track.get("url")
        if not isinstance(url, str):
            return False
        from urllib.parse import urlsplit

        return (
            urlsplit(url).scheme == "https"
            and urlsplit(url).hostname
            in {"music.apple.com", "classical.music.apple.com", "beta.music.apple.com"}
        )

    def fail_watch_scan(self, watch_id, error, now=None, started_at=None):
        now = time.time() if now is None else now
        started_at = now if started_at is None else started_at
        msg = str(error)[:1000]
        with self.connect() as db:
            db.execute(
                """UPDATE watches SET last_error=?, next_poll=?
                   WHERE id=?""",
                (msg, now + 900, watch_id),
            )
            db.execute(
                """INSERT INTO watch_runs
                   (id,watch_id,started_at,finished_at,status,new_count,duplicate_count,error_count,error_message)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    uuid.uuid4().hex,
                    watch_id,
                    started_at,
                    now,
                    "error",
                    0,
                    0,
                    1,
                    msg,
                ),
            )

    def enqueue(self, request, dedupe_key=None, track_id=None, watch_id=None):
        now = time.time()
        job_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute(
                """INSERT INTO jobs
                   (id,track_id,watch_id,request_json,dedupe_key,state,available_at,created,updated)
                   VALUES (?,?,?,?,?,'pending',?,?,?)""",
                (
                    job_id,
                    track_id,
                    watch_id,
                    _json(request),
                    dedupe_key or f"manual:{job_id}",
                    now,
                    now,
                    now,
                ),
            )
        return job_id

    def has_active_job(self, url, quality="ALAC", profile_id=None):
        with self.connect() as db:
            rows = db.execute(
                "SELECT request_json FROM jobs WHERE state IN ('pending','running')"
            ).fetchall()
            for row in rows:
                req = _parse_json_dict(row["request_json"])
                if (
                    req.get("url") == url
                    and (req.get("quality") or "ALAC") == (quality or "ALAC")
                    and req.get("profile_id") == profile_id
                ):
                    return True
            return False

    def claim_job(self, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            while True:
                row = db.execute(
                    """SELECT * FROM jobs WHERE state='pending' AND available_at<=?
                       ORDER BY created LIMIT 1""",
                    (now,),
                ).fetchone()
                if row is None:
                    return None
                raw_req = row["request_json"]
                try:
                    parsed_req = json.loads(raw_req) if isinstance(raw_req, str) else raw_req
                except (TypeError, ValueError):
                    parsed_req = None
                if not isinstance(parsed_req, dict):
                    db.execute(
                        """UPDATE jobs
                           SET state='failed', error=?, error_details_json=?, updated=?
                           WHERE id=?""",
                        (
                            "Invalid job request payload.",
                            _json({
                                "message": "Invalid job request payload.",
                                "code": "invalid_job_request",
                                "timestamp": now,
                            }),
                            now,
                            row["id"],
                        ),
                    )
                    continue
                db.execute(
                    "UPDATE jobs SET state='running',attempts=attempts+1,updated=? WHERE id=?",
                    (now, row["id"]),
                )
                result = dict(row)
                result["attempts"] += 1
                result.pop("request_json", None)
                result["request"] = parsed_req
                return result

    def finish_job(self, job_id, success, error=None, retryable=False, skipped=False, max_attempts=MAX_JOB_ATTEMPTS, retry_delay=60, retry_multiplier=2, now=None, error_details=None, quality_info=None):
        now = time.time() if now is None else now
        try:
            limit = max(1, int(max_attempts or MAX_JOB_ATTEMPTS))
        except (TypeError, ValueError):
            limit = MAX_JOB_ATTEMPTS
        try:
            base_delay = max(10, int(retry_delay or 60))
        except (TypeError, ValueError):
            base_delay = 60
        try:
            multiplier = max(1, min(5, int(retry_multiplier or 2)))
        except (TypeError, ValueError):
            multiplier = 2
        details_json = None
        result_details_json = _json(quality_info) if success and isinstance(quality_info, dict) else None
        if not success:
            if isinstance(error_details, dict):
                payload = dict(error_details)
                payload.setdefault("message", str(error or ""))
                payload.setdefault("timestamp", now)
                details_json = _json(payload)
            elif error is not None:
                details_json = _json({"message": str(error), "timestamp": now})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT attempts,watch_id,track_id,state FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if not row or row["state"] == "cancelled":
                return
            if success:
                db.execute(
                    "UPDATE jobs SET state='complete',error=NULL,error_details_json=NULL,result_details_json=?,updated=? WHERE id=?",
                    (result_details_json, now, job_id),
                )
                if row["watch_id"] and row["track_id"]:
                    job = db.execute(
                        "SELECT dedupe_key FROM jobs WHERE id=?", (job_id,)
                    ).fetchone()
                    watches = db.execute("SELECT id,settings_json FROM watches").fetchall()
                    for watch in watches:
                        settings = json.loads(watch["settings_json"])
                        profile_key = _track_dedupe_key(row["track_id"], settings)
                        if job and profile_key == job["dedupe_key"]:
                            db.execute(
                                """UPDATE watch_tracks SET delivered=COALESCE(delivered,?)
                                   WHERE watch_id=? AND track_id=?""",
                                (now, watch["id"], row["track_id"]),
                            )
            elif skipped:
                db.execute(
                    "UPDATE jobs SET state='skipped',error=?,error_details_json=?,updated=? WHERE id=?",
                    (f"Skipped: {error}"[:1000], details_json, now, job_id),
                )
            elif retryable and row["attempts"] < limit:
                delay = min(86400, base_delay * (multiplier ** max(0, row["attempts"] - 1)))
                db.execute(
                    """UPDATE jobs SET state='pending',error=?,error_details_json=?,available_at=?,updated=?
                       WHERE id=?""",
                    (str(error)[:1000], details_json, now + delay, now, job_id),
                )
            elif retryable and row["attempts"] >= limit:
                db.execute(
                    "UPDATE jobs SET state='failed',error=?,error_details_json=?,updated=? WHERE id=?",
                    (f"Stopped after {row['attempts']} attempts: {error}"[:1000], details_json, now, job_id),
                )
            else:
                db.execute(
                    "UPDATE jobs SET state='failed',error=?,error_details_json=?,updated=? WHERE id=?",
                    (str(error)[:1000], details_json, now, job_id),
                )

    def cancel_job(self, job_id):
        with self.connect() as db:
            return db.execute(
                """UPDATE jobs SET state='cancelled',error='Cancelled by user',updated=?
                   WHERE id=? AND state IN ('pending','running')""",
                (time.time(), job_id),
            ).rowcount == 1

    def retry_job(self, job_id):
        now = time.time()
        with self.connect() as db:
            return db.execute(
                """UPDATE jobs SET state='pending',attempts=0,error=NULL,error_details_json=NULL,result_details_json=NULL,available_at=?,updated=?
                   WHERE id=? AND state IN ('failed','skipped','cancelled')""",
                (now, now, job_id),
            ).rowcount == 1

    def retry_jobs(self, job_ids):
        now = time.time()
        retried = []
        with self.connect() as db:
            for job_id in dict.fromkeys(job_ids):
                changed = db.execute(
                    """UPDATE jobs SET state='pending',attempts=0,error=NULL,error_details_json=NULL,result_details_json=NULL,available_at=?,updated=?
                       WHERE id=? AND state IN ('failed','skipped','cancelled')""",
                    (now, now, job_id),
                ).rowcount
                if changed == 1:
                    retried.append(job_id)
        return retried

    def delete_jobs(self, job_ids):
        deleted = []
        with self.connect() as db:
            for job_id in dict.fromkeys(job_ids):
                changed = db.execute(
                    """DELETE FROM jobs WHERE id=? AND state != 'running'""",
                    (job_id,),
                ).rowcount
                if changed == 1:
                    deleted.append(job_id)
        return deleted

    def cancel_pending_job(self, job_id):
        with self.connect() as db:
            return db.execute(
                """UPDATE jobs SET state='cancelled',error='Cancelled by user',updated=?
                   WHERE id=? AND state='pending'""",
                (time.time(), job_id),
            ).rowcount == 1

    @staticmethod
    def _job_row(row):
        item = dict(row)
        item["request"] = _parse_json_dict(item.pop("request_json", None))
        raw_details = item.pop("error_details_json", None)
        item["error_details"] = _parse_json_dict(raw_details) or None if raw_details else None
        raw_result_details = item.pop("result_details_json", None)
        result_details = _parse_json_dict(raw_result_details) or None if raw_result_details else None
        item["requested_quality"] = (
            (result_details or {}).get("requested_quality")
            or item["request"].get("quality")
        )
        item["actual_quality"] = (result_details or {}).get("actual_quality")
        item["downgraded_from"] = (result_details or {}).get("downgraded_from")
        item["result_details"] = result_details
        item["already_exists"] = bool((result_details or {}).get("already_exists"))
        return item

    def list_jobs(self, limit=100):
        with self.connect() as db:
            if limit is None or int(limit) <= 0:
                rows = db.execute(
                    "SELECT * FROM jobs ORDER BY created DESC"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (int(limit),)
                ).fetchall()
            return [self._job_row(row) for row in rows]

    def get_job(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return self._job_row(row) if row else None

    def get_jobs_by_ids(self, job_ids):
        unique_ids = list(dict.fromkeys(job_ids or ()))
        if not unique_ids:
            return []
        by_id = {}
        with self.connect() as db:
            for start in range(0, len(unique_ids), 500):
                chunk = unique_ids[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"SELECT * FROM jobs WHERE id IN ({placeholders})", chunk
                ).fetchall()
                for row in rows:
                    item = self._job_row(row)
                    by_id[item["id"]] = item
        return [by_id[jid] for jid in unique_ids if jid in by_id]

    @staticmethod
    def _job_matches_query(item, q_lower):
        req = item.get("request") or {}
        parts = (
            req.get("title"),
            req.get("name"),
            req.get("artist"),
            req.get("album"),
            req.get("url"),
            item.get("state"),
            item.get("error"),
            item.get("track_id"),
        )
        hay = " ".join(str(p) for p in parts if p).lower()
        return q_lower in hay

    @staticmethod
    def _tab_where(tab):
        if tab == "downloading":
            return "state='running'"
        if tab == "queued":
            return "state='pending' AND attempts=0"
        if tab == "waiting":
            return "(state='retry_waiting' OR (state='pending' AND attempts>0))"
        if tab == "complete":
            return "state='complete'"
        if tab == "errors":
            return "state IN ('failed','skipped','cancelled')"
        return None

    def job_counts(self):
        with self.connect() as db:
            row = db.execute(
                """SELECT
                       COUNT(*) AS all_count,
                       COALESCE(SUM(CASE WHEN state='running' THEN 1 ELSE 0 END), 0) AS downloading_count,
                       COALESCE(SUM(CASE WHEN state='pending' AND attempts=0 THEN 1 ELSE 0 END), 0) AS queued_count,
                       COALESCE(SUM(CASE WHEN state='retry_waiting' OR (state='pending' AND attempts>0) THEN 1 ELSE 0 END), 0) AS waiting_count,
                       COALESCE(SUM(CASE WHEN state='complete' THEN 1 ELSE 0 END), 0) AS complete_count,
                       COALESCE(SUM(CASE WHEN state IN ('failed','skipped','cancelled') THEN 1 ELSE 0 END), 0) AS errors_count
                   FROM jobs"""
            ).fetchone()
            return {
                "all": int(row["all_count"] or 0),
                "downloading": int(row["downloading_count"] or 0),
                "queued": int(row["queued_count"] or 0),
                "waiting": int(row["waiting_count"] or 0),
                "complete": int(row["complete_count"] or 0),
                "errors": int(row["errors_count"] or 0),
            }

    def query_jobs(self, limit=50, offset=0, tab="all", query=None):
        clean_tab = tab if tab in {"all", "downloading", "queued", "waiting", "complete", "errors"} else "all"
        clean_limit = max(0, int(limit or 0))
        clean_offset = max(0, int(offset or 0))
        q_lower = (query or "").strip().lower()

        if q_lower:
            with self.connect() as db:
                rows = db.execute("SELECT * FROM jobs ORDER BY created DESC").fetchall()
            matched = []
            for row in rows:
                item = self._job_row(row)
                if self._job_matches_query(item, q_lower):
                    matched.append(item)
            downloading = [j for j in matched if j["state"] == "running"]
            queued = [j for j in matched if j["state"] == "pending" and int(j.get("attempts") or 0) == 0]
            waiting = [j for j in matched if j["state"] == "retry_waiting" or (j["state"] == "pending" and int(j.get("attempts") or 0) > 0)]
            complete = [j for j in matched if j["state"] == "complete"]
            errors = [j for j in matched if j["state"] in {"failed", "skipped", "cancelled"}]
            counts = {
                "all": len(matched),
                "downloading": len(downloading),
                "queued": len(queued),
                "waiting": len(waiting),
                "complete": len(complete),
                "errors": len(errors),
            }
            if clean_tab == "all":
                main_all = downloading + queued + complete
                err_all = waiting + errors
                jobs_slice = main_all[clean_offset:clean_offset + clean_limit] if clean_limit > 0 else main_all[clean_offset:]
                err_slice = err_all[clean_offset:clean_offset + clean_limit] if clean_limit > 0 else err_all[clean_offset:]
                return {
                    "jobs": jobs_slice,
                    "error_jobs": err_slice,
                    "counts": counts,
                    "main_total": len(main_all),
                    "error_total": len(err_all),
                    "total": counts["all"],
                }
            bucket_map = {
                "downloading": downloading,
                "queued": queued,
                "waiting": waiting,
                "complete": complete,
                "errors": errors,
            }
            bucket = bucket_map[clean_tab]
            jobs_slice = bucket[clean_offset:clean_offset + clean_limit] if clean_limit > 0 else bucket[clean_offset:]
            return {
                "jobs": jobs_slice,
                "error_jobs": [],
                "counts": counts,
                "main_total": len(bucket) if clean_tab in {"downloading", "queued", "complete"} else 0,
                "error_total": len(bucket) if clean_tab in {"waiting", "errors"} else 0,
                "total": len(bucket),
            }

        counts = self.job_counts()
        with self.connect() as db:
            if clean_tab == "all":
                main_where = "(state IN ('running','complete') OR (state='pending' AND attempts=0))"
                main_order = "CASE WHEN state='running' THEN 0 WHEN state='pending' THEN 1 ELSE 2 END, created DESC"
                err_where = "(state IN ('retry_waiting','failed','skipped','cancelled') OR (state='pending' AND attempts>0))"
                err_order = "CASE WHEN state='retry_waiting' OR (state='pending' AND attempts>0) THEN 0 ELSE 1 END, created DESC"
                if clean_limit > 0:
                    main_rows = db.execute(
                        f"SELECT * FROM jobs WHERE {main_where} ORDER BY {main_order} LIMIT ? OFFSET ?",
                        (clean_limit, clean_offset),
                    ).fetchall()
                    err_rows = db.execute(
                        f"SELECT * FROM jobs WHERE {err_where} ORDER BY {err_order} LIMIT ? OFFSET ?",
                        (clean_limit, clean_offset),
                    ).fetchall()
                else:
                    main_rows = db.execute(
                        f"SELECT * FROM jobs WHERE {main_where} ORDER BY {main_order} LIMIT -1 OFFSET ?",
                        (clean_offset,),
                    ).fetchall()
                    err_rows = db.execute(
                        f"SELECT * FROM jobs WHERE {err_where} ORDER BY {err_order} LIMIT -1 OFFSET ?",
                        (clean_offset,),
                    ).fetchall()
                return {
                    "jobs": [self._job_row(r) for r in main_rows],
                    "error_jobs": [self._job_row(r) for r in err_rows],
                    "counts": counts,
                    "main_total": counts["downloading"] + counts["queued"] + counts["complete"],
                    "error_total": counts["waiting"] + counts["errors"],
                    "total": counts["all"],
                }

            where = self._tab_where(clean_tab)
            if clean_limit > 0:
                rows = db.execute(
                    f"SELECT * FROM jobs WHERE {where} ORDER BY created DESC LIMIT ? OFFSET ?",
                    (clean_limit, clean_offset),
                ).fetchall()
            else:
                rows = db.execute(
                    f"SELECT * FROM jobs WHERE {where} ORDER BY created DESC LIMIT -1 OFFSET ?",
                    (clean_offset,),
                ).fetchall()
            tab_total = counts[clean_tab]
            return {
                "jobs": [self._job_row(r) for r in rows],
                "error_jobs": [],
                "counts": counts,
                "main_total": tab_total if clean_tab in {"downloading", "queued", "complete"} else 0,
                "error_total": tab_total if clean_tab in {"waiting", "errors"} else 0,
                "total": tab_total,
            }

    def list_job_ids(self, tab="all", query=None):
        clean_tab = tab if tab in {"all", "downloading", "queued", "waiting", "complete", "errors"} else "all"
        q_lower = (query or "").strip().lower()
        with self.connect() as db:
            if q_lower:
                rows = db.execute("SELECT id, track_id, state, error, attempts, request_json FROM jobs ORDER BY created DESC").fetchall()
                result = []
                for row in rows:
                    item = {
                        "id": row["id"],
                        "track_id": row["track_id"],
                        "state": row["state"],
                        "error": row["error"],
                        "attempts": row["attempts"],
                        "request": _parse_json_dict(row["request_json"]),
                    }
                    if not self._job_matches_query(item, q_lower):
                        continue
                    if clean_tab == "downloading" and item["state"] != "running":
                        continue
                    if clean_tab == "queued" and not (item["state"] == "pending" and int(item["attempts"] or 0) == 0):
                        continue
                    if clean_tab == "waiting" and not (item["state"] == "retry_waiting" or (item["state"] == "pending" and int(item["attempts"] or 0) > 0)):
                        continue
                    if clean_tab == "complete" and item["state"] != "complete":
                        continue
                    if clean_tab == "errors" and item["state"] not in {"failed", "skipped", "cancelled"}:
                        continue
                    result.append((item["id"], item["state"]))
                return result
            where = self._tab_where(clean_tab)
            sql = f"SELECT id, state FROM jobs WHERE {where} ORDER BY created DESC" if where else "SELECT id, state FROM jobs ORDER BY created DESC"
            return [(row["id"], row["state"]) for row in db.execute(sql).fetchall()]

    def pending_count(self):
        with self.connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM jobs WHERE state IN ('pending','running')"
            ).fetchone()[0]

    def job_state(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
            return row["state"] if row else None

    # ---- Library Index ----

    def get_library_index_map(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM library_index").fetchall()
            result = {}
            for row in rows:
                item = dict(row)
                item["is_lossless"] = bool(item["is_lossless"])
                item["below_lossless"] = bool(item["below_lossless"])
                result[item["rel_path"]] = item
            return result

    def sync_library_index(self, upserts, missing_paths=(), rebuild=False):
        now = time.time()
        with self.connect() as db:
            if rebuild:
                db.execute("DELETE FROM library_index")
            elif missing_paths:
                db.executemany(
                    "DELETE FROM library_index WHERE rel_path=?",
                    [(rel_path,) for rel_path in missing_paths],
                )
            if upserts:
                db.executemany(
                    """INSERT INTO library_index (
                           rel_path, mtime_ns, size_bytes, track_id, title, artist, album,
                           codec, quality_tier, is_lossless, below_lossless,
                           bitrate, sample_rate, bits_per_sample, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(rel_path) DO UPDATE SET
                           mtime_ns=excluded.mtime_ns,
                           size_bytes=excluded.size_bytes,
                           track_id=excluded.track_id,
                           title=excluded.title,
                           artist=excluded.artist,
                           album=excluded.album,
                           codec=excluded.codec,
                           quality_tier=excluded.quality_tier,
                           is_lossless=excluded.is_lossless,
                           below_lossless=excluded.below_lossless,
                           bitrate=excluded.bitrate,
                           sample_rate=excluded.sample_rate,
                           bits_per_sample=excluded.bits_per_sample,
                           updated_at=excluded.updated_at""",
                    [
                        (
                            entry["rel_path"],
                            int(entry["mtime_ns"]),
                            int(entry["size_bytes"]),
                            entry.get("track_id"),
                            entry["title"],
                            entry["artist"],
                            entry["album"],
                            entry.get("codec") or "",
                            entry.get("quality_tier") or "unknown",
                            int(bool(entry.get("is_lossless"))),
                            int(bool(entry.get("below_lossless"))),
                            entry.get("bitrate"),
                            entry.get("sample_rate"),
                            entry.get("bits_per_sample"),
                            now,
                        )
                        for entry in upserts
                    ],
                )

    def clear_library_index(self):
        with self.connect() as db:
            db.execute("DELETE FROM library_index")

    def get_catalog_status(self):
        """Return downloaded and watchlisted track IDs, canonical keys, and URLs."""
        from urllib.parse import parse_qsl, urlsplit

        def normalize_url(url):
            raw = str(url or "").strip()
            if not raw:
                return ""
            parts = urlsplit(raw)
            if not parts.scheme or not parts.netloc:
                return raw.rstrip("/")
            query = [(k, v) for k, v in parse_qsl(parts.query) if k == "i"]
            qs = f"?{query[0][0]}={query[0][1]}" if query else ""
            return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}{qs}"

        def catalog_key(url):
            raw = str(url or "").strip()
            if not raw:
                return None
            parts = urlsplit(raw)
            query = dict(parse_qsl(parts.query))
            if query.get("i"):
                return f"song:{query['i']}"
            segs = [s for s in parts.path.split("/") if s]
            for idx, seg in enumerate(segs):
                if seg in ("album", "playlist", "song", "music-video"):
                    item_id = segs[-1]
                    if idx + 1 < len(segs) and item_id:
                        return f"{seg}:{item_id}"
            return None

        downloaded_track_ids = set()
        downloaded_keys = set()
        downloaded_urls = set()
        watchlisted_keys = set()
        watchlisted_urls = set()
        watchlisted_track_ids = set()

        with self.connect() as db:
            for row in db.execute(
                "SELECT DISTINCT track_id FROM library_index WHERE track_id IS NOT NULL AND track_id != ''"
            ).fetchall():
                downloaded_track_ids.add(str(row["track_id"]))

            for row in db.execute(
                "SELECT track_id, request_json FROM jobs WHERE state='complete'"
            ).fetchall():
                if row["track_id"]:
                    tid = str(row["track_id"])
                    downloaded_track_ids.add(tid)
                    downloaded_keys.add(f"song:{tid}")
                try:
                    req = json.loads(row["request_json"])
                except ValueError:
                    req = {}
                for tid in req.get("track_ids") or []:
                    if tid:
                        s_tid = str(tid)
                        downloaded_track_ids.add(s_tid)
                        downloaded_keys.add(f"song:{s_tid}")
                url = req.get("url")
                if url:
                    norm = normalize_url(url)
                    if norm:
                        downloaded_urls.add(norm)
                    key = catalog_key(url)
                    if key:
                        downloaded_keys.add(key)
                        if key.startswith("song:"):
                            downloaded_track_ids.add(key.split(":", 1)[1])

            for row in db.execute("SELECT url FROM watches").fetchall():
                url = row["url"]
                norm = normalize_url(url)
                if norm:
                    watchlisted_urls.add(norm)
                key = catalog_key(url)
                if key:
                    watchlisted_keys.add(key)

            for row in db.execute("SELECT DISTINCT track_id FROM watch_tracks").fetchall():
                if row["track_id"]:
                    tid = str(row["track_id"])
                    watchlisted_track_ids.add(tid)
                    watchlisted_keys.add(f"song:{tid}")

        return {
            "downloaded_track_ids": sorted(downloaded_track_ids),
            "downloaded_keys": sorted(downloaded_keys),
            "downloaded_urls": sorted(downloaded_urls),
            "watchlisted_keys": sorted(watchlisted_keys),
            "watchlisted_urls": sorted(watchlisted_urls),
            "watchlisted_track_ids": sorted(watchlisted_track_ids),
        }

