import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.router.common import validate_request
from backend.shared.tagging import SharedTagger
from web import apple
from web.service import WebService, check_music_dir, is_quiet_hours, validate_webhook_url
from web.store import Store


class PlaylistSnapshotTests(unittest.TestCase):
    def test_artist_discography_paginates_and_deduplicates_views(self):
        first = {"id": "1", "type": "albums", "attributes": {"name": "First"}}
        second = {"id": "2", "type": "albums", "attributes": {"name": "Second"}}
        page = {"data": [{
            "views": {"full-albums": {"data": [first],
                                     "next": "/v1/catalog/us/artists/123/view/full-albums?offset=1"}},
            "relationships": {"albums": {"data": [first]}},
        }]}
        with patch.object(apple, "_catalog_get", side_effect=[page, {"data": [second]}]) as get:
            self.assertEqual([x["name"] for x in apple.artist_discography("123")], ["First", "Second"])
            get.assert_called_with("artists/123/view/full-albums", "us", {"offset": "1"})

    def test_paginated_snapshot_and_incomplete_second_page(self):
        next_page = "/v1/catalog/us/playlists/pl.example/tracks?offset=1"
        initial = {"data": [{"relationships": {"tracks": {
            "data": [{"id": "1", "type": "songs"}], "next": next_page,
        }}}]}
        url = "https://music.apple.com/us/playlist/name/pl.example"
        with patch.object(apple, "_catalog_get", side_effect=[
            initial, {"data": [{"id": "2", "type": "songs"}]},
        ]) as get:
            _, tracks = apple._snapshot_public(url)
            self.assertEqual([track["id"] for track in tracks], ["1", "2"])
            get.assert_called_with("playlists/pl.example/tracks", "us", {"offset": "1"})
        with patch.object(apple, "_catalog_get", side_effect=[initial, {}]):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                apple._snapshot_public(url)

    def test_library_tracks_use_explicit_catalog_mapping(self):
        item = {"id": "i.private", "type": "library-songs", "attributes": {}}
        self.assertIsNone(apple._track(item)["url"])
        item["attributes"]["playParams"] = {"catalogId": "123"}
        self.assertEqual(apple._track(item)["id"], "123")

    def test_authenticated_playlist_listing_reads_all_pages(self):
        api = AsyncMock()
        api.get_library_playlists.return_value = {
            "data": [{"id": "p.first"}], "next": "/v1/me/library/playlists?offset=1",
        }
        api.get_extended_api_data.return_value = {"data": [{"id": "p.second"}]}
        with patch.object(apple, "_read_library", side_effect=lambda _, read: asyncio.run(read(api))):
            playlists = apple.library_playlists({"wrapper": "wrapper-v2"})
        self.assertEqual([item["id"] for item in playlists], ["p.first", "p.second"])

    def test_favorites_requires_an_administrator_verified_id(self):
        settings = {"wrapper": "wrapper-v2"}
        with patch.dict(os.environ, {"APMYX_VERIFIED_FAVORITE_PLAYLIST_ID": ""}):
            self.assertFalse(apple.favorite_songs_availability(settings)["available"])
        with patch.dict(os.environ, {"APMYX_VERIFIED_FAVORITE_PLAYLIST_ID": "p.verified"}):
            self.assertTrue(apple.favorite_songs_availability(settings)["available"])


class PublicationTests(unittest.TestCase):
    def test_paused_watch_can_be_checked_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            watch_id = store.create_watch("url", "catalog", "name", 900, {})
            store.set_watch_enabled(watch_id, False)
            self.assertEqual(store.due_watches(), [])
            store.request_poll(watch_id)
            watch, = store.due_watches()
            self.assertIsNone(watch["next_poll"])
            store.observe_snapshot(watch, [])
            self.assertEqual(store.due_watches(), [])

    def test_missing_mount_and_failed_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                with self.assertRaisesRegex(OSError, "missing"):
                    check_music_dir()
                root.mkdir()
                service = WebService(
                    Store(Path(tmp) / "state.sqlite3"),
                    bridge_runner=lambda _: {"artifacts": [{"path": str(root / "absent.m4a")}]},
                )
                job_id = service.store.enqueue({})
                service._run_job(service.store.claim_job())
                self.assertEqual(service.store.job_state(job_id), "failed")

    def test_already_exists_skipped_completes_without_verification_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                store = Store(Path(tmp) / "state.sqlite3")
                watch_id = store.create_watch("https://music.apple.com/jp/playlist/mix/pl.1", "catalog", "Mix", 900, {})
                store.request_poll(watch_id, backfill=True)
                store.observe_snapshot(
                    store.get_watch(watch_id),
                    [{"id": "1845769678", "name": "SKAVLA", "url": "https://music.apple.com/jp/album/skavla/1845769674?i=1845769678"}],
                )
                service = WebService(
                    store,
                    bridge_runner=lambda _: {
                        "completed": 0,
                        "skipped": ["SKAVLA"],
                        "artifacts": [],
                        "requested_quality": "ALAC",
                        "actual_quality": "ALAC",
                    },
                )
                job = store.claim_job()
                service._run_job(job)
                saved = store.get_job(job["id"])
                self.assertEqual(saved["state"], "complete")
                self.assertIsNone(saved["error"])
                self.assertTrue(saved["already_exists"])
                self.assertEqual(saved["result_details"]["skipped"], ["SKAVLA"])
                self.assertEqual(saved["result_details"]["status_note"], "Already exists")

                # Legacy-style skipped_existing result without skipped list
                legacy_job_id = store.enqueue({"url": "https://music.apple.com/jp/song/1", "quality": "ALAC"})
                service_legacy = WebService(
                    store,
                    bridge_runner=lambda _: {
                        "Success": 1,
                        "Error": 0,
                        "skipped_existing": 1,
                        "artifacts": [],
                    },
                )
                service_legacy._run_job(store.claim_job())
                legacy_saved = store.get_job(legacy_job_id)
                self.assertEqual(legacy_saved["state"], "complete")
                self.assertTrue(legacy_saved["already_exists"])
                self.assertEqual(legacy_saved["result_details"]["skipped_count"], 1)

    def test_empty_artifacts_without_skip_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            outside = Path(tmp) / "outside.m4a"
            outside.write_bytes(b"audio")
            empty_file = root / "empty.m4a"
            empty_file.write_bytes(b"")
            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                for payload in (
                    {"artifacts": []},
                    {"completed": 1, "skipped": ["Track"], "artifacts": []},
                    {"artifacts": [{"path": str(outside)}]},
                    {"artifacts": [{"path": str(empty_file)}]},
                ):
                    store = Store(Path(tmp) / f"state-{id(payload)}.sqlite3")
                    service = WebService(store, bridge_runner=lambda _, p=payload: p)
                    job_id = store.enqueue({})
                    service._run_job(store.claim_job())
                    saved = store.get_job(job_id)
                    self.assertEqual(saved["state"], "failed")
                    self.assertEqual(saved["error_details"]["code"], "verification_failed")
                    details = saved["error_details"]["details"]
                    self.assertIn("Reported artifacts:", details)
                    self.assertIn("completed=", details)
                    self.assertIn("skipped=", details)
                    self.assertIn("skipped_existing=", details)
                    self.assertIn("keys=", details)

    def test_integer_skipped_completes_as_already_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                store = Store(Path(tmp) / "state.sqlite3")
                service = WebService(
                    store,
                    bridge_runner=lambda _: {
                        "completed": 0,
                        "skipped": 1,
                        "artifacts": [],
                    },
                )
                job_id = store.enqueue({"url": "https://music.apple.com/jp/album/worth-it/6801521468?i=6801521469", "quality": "ALAC"})
                service._run_job(store.claim_job())
                saved = store.get_job(job_id)
                self.assertEqual(saved["state"], "complete")
                self.assertIsNone(saved["error"])
                self.assertTrue(saved["already_exists"])
                self.assertEqual(saved["result_details"]["status_note"], "Already exists")
                self.assertEqual(saved["result_details"]["skipped_count"], 1)

    def test_verification_failed_details_include_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                store = Store(Path(tmp) / "state-dict.sqlite3")
                service = WebService(
                    store,
                    bridge_runner=lambda _: {
                        "completed": 1,
                        "skipped": 0,
                        "skipped_existing": 0,
                        "artifacts": [],
                        "extra": True,
                    },
                )
                job_id = store.enqueue({})
                service._run_job(store.claim_job())
                saved = store.get_job(job_id)
                self.assertEqual(saved["state"], "failed")
                self.assertEqual(saved["error_details"]["code"], "verification_failed")
                details = saved["error_details"]["details"]
                self.assertIn("Reported artifacts: []", details)
                self.assertIn("completed=1", details)
                self.assertIn("skipped=0", details)
                self.assertIn("skipped_existing=0", details)
                self.assertIn("keys=['artifacts', 'completed', 'extra', 'skipped', 'skipped_existing']", details)

                store_non_dict = Store(Path(tmp) / "state-nondict.sqlite3")
                service_non_dict = WebService(store_non_dict, bridge_runner=lambda _: ["unexpected"])
                job_id2 = store_non_dict.enqueue({})
                service_non_dict._run_job(store_non_dict.claim_job())
                saved2 = store_non_dict.get_job(job_id2)
                self.assertEqual(saved2["state"], "failed")
                self.assertEqual(saved2["error_details"]["code"], "verification_failed")
                self.assertIn("Reported artifacts: []", saved2["error_details"]["details"])
                self.assertIn("Result type: list", saved2["error_details"]["details"])

    def test_worth_it_end_to_end_validate_tagger_and_service_paths(self):
        url = "https://music.apple.com/jp/album/worth-it/6801521468?i=6801521469"
        stub_track = {
            "id": "6801521469",
            "type": "songs",
            "attributes": {
                "name": "Worth it",
                "artistName": "ReGLOSS",
                "albumName": "Worth it",
                "genreNames": ["J-Pop"],
                "trackNumber": 1,
                "discNumber": 1,
                "releaseDate": "2026-01-01",
                "isrc": "JP0000000001",
            },
            "relationships": {"artists": {"data": [{"id": "1700000001"}]}},
        }
        stub_album = {
            "id": "6801521468",
            "type": "albums",
            "attributes": {
                "name": "Worth it",
                "artistName": "ReGLOSS",
                "trackCount": 1,
                "releaseDate": "2026-01-01",
                "recordLabel": "cover corp.",
                "copyright": "cover corp.",
            },
            "relationships": {
                "tracks": {"data": [{"id": "6801521469", "attributes": {"discNumber": 1}}]}
            },
        }
        stub_m3u8 = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-alac",NAME="ALAC"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=1411200,AUDIO="audio-alac"\n'
            "alac_stream.m3u8\n"
        )

        class _FakeMP4:
            def __init__(self, path):
                self.path = path
                self.tags = {}
                self.saved = False

            def add_tags(self):
                self.tags = {}

            def save(self):
                self.saved = True

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            alac_dir = root / "ALAC"
            aac_dir = root / "AAC"
            atmos_dir = root / "Atmos"
            mv_dir = root / "Music Videos"
            for folder in (alac_dir, aac_dir, atmos_dir, mv_dir):
                folder.mkdir(parents=True)

            out_file = alac_dir / "ReGLOSS" / "Worth it (2026)" / "01. Worth it.m4a"
            out_file.parent.mkdir(parents=True)
            out_file.write_bytes(b"ftypM4A dummy audio")

            base_settings = {
                "alac-save-folder": str(alac_dir),
                "aac-save-folder": str(aac_dir),
                "atmos-save-folder": str(atmos_dir),
                "mv-save-folder": str(mv_dir),
                "embed-cover": False,
                "save-cover-file": False,
                "embed-lrc": False,
                "save-lrc-file": False,
            }

            with patch.dict(os.environ, {"APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}), patch(
                "backend.shared.tagging.MP4", _FakeMP4
            ):
                # 1) Published-artifact path
                store = Store(Path(tmp) / "state-e2e.sqlite3")

                def publish_runner(attempt_req):
                    self.assertIn("audio-alac", stub_m3u8)
                    validated = validate_request(
                        {"version": 1, "operation": "download", **attempt_req}
                    )
                    tagger = SharedTagger(validated)
                    receipt = tagger.tag(
                        {
                            "version": 1,
                            "path": str(out_file),
                            "track": stub_track,
                            "album": stub_album,
                        }
                    )
                    return {
                        "completed": 1,
                        "skipped": 0,
                        "artifacts": [receipt],
                        "requested_quality": validated["quality"],
                        "actual_quality": validated["quality"],
                    }

                service_pub = WebService(store, bridge_runner=publish_runner)
                pub_job_id = store.enqueue(
                    {
                        "operation": "download",
                        "url": url,
                        "quality": "ALAC",
                        "track_ids": ["6801521469"],
                        "settings": base_settings,
                    }
                )
                service_pub._run_job(store.claim_job())
                pub_saved = store.get_job(pub_job_id)
                self.assertEqual(pub_saved["state"], "complete")
                self.assertIsNone(pub_saved["error"])
                self.assertFalse(pub_saved["already_exists"])
                self.assertEqual(pub_saved["result_details"]["actual_quality"], "ALAC")

                # 2) Skipped-existing path (integer skipped count)
                def skipped_runner(attempt_req):
                    validated = validate_request(
                        {"version": 1, "operation": "download", **attempt_req}
                    )
                    self.assertTrue(out_file.is_file())
                    return {
                        "completed": 0,
                        "skipped": 1,
                        "artifacts": [],
                        "requested_quality": validated["quality"],
                        "actual_quality": validated["quality"],
                    }

                service_skip = WebService(store, bridge_runner=skipped_runner)
                skip_job_id = store.enqueue(
                    {
                        "operation": "download",
                        "url": url,
                        "quality": "ALAC",
                        "track_ids": ["6801521469"],
                        "settings": base_settings,
                    }
                )
                service_skip._run_job(store.claim_job())
                skip_saved = store.get_job(skip_job_id)
                self.assertEqual(skip_saved["state"], "complete")
                self.assertIsNone(skip_saved["error"])
                self.assertTrue(skip_saved["already_exists"])
                self.assertEqual(skip_saved["result_details"]["status_note"], "Already exists")
                self.assertEqual(skip_saved["result_details"]["skipped_count"], 1)

    def test_expired_session_is_labeled(self):
        self.assertIn("Authentication required", WebService._friendly_error(RuntimeError("401")))


class AutomationP2Tests(unittest.TestCase):
    def test_quiet_hours_timezone_window_pauses_job_claims(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        # Overnight window: 23:00 -> 07:00 UTC
        cfg_utc = {
            "quiet-hours-enabled": True,
            "quiet-hours-start": "23:00",
            "quiet-hours-end": "07:00",
            "quiet-hours-tz": "UTC",
        }
        in_night = datetime(2026, 12, 12, 23, 30, tzinfo=ZoneInfo("UTC")).timestamp()
        in_morning = datetime(2026, 12, 12, 6, 59, tzinfo=ZoneInfo("UTC")).timestamp()
        outside = datetime(2026, 12, 13, 7, 0, tzinfo=ZoneInfo("UTC")).timestamp()
        self.assertTrue(is_quiet_hours(cfg_utc, now=in_night))
        self.assertTrue(is_quiet_hours(cfg_utc, now=in_morning))
        self.assertFalse(is_quiet_hours(cfg_utc, now=outside))

        # Same-day window in Asia/Bangkok (UTC+7): 09:00 -> 17:00
        cfg_bkk = {
            "quiet-hours-enabled": True,
            "quiet-hours-start": "09:00",
            "quiet-hours-end": "17:00",
            "quiet-hours-tz": "Asia/Bangkok",
        }
        # 10:00 Bangkok == 03:00 UTC
        bkk_10am = datetime(2026, 12, 11, 3, 0, tzinfo=ZoneInfo("UTC")).timestamp()
        bkk_6pm = datetime(2026, 12, 11, 11, 0, tzinfo=ZoneInfo("UTC")).timestamp()
        self.assertTrue(is_quiet_hours(cfg_bkk, now=bkk_10am))
        self.assertFalse(is_quiet_hours(cfg_bkk, now=bkk_6pm))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            state = Path(tmp) / "state"
            state.mkdir()
            with patch.dict(os.environ, {"APMYX_DATA_DIR": str(state), "APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                from web.service import save_settings

                save_settings(cfg_utc)
                claimed = []
                service = WebService(
                    Store(state / "state.sqlite3"),
                    bridge_runner=lambda req: claimed.append(req) or {"artifacts": []},
                )
                job_id = service.store.enqueue({"url": "https://music.apple.com/us/song/1/1"})
                with service.store.connect() as db:
                    db.execute("UPDATE jobs SET available_at=? WHERE id=?", (in_night - 10, job_id))
                # During quiet hours: job is NOT claimed
                service._step(now=in_night)
                self.assertEqual(claimed, [])
                self.assertEqual(service.store.job_state(job_id), "pending")

                # Outside quiet hours: job IS claimed
                service._step(now=outside)
                for _ in range(50):
                    if claimed:
                        break
                    time.sleep(0.02)
                self.assertEqual(len(claimed), 1)

    def test_overlapping_watch_scan_guard_prevents_concurrent_scans(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            watch_id = store.create_watch("https://music.apple.com/us/playlist/mix/pl.1", "catalog", "Mix", 900, {})
            watch = store.get_watch(watch_id)

            entered = threading.Event()
            release = threading.Event()
            calls = []

            def slow_snapshot(_w):
                calls.append(1)
                entered.set()
                release.wait(timeout=2)
                return {"attributes": {"name": "Mix"}}, []

            service = WebService(store, catalog_snapshot=slow_snapshot)
            t = threading.Thread(target=service._scan_watch, args=(watch,))
            t.start()
            self.assertTrue(entered.wait(timeout=2))
            # Overlapping scan for the same watch_id must be skipped
            self.assertFalse(service._scan_watch(watch))
            release.set()
            t.join(timeout=2)
            self.assertEqual(len(calls), 1)

    def test_watch_run_notification_hook_and_ssrf_validation(self):
        with self.assertRaises(ValueError):
            validate_webhook_url("file:///etc/passwd")
        with self.assertRaises(ValueError):
            validate_webhook_url("http://127.0.0.1:8080/hook")
        with self.assertRaises(ValueError):
            validate_webhook_url("http://169.254.169.254/latest/meta-data")
        with self.assertRaises(ValueError):
            validate_webhook_url("http://localhost/hook")
        self.assertEqual(
            validate_webhook_url("https://hooks.example.com/apmyx"),
            "https://hooks.example.com/apmyx",
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            watch_id = store.create_watch("https://music.apple.com/us/playlist/mix/pl.1", "catalog", "Mix", 900, {})
            store.request_poll(watch_id, backfill=True)
            watch = store.get_watch(watch_id)
            notifications = []
            tracks = [{"id": "101", "name": "Song", "url": "https://music.apple.com/us/song/s/101"}]
            service = WebService(
                store,
                catalog_snapshot=lambda _w: ({"attributes": {"name": "Mix"}}, tracks),
                notify_hook=notifications.append,
            )
            service._scan_watch(watch)
            self.assertEqual(len(notifications), 1)
            self.assertEqual(notifications[0]["new_count"], 1)
            self.assertEqual(notifications[0]["status"], "ok")

            # Subsequent scan with no new tracks or errors should not fire notification
            service._scan_watch(store.get_watch(watch_id))
            self.assertEqual(len(notifications), 1)


class LiveQueueResilienceTests(unittest.TestCase):
    def test_worker_loop_survives_step_exception_and_recovers(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            state = Path(tmp) / "state"
            state.mkdir()
            audio = root / "ok.m4a"
            audio.write_bytes(b"audio")
            with patch.dict(os.environ, {"APMYX_DATA_DIR": str(state), "APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                store = Store(state / "state.sqlite3")
                done = threading.Event()

                def runner(_req):
                    done.set()
                    return {"artifacts": [{"path": str(audio)}]}

                service = WebService(store, bridge_runner=runner)
                orig_step = service._step
                calls = {"count": 0}

                def flaky_step(now=None):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise RuntimeError("transient sqlite lock")
                    return orig_step(now=now)

                service._step = flaky_step
                job_id = store.enqueue({"url": "https://music.apple.com/us/song/s/1"})
                service.start()
                try:
                    self.assertTrue(done.wait(timeout=4))
                    for _ in range(40):
                        if store.job_state(job_id) == "complete":
                            break
                        time.sleep(0.05)
                    self.assertEqual(store.job_state(job_id), "complete")
                    self.assertTrue(service.health_status()["worker_alive"])
                    self.assertIsNone(service.health_status()["last_worker_error"])
                finally:
                    service.stop()

    def test_blocking_watch_scan_does_not_starve_job_claims(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            state = Path(tmp) / "state"
            state.mkdir()
            audio = root / "track.m4a"
            audio.write_bytes(b"audio")
            with patch.dict(os.environ, {"APMYX_DATA_DIR": str(state), "APMYX_MUSIC_DIR": str(root), "APMYX_REQUIRE_MOUNT": "0"}):
                store = Store(state / "state.sqlite3")
                store.create_watch("https://music.apple.com/us/playlist/mix/pl.1", "catalog", "Slow Watch", 900, {})
                watch_entered = threading.Event()
                watch_release = threading.Event()
                job_done = threading.Event()

                def slow_snapshot(_w):
                    watch_entered.set()
                    watch_release.wait(timeout=5)
                    return {"attributes": {"name": "Slow Watch"}}, []

                def runner(_req):
                    job_done.set()
                    return {"artifacts": [{"path": str(audio)}]}

                service = WebService(store, catalog_snapshot=slow_snapshot, bridge_runner=runner)
                job_id = store.enqueue({"url": "https://music.apple.com/us/song/s/2"})
                service.start()
                try:
                    self.assertTrue(watch_entered.wait(timeout=3))
                    self.assertTrue(job_done.wait(timeout=3))
                    for _ in range(40):
                        if store.job_state(job_id) == "complete":
                            break
                        time.sleep(0.05)
                    self.assertEqual(store.job_state(job_id), "complete")
                finally:
                    watch_release.set()
                    if service._watch_pool is not None:
                        service._watch_pool.shutdown(wait=True)
                    service.stop()

    def test_hung_bridge_process_idle_timeout_releases_slot_for_next_job(self):
        import subprocess
        import sys
        import threading
        from web.service import save_settings

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            root.mkdir()
            state = Path(tmp) / "state"
            state.mkdir()
            audio = root / "second.m4a"
            audio.write_bytes(b"audio")
            with patch.dict(
                os.environ,
                {
                    "APMYX_DATA_DIR": str(state),
                    "APMYX_MUSIC_DIR": str(root),
                    "APMYX_REQUIRE_MOUNT": "0",
                    "APMYX_BRIDGE_IDLE_TIMEOUT_SECONDS": "0.25",
                },
            ):
                save_settings({"queue-concurrency": 1, "queue-max-attempts": 1})
                store = Store(state / "state.sqlite3")
                job1 = store.enqueue({"url": "https://music.apple.com/us/song/s/101"}, dedupe_key="hung-1")
                job2 = store.enqueue({"url": "https://music.apple.com/us/song/s/102"}, dedupe_key="hung-2")

                call_num = {"n": 0}
                second_done = threading.Event()

                def fake_start_process(req, scratch):
                    call_num["n"] += 1
                    if call_num["n"] == 1:
                        # Simulate a hung bridge subprocess that never writes to stdout
                        proc = subprocess.Popen(
                            [sys.executable, "-c", "import time; time.sleep(30)"],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        proc.stdin.close()
                        return proc
                    payload = json.dumps({
                        "version": 1,
                        "request_id": req["request_id"],
                        "event": "complete",
                        "success": True,
                        "result": {"artifacts": [{"path": str(audio)}]},
                    })
                    proc = subprocess.Popen(
                        [sys.executable, "-c", "import sys; print(sys.argv[1], flush=True)", payload],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    proc.stdin.close()
                    second_done.set()
                    return proc

                with patch("web.service.start_process", side_effect=fake_start_process):
                    service = WebService(store)
                    service.start()
                    try:
                        self.assertTrue(second_done.wait(timeout=5))
                        for _ in range(60):
                            if store.job_state(job2) == "complete" and store.job_state(job1) == "failed":
                                break
                            time.sleep(0.05)
                        self.assertEqual(store.job_state(job1), "failed")
                        self.assertIn("stalled", store.get_job(job1)["error"].lower())
                        self.assertEqual(store.job_state(job2), "complete")
                    finally:
                        service.stop()

    def test_health_status_reports_worker_and_quiet_hours(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from web.service import save_settings

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            with patch.dict(os.environ, {"APMYX_DATA_DIR": str(state), "APMYX_REQUIRE_MOUNT": "0"}):
                save_settings({
                    "quiet-hours-enabled": True,
                    "quiet-hours-start": "23:00",
                    "quiet-hours-end": "07:00",
                    "quiet-hours-tz": "UTC",
                    "queue-concurrency": 3,
                })
                service = WebService(Store(state / "state.sqlite3"))
                in_night = datetime(2026, 12, 12, 23, 30, tzinfo=ZoneInfo("UTC")).timestamp()
                st = service.health_status(now=in_night)
                self.assertFalse(st["worker_alive"])
                self.assertTrue(st["quiet_hours_paused"])
                self.assertEqual(st["max_parallel"], 3)
                self.assertEqual(st["active_downloads"], 0)

    def test_wake_restarts_dead_worker_when_started_and_poison_job_does_not_stall_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            music = root / "music"
            music.mkdir()
            with patch.dict(
                os.environ,
                {"APMYX_DATA_DIR": str(state), "APMYX_MUSIC_DIR": str(music)},
                clear=False,
            ):
                store = Store(state / "state.sqlite3")
                bad_id = store.enqueue({"url": "https://music.apple.com/us/song/bad/1"})
                good_id = store.enqueue({"url": "https://music.apple.com/us/song/good/2"})
                with store.connect() as db:
                    db.execute("UPDATE jobs SET request_json='not-json' WHERE id=?", (bad_id,))

                out_file = music / "ALAC" / "song.m4a"
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(b"audio")

                done = threading.Event()

                def runner(req):
                    done.set()
                    return {"artifacts": [{"path": str(out_file)}]}

                service = WebService(store, bridge_runner=runner)
                service.start()
                try:
                    self.assertTrue(done.wait(timeout=3.0))
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and store.job_state(good_id) != "complete":
                        time.sleep(0.05)
                    self.assertEqual(store.job_state(good_id), "complete")
                    self.assertEqual(store.job_state(bad_id), "failed")

                    # Simulate a dead worker thread after start(); wake() should restart it.
                    service._thread = None
                    service.wake()
                    self.assertTrue(service._thread is not None and service._thread.is_alive())
                finally:
                    service.stop()
