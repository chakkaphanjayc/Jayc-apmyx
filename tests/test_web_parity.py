import os
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from backend.router.common import BackendError
from web.store import Store
from web.thumbnails import thumbnail_png


class WebParityTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = directory / "music"
        self.music.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "APMYX_DATA_DIR": str(directory / "state"),
            "APMYX_MUSIC_DIR": str(self.music),
            "APMYX_REQUIRE_MOUNT": "0",
        }))
        from web import app

        self.web = app

    def test_metadata_patch_keeps_other_options_and_validates_retries(self):
        put = lambda **settings: self.web.put_settings(self.web.SettingsRequest(settings=settings))
        put(**{"tag-options": {"write-title": False}})
        put(**{"tag-options": {"write-artist": False}, "amd-download-retries": 5})
        settings = self.web.get_settings()["settings"]
        self.assertFalse(settings["tag-options"]["write-title"])
        self.assertFalse(settings["tag-options"]["write-artist"])
        self.assertTrue(settings["tag-options"]["write-album"])
        self.assertEqual(settings["amd-download-retries"], 5)
        with self.assertRaises(HTTPException) as error:
            put(**{"amd-download-retries": 0})
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.web.get_settings()["settings"]["amd-download-retries"], 5)

    def test_batch_keeps_successes_when_one_track_fails(self):
        first, second = [self.music / f"{index}.m4a" for index in (1, 2)]
        for path in (first, second):
            path.touch()
        payload = self.web.BatchLyricsRequest(tracks=[
            self.web.LyricsRequest(track_id=str(index), filepath=str(path))
            for index, path in enumerate((first, second), 1)
        ])

        def fake_lyrics(track_id, _format):
            if track_id == "2":
                raise HTTPException(404, "Missing lyrics")
            return "first lyrics", "lrc"

        with patch.object(self.web, "lyrics_content", side_effect=fake_lyrics):
            result = self.web.batch_sync_lyrics(payload)["results"]
        self.assertEqual([row["saved"] for row in result], [True, False])
        self.assertEqual(result[1]["error"], "Missing lyrics")
        self.assertEqual(first.with_suffix(".lrc").read_text(), "first lyrics")
        self.assertFalse(second.with_suffix(".lrc").exists())

    def test_thumbnail_keeps_aspect_ratio_and_is_mount_scoped(self):
        original = BytesIO()
        Image.new("RGB", (240, 120), "navy").save(original, "PNG")
        with Image.open(BytesIO(thumbnail_png(original.getvalue()))) as thumbnail:
            self.assertEqual(thumbnail.size, (96, 48))
        outside = self.music.parent / "outside.m4a"
        outside.touch()
        with self.assertRaises(HTTPException) as error:
            self.web.library_artwork(str(outside))
        self.assertEqual(error.exception.status_code, 404)

    def test_automatic_match_requires_unique_title_artist_and_album(self):
        tagged = {"title": [" My song "], "artist": ["Artist"], "album": ["Album"]}
        match = {"id": "123", "name": "my song", "artist": "ARTIST", "albumName": "album"}
        wrong_album = {**match, "id": "456", "albumName": "Other Album"}
        with patch("mutagen.File", return_value=tagged):
            with patch.object(self.web.apple, "search", return_value={"songs": [wrong_album, match]}):
                self.assertEqual(self.web.match_library_song(self.music / "song.m4a"), "123")
            with patch.object(self.web.apple, "search", return_value={"songs": [match, {**match, "id": "789"}]}):
                with self.assertRaises(HTTPException) as error:
                    self.web.match_library_song(self.music / "song.m4a")
                self.assertEqual(error.exception.status_code, 404)


class WebApiP0Tests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = directory / "music"
        self.music.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "APMYX_DATA_DIR": str(directory / "state"),
            "APMYX_MUSIC_DIR": str(self.music),
            "APMYX_REQUIRE_MOUNT": "0",
            "APMYX_WEB_USER": "admin",
            "APMYX_WEB_PASSWORD": "secret",
        }))
        from web import app
        from web.service import WebService

        self.web = app
        self.store = Store(directory / "state" / "state.sqlite3")
        self.enterContext(patch.object(self.web, "service", WebService(store=self.store)))
        self.client = TestClient(self.web.app)
        self.auth = ("admin", "secret")

    def test_direct_download_single_file_and_storefront(self):
        captured = {}

        def fake_run_request(req, callback=None):
            captured["request"] = req
            out_dir = Path(req["settings"]["alac-save-folder"])
            track = out_dir / "01. Song.m4a"
            track.write_bytes(b"fake-m4a-data")
            if callback:
                callback({"event": "artifact", "path": str(track)})
            return {"artifacts": [{"path": str(track)}]}

        with patch.object(self.web, "run_request", side_effect=fake_run_request):
            resp = self.client.post(
                "/api/direct-download",
                auth=self.auth,
                json={
                    "url": "https://music.apple.com/jp/song/test/123",
                    "quality": "ALAC",
                    "storefront": "JP",
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"fake-m4a-data")
        self.assertIn("attachment;", resp.headers["content-disposition"])
        self.assertIn("Song.m4a", resp.headers["content-disposition"])
        self.assertEqual(captured["request"]["settings"]["storefront"], "jp")

    def test_direct_download_zip_multiple_files(self):
        def fake_run_request(req, callback=None):
            out_dir = Path(req["settings"]["alac-save-folder"])
            first = out_dir / "01. First.m4a"
            second = out_dir / "02. Second.m4a"
            first.write_bytes(b"first-track")
            second.write_bytes(b"second-track")
            if callback:
                callback({"event": "artifact", "path": str(first)})
                callback({"event": "artifact", "path": str(second)})
            return {"artifacts": [{"path": str(first)}, {"path": str(second)}]}

        with patch.object(self.web, "run_request", side_effect=fake_run_request):
            resp = self.client.post(
                "/api/direct-download",
                auth=self.auth,
                json={"url": "https://music.apple.com/us/album/test/456"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        self.assertIn('filename="apmyx-download.zip"', resp.headers["content-disposition"])
        with zipfile.ZipFile(BytesIO(resp.content)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["01. First.m4a", "02. Second.m4a"])
            self.assertEqual(zf.read("01. First.m4a"), b"first-track")
            self.assertEqual(zf.read("02. Second.m4a"), b"second-track")

    def test_direct_download_rejects_invalid_url_storefront_and_empty_output(self):
        bad_url = self.client.post(
            "/api/direct-download",
            auth=self.auth,
            json={"url": "https://example.com/not-apple"},
        )
        self.assertEqual(bad_url.status_code, 400)
        self.assertIn("Apple Music", bad_url.json()["detail"])

        bad_storefront = self.client.post(
            "/api/direct-download",
            auth=self.auth,
            json={"url": "https://music.apple.com/us/song/test/123", "storefront": "usa"},
        )
        self.assertEqual(bad_storefront.status_code, 422)

        with patch.object(self.web, "run_request", return_value={"artifacts": []}):
            empty = self.client.post(
                "/api/direct-download",
                auth=self.auth,
                json={"url": "https://music.apple.com/us/song/test/123"},
            )
        self.assertEqual(empty.status_code, 502)
        self.assertIn("No downloadable files", empty.json()["detail"])

        with patch.object(
            self.web,
            "run_request",
            side_effect=BackendError("bridge_down", "Wrapper offline", False),
        ):
            failed = self.client.post(
                "/api/direct-download",
                auth=self.auth,
                json={"url": "https://music.apple.com/us/song/test/123"},
            )
        self.assertEqual(failed.status_code, 502)
        self.assertIn("Wrapper offline", failed.json()["detail"])

    def test_watch_responses_redact_secrets(self):
        watch_id = self.store.create_watch(
            "https://music.apple.com/us/playlist/mix/pl.1",
            "catalog",
            "Mix",
            900,
            {
                "wrapper": "applemusicdecrypt",
                "applemusicdecrypt-api-key": "super-secret-key",
                "media-user-token": "super-secret-token",
            },
        )

        listed = self.client.get("/api/watches", auth=self.auth)
        self.assertEqual(listed.status_code, 200)
        watch_settings = listed.json()["watches"][0]["settings"]
        self.assertEqual(watch_settings["applemusicdecrypt-api-key"], "[configured]")
        self.assertEqual(watch_settings["media-user-token"], "[configured]")

        patched = self.client.patch(
            f"/api/watches/{watch_id}",
            auth=self.auth,
            json={"enabled": False},
        )
        self.assertEqual(patched.status_code, 200)
        patched_settings = patched.json()["watch"]["settings"]
        self.assertEqual(patched_settings["applemusicdecrypt-api-key"], "[configured]")
        self.assertEqual(patched_settings["media-user-token"], "[configured]")

        # Underlying stored secrets remain intact for worker execution.
        raw_watch = self.store.get_watch(watch_id)
        self.assertEqual(raw_watch["settings"]["applemusicdecrypt-api-key"], "super-secret-key")
        self.assertEqual(raw_watch["settings"]["media-user-token"], "super-secret-token")

    def test_folder_rename_blocked_when_referenced_by_settings_watch_or_job(self):
        # 1. Referenced by current settings (e.g. default ALAC folder or descendant)
        alac_dir = self.music / "ALAC"
        alac_dir.mkdir()
        resp = self.client.patch(
            "/api/music-dirs",
            auth=self.auth,
            json={"path": str(alac_dir), "new_name": "ALAC-Renamed"},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("current settings", resp.json()["detail"])
        self.assertTrue(alac_dir.is_dir())

        # 2. Referenced by a watch
        watch_dir = self.music / "WatchTarget"
        watch_dir.mkdir()
        self.store.create_watch(
            "https://music.apple.com/us/playlist/mix/pl.2",
            "catalog",
            "WatchMix",
            900,
            {"alac-save-folder": str(watch_dir / "Nested")},
        )
        resp = self.client.patch(
            "/api/music-dirs",
            auth=self.auth,
            json={"path": str(watch_dir), "new_name": "WatchTarget2"},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("WatchMix", resp.json()["detail"])
        self.assertTrue(watch_dir.is_dir())

        # 3. Referenced by a pending/running job
        job_dir = self.music / "JobTarget"
        job_dir.mkdir()
        job_id = self.store.enqueue({"settings": {"aac-save-folder": str(job_dir)}})
        resp = self.client.patch(
            "/api/music-dirs",
            auth=self.auth,
            json={"path": str(job_dir), "new_name": "JobTarget2"},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("pending or running job", resp.json()["detail"])
        self.assertTrue(job_dir.is_dir())

        # 4. Once job completes, renaming succeeds
        self.store.finish_job(job_id, True)
        resp = self.client.patch(
            "/api/music-dirs",
            auth=self.auth,
            json={"path": str(job_dir), "new_name": "JobTarget2"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue((self.music / "JobTarget2").is_dir())


class WebApiP1Tests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = directory / "music"
        self.music.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "APMYX_DATA_DIR": str(directory / "state"),
            "APMYX_MUSIC_DIR": str(self.music),
            "APMYX_REQUIRE_MOUNT": "0",
            "APMYX_WEB_USER": "admin",
            "APMYX_WEB_PASSWORD": "secret",
        }))
        from web import app
        from web.service import WebService

        self.web = app
        self.store = Store(directory / "state" / "state.sqlite3")
        self.enterContext(patch.object(self.web, "service", WebService(store=self.store)))
        self.client = TestClient(self.web.app)
        self.auth = ("admin", "secret")

    def test_preview_templates_valid_and_renders_sample_paths(self):
        resp = self.client.post(
            "/api/settings/preview-templates",
            auth=self.auth,
            json={
                "settings": {
                    "alac-save-folder": str(self.music / "ALAC"),
                    "mv-save-folder": str(self.music / "Music Videos"),
                    "artist-folder-format": "{UrlArtistName}",
                    "album-folder-format": "{AlbumName} ({ReleaseYear})",
                    "song-file-format": "{TrackNumber}. {SongName}",
                    "playlist-folder-format": "{PlaylistName}",
                    "playlist-song-file-format": "{SongNumber}. {ArtistName} - {SongName}",
                    "mv-file-format": "{ArtistName} - {VideoName} ({ReleaseYear})",
                }
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["errors"], {})
        self.assertEqual(
            data["previews"]["album_song"],
            f"{self.music}/ALAC/Daft Punk/Random Access Memories (2013)/08. Get Lucky (feat. Pharrell Williams).m4a",
        )
        self.assertEqual(
            data["previews"]["playlist_song"],
            f"{self.music}/ALAC/Electronic Essentials/08. Daft Punk - Get Lucky (feat. Pharrell Williams).m4a",
        )
        self.assertEqual(
            data["previews"]["music_video"],
            f"{self.music}/Music Videos/Daft Punk/Daft Punk - Instant Crush (2013).mp4",
        )

    def test_preview_templates_flags_invalid_tokens_malformed_braces_and_traversal(self):
        resp = self.client.post(
            "/api/settings/preview-templates",
            auth=self.auth,
            json={
                "settings": {
                    "alac-save-folder": str(self.music / ".." / "escape"),
                    "artist-folder-format": "../{UrlArtistName}",
                    "song-file-format": "{TrackNumber}. {Foo}",
                    "mv-file-format": "{ArtistName} - {VideoName",
                }
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["valid"])
        self.assertIn("alac-save-folder", data["errors"])
        self.assertIn("artist-folder-format", data["errors"])
        self.assertIn("song-file-format", data["errors"])
        self.assertIn("mv-file-format", data["errors"])
        self.assertTrue(any("traversal" in msg.lower() for msg in data["errors"]["artist-folder-format"]))
        self.assertTrue(any("{Foo}" in msg for msg in data["errors"]["song-file-format"]))
        self.assertTrue(any("malformed" in msg.lower() for msg in data["errors"]["mv-file-format"]))

    def test_jobs_include_max_attempts_next_run_at_and_batch_actions(self):
        waiting_id = self.store.enqueue({"url": "https://music.apple.com/us/song/1/1", "settings": {"queue-max-attempts": 5}})
        claimed = self.store.claim_job()
        self.assertEqual(claimed["id"], waiting_id)
        self.store.finish_job(waiting_id, False, "Temporary", retryable=True, max_attempts=5, retry_delay=60, now=1000)

        failed_id = self.store.enqueue({"url": "https://music.apple.com/us/song/2/2"})
        self.store.finish_job(failed_id, False, "Fatal", retryable=False)

        complete_id = self.store.enqueue({"url": "https://music.apple.com/us/song/3/3"})
        self.store.finish_job(complete_id, True)

        listed = self.client.get("/api/jobs", auth=self.auth)
        self.assertEqual(listed.status_code, 200)
        by_id = {job["id"]: job for job in listed.json()["jobs"]}
        self.assertEqual(by_id[waiting_id]["max_attempts"], 5)
        self.assertEqual(by_id[waiting_id]["next_run_at"], 1060)
        self.assertEqual(by_id[failed_id]["max_attempts"], 3)
        self.assertIsNone(by_id[failed_id]["next_run_at"])

        batch_retry = self.client.post(
            "/api/jobs/batch-retry",
            auth=self.auth,
            json={"job_ids": [failed_id, complete_id, "nonexistent"]},
        )
        self.assertEqual(batch_retry.status_code, 200)
        retry_data = batch_retry.json()
        self.assertEqual(retry_data["updated"], 1)
        self.assertEqual(retry_data["retried"], [failed_id])
        self.assertEqual(retry_data["skipped"], [complete_id, "nonexistent"])
        self.assertEqual(self.store.job_state(failed_id), "pending")

        batch_cancel = self.client.post(
            "/api/jobs/batch-cancel",
            auth=self.auth,
            json={"job_ids": [waiting_id, failed_id, complete_id]},
        )
        self.assertEqual(batch_cancel.status_code, 200)
        cancel_data = batch_cancel.json()
        self.assertEqual(cancel_data["updated"], 2)
        self.assertEqual(cancel_data["cancelled"], [waiting_id, failed_id])
        self.assertEqual(cancel_data["skipped"], [complete_id])
        self.assertEqual(self.store.job_state(waiting_id), "cancelled")
        self.assertEqual(self.store.job_state(failed_id), "cancelled")

    def test_jobs_limit_zero_tolerates_malformed_row_payloads(self):
        job_id = self.store.enqueue({"url": "https://music.apple.com/us/song/bad/9", "settings": ["not-a-dict"]})
        with self.store.connect() as db:
            db.execute(
                "UPDATE jobs SET error_details_json='[1,2]', result_details_json='\"bad\"' WHERE id=?",
                (job_id,),
            )
        res = self.client.get("/api/jobs?limit=0", auth=self.auth)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["jobs"][0]["id"], job_id)
        self.assertEqual(data["jobs"][0]["max_attempts"], 3)


class WebApiP2Tests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = directory / "music"
        self.music.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "APMYX_DATA_DIR": str(directory / "state"),
            "APMYX_MUSIC_DIR": str(self.music),
            "APMYX_REQUIRE_MOUNT": "0",
            "APMYX_WEB_USER": "admin",
            "APMYX_WEB_PASSWORD": "secret",
        }))
        from web import app
        from web.service import WebService

        self.web = app
        self.store = Store(directory / "state" / "state.sqlite3")
        self.enterContext(patch.object(self.web, "service", WebService(store=self.store)))
        self.client = TestClient(self.web.app)
        self.auth = ("admin", "secret")

    def test_profiles_crud_redaction_and_snapshot_isolation(self):
        custom_aac = self.music / "AAC-Custom"
        custom_aac.mkdir()
        created = self.client.post(
            "/api/profiles",
            auth=self.auth,
            json={
                "name": "Car AAC",
                "settings": {
                    "quality": "AAC",
                    "aac-save-folder": str(custom_aac),
                    "media-user-token": "secret-profile-token",
                },
            },
        )
        self.assertEqual(created.status_code, 200)
        profile = created.json()["profile"]
        profile_id = profile["id"]
        self.assertEqual(profile["settings"]["media-user-token"], "[configured]")

        # Duplicate name -> 409
        dup = self.client.post(
            "/api/profiles",
            auth=self.auth,
            json={"name": "Car AAC", "settings": {"quality": "AAC"}},
        )
        self.assertEqual(dup.status_code, 409)

        # List profiles -> redacted
        listed = self.client.get("/api/profiles", auth=self.auth)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["profiles"]), 1)
        self.assertEqual(listed.json()["profiles"][0]["settings"]["media-user-token"], "[configured]")

        # Queue a download using /api/downloads with profile_id
        queued = self.client.post(
            "/api/downloads",
            auth=self.auth,
            json={
                "url": "https://music.apple.com/us/song/test/101",
                "profile_id": profile_id,
            },
        )
        self.assertEqual(queued.status_code, 200)
        job_id = queued.json()["id"]

        # Create a watch using profile_id
        watched = self.client.post(
            "/api/watches",
            auth=self.auth,
            json={
                "url": "https://music.apple.com/us/playlist/mix/pl.1",
                "kind": "catalog",
                "profile_id": profile_id,
            },
        )
        self.assertEqual(watched.status_code, 200)
        watch_id = watched.json()["id"]

        # Edit profile and global settings afterwards -> existing job & watch stay isolated
        new_folder = self.music / "ALAC-New"
        new_folder.mkdir()
        patched = self.client.patch(
            f"/api/profiles/{profile_id}",
            auth=self.auth,
            json={"name": "Home ALAC", "settings": {"quality": "ALAC", "aac-save-folder": str(new_folder)}},
        )
        self.assertEqual(patched.status_code, 200)
        self.client.put(
            "/api/settings",
            auth=self.auth,
            json={"settings": {"song-file-format": "{SongName} - {ArtistName}"}},
        )

        job = self.store.get_job(job_id)
        self.assertEqual(job["request"]["quality"], "AAC")
        self.assertEqual(job["request"]["profile_name"], "Car AAC")
        self.assertEqual(job["request"]["settings"]["aac-save-folder"], str(custom_aac))
        self.assertEqual(job["request"]["settings"]["song-file-format"], "{TrackNumber}. {SongName}")

        watch = self.store.get_watch(watch_id)
        self.assertEqual(watch["settings"]["watch-quality"], "AAC")
        self.assertEqual(watch["settings"]["aac-save-folder"], str(custom_aac))

        # Direct download with profile_id uses updated profile quality
        captured = {}

        def fake_run(req, callback=None):
            captured["req"] = req
            out = Path(req["settings"]["alac-save-folder"]) / "01. Track.m4a"
            out.write_bytes(b"audio")
            return {"artifacts": [{"path": str(out)}]}

        with patch.object(self.web, "run_request", side_effect=fake_run):
            direct = self.client.post(
                "/api/direct-download",
                auth=self.auth,
                json={"url": "https://music.apple.com/us/song/test/102", "profile_id": profile_id},
            )
        self.assertEqual(direct.status_code, 200)
        self.assertEqual(captured["req"]["quality"], "ALAC")

        deleted = self.client.delete(f"/api/profiles/{profile_id}", auth=self.auth)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get("/api/profiles", auth=self.auth).json()["profiles"], [])

    def test_batch_paste_intake_validation_and_dedupe(self):
        p_aac = self.store.create_profile("AAC", {"quality": "AAC"})
        # Pre-existing active job for song 101 under default ALAC
        self.store.enqueue({
            "url": "https://music.apple.com/us/song/one/101",
            "quality": "ALAC",
            "profile_id": None,
        })

        resp = self.client.post(
            "/api/jobs/batch-paste",
            auth=self.auth,
            json={
                "urls_text": "\n".join([
                    "  https://music.apple.com/us/song/one/101  ",
                    "https://music.apple.com/us/song/two/202",
                    "https://music.apple.com/us/song/two/202",
                    "https://example.com/not-apple",
                    "",
                    "not-a-url",
                ]),
                "quality": "ALAC",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["queued"]), 1)
        self.assertEqual(data["queued"][0]["url"], "https://music.apple.com/us/song/two/202")
        self.assertEqual(len(data["invalid"]), 2)
        self.assertEqual(
            data["duplicate_skipped"],
            [
                "https://music.apple.com/us/song/one/101",
                "https://music.apple.com/us/song/two/202",
            ],
        )

        # Same URL under a different profile_id is NOT skipped as duplicate
        resp2 = self.client.post(
            "/api/jobs/batch-paste",
            auth=self.auth,
            json={
                "urls_text": "https://music.apple.com/us/song/one/101",
                "profile_id": p_aac["id"],
            },
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(len(resp2.json()["queued"]), 1)

    def test_watch_runs_history_and_dry_run_backfill_endpoint(self):
        watch_id = self.store.create_watch(
            "https://music.apple.com/us/playlist/mix/pl.1",
            "catalog",
            "Mix",
            900,
            {"watch-quality": "ALAC"},
        )
        tracks = [
            {"id": "101", "name": "First", "url": "https://music.apple.com/us/song/first/101"},
            {"id": "202", "name": "Second", "url": "https://music.apple.com/us/song/second/202"},
        ]
        self.store.observe_snapshot(self.store.get_watch(watch_id), [tracks[0]], now=1000.0, started_at=999.0)

        listed = self.client.get("/api/watches", auth=self.auth)
        self.assertEqual(listed.status_code, 200)
        watch_item = listed.json()["watches"][0]
        self.assertIsNotNone(watch_item["last_run"])
        self.assertEqual(watch_item["last_run"]["status"], "ok")
        self.assertEqual(watch_item["next_check_at"], watch_item["next_poll"])

        runs = self.client.get(f"/api/watches/{watch_id}/runs", auth=self.auth)
        self.assertEqual(runs.status_code, 200)
        self.assertEqual(len(runs.json()["runs"]), 1)

        with patch.object(
            self.web.service,
            "catalog_snapshot",
            return_value=({"attributes": {"name": "Mix"}}, tracks),
        ):
            dry_json = self.client.post(
                f"/api/watches/{watch_id}/backfill",
                auth=self.auth,
                json={"dry_run": True},
            )
            self.assertEqual(dry_json.status_code, 200)
            self.assertTrue(dry_json.json()["dry_run"])
            self.assertEqual(len(dry_json.json()["would_queue"]), 2)
            self.assertEqual(self.store.pending_count(), 0)

            dry_query = self.client.post(
                f"/api/watches/{watch_id}/backfill?dry_run=1",
                auth=self.auth,
            )
            self.assertEqual(dry_query.status_code, 200)
            self.assertTrue(dry_query.json()["dry_run"])
            self.assertEqual(self.store.pending_count(), 0)

        live_backfill = self.client.post(
            f"/api/watches/{watch_id}/backfill",
            auth=self.auth,
            json={"dry_run": False},
        )
        self.assertEqual(live_backfill.status_code, 200)
        self.assertTrue(live_backfill.json()["backfill_queued"])
        self.assertTrue(self.store.get_watch(watch_id)["backfill_next"])

    def test_quiet_hours_and_webhook_settings_validation(self):
        good = self.client.put(
            "/api/settings",
            auth=self.auth,
            json={
                "settings": {
                    "quiet-hours-enabled": True,
                    "quiet-hours-start": "22:30",
                    "quiet-hours-end": "06:30",
                    "quiet-hours-tz": "Asia/Bangkok",
                    "notify-webhook-url": "https://hooks.example.com/apmyx",
                }
            },
        )
        self.assertEqual(good.status_code, 200)
        saved = self.client.get("/api/settings", auth=self.auth).json()["settings"]
        self.assertTrue(saved["quiet-hours-enabled"])
        self.assertEqual(saved["quiet-hours-tz"], "Asia/Bangkok")
        self.assertEqual(saved["notify-webhook-url"], "https://hooks.example.com/apmyx")

        bad_tz = self.client.put(
            "/api/settings",
            auth=self.auth,
            json={"settings": {"quiet-hours-tz": "Mars/Olympus"}},
        )
        self.assertEqual(bad_tz.status_code, 422)

        bad_time = self.client.put(
            "/api/settings",
            auth=self.auth,
            json={"settings": {"quiet-hours-start": "25:99"}},
        )
        self.assertEqual(bad_time.status_code, 422)

        bad_hook = self.client.put(
            "/api/settings",
            auth=self.auth,
            json={"settings": {"notify-webhook-url": "http://127.0.0.1:9000/hook"}},
        )
        self.assertEqual(bad_hook.status_code, 422)


class _FakeInfo:
    def __init__(self, codec=None, codec_description=None, bitrate=None, sample_rate=44100, bits_per_sample=16):
        self.codec = codec
        self.codec_description = codec_description
        self.bitrate = bitrate
        self.sample_rate = sample_rate
        self.bits_per_sample = bits_per_sample


class _FakeTags(dict):
    def __init__(self, tags, info):
        super().__init__(tags)
        self.info = info


class WebApiP3Tests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = directory / "music"
        self.music.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "APMYX_DATA_DIR": str(directory / "state"),
            "APMYX_MUSIC_DIR": str(self.music),
            "APMYX_REQUIRE_MOUNT": "0",
            "APMYX_WEB_USER": "admin",
            "APMYX_WEB_PASSWORD": "secret",
        }))
        from web import app
        from web.service import WebService

        self.web = app
        self.store = Store(directory / "state" / "state.sqlite3")
        self.enterContext(patch.object(self.web, "service", WebService(store=self.store)))
        self.client = TestClient(self.web.app)
        self.auth = ("admin", "secret")

    def _fake_mutagen(self):
        def fake_mp4(path):
            name = Path(path).name
            if "aac" in name:
                return _FakeTags(
                    {"©nam": ["Lossy AAC"], "©ART": ["Artist A"], "©alb": ["Album A"], "cnID": [111]},
                    _FakeInfo(codec="mp4a.40.2", codec_description="AAC LC", bitrate=256000, bits_per_sample=16),
                )
            return _FakeTags(
                {"©nam": ["Lossless ALAC"], "©ART": ["Artist B"], "©alb": ["Album B"], "cnID": [222]},
                _FakeInfo(codec="alac", codec_description="ALAC", bitrate=950000, bits_per_sample=24, sample_rate=96000),
            )

        def fake_file(path, easy=True):
            name = Path(path).name
            if name.endswith(".flac"):
                return _FakeTags(
                    {"title": ["Lossless FLAC"], "artist": ["Artist C"], "album": ["Album C"]},
                    _FakeInfo(bitrate=1100000, bits_per_sample=24, sample_rate=48000),
                )
            if name.endswith(".mp3"):
                return _FakeTags(
                    {"title": ["Lossy MP3"], "artist": ["Artist D"], "album": ["Album D"]},
                    _FakeInfo(bitrate=320000, bits_per_sample=None, sample_rate=44100),
                )
            return None

        return fake_mp4, fake_file

    def test_rebuildable_library_index_caches_unchanged_and_reconciles_edits_moves_deletes(self):
        alac_file = self.music / "ALAC" / "01. alac.m4a"
        aac_file = self.music / "AAC" / "02. aac.m4a"
        mp3_file = self.music / "MP3" / "03. track.mp3"
        for f, payload in ((alac_file, b"alac-v1"), (aac_file, b"aac-v1"), (mp3_file, b"mp3-v1")):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(payload)

        fake_mp4, fake_file = self._fake_mutagen()
        with patch("mutagen.mp4.MP4", side_effect=fake_mp4) as mp4_mock, \
             patch("mutagen.File", side_effect=fake_file) as file_mock:
            # 1. Cold scan parses all 3 files
            cold = self.client.get("/api/library", auth=self.auth)
            self.assertEqual(cold.status_code, 200)
            cold_data = cold.json()
            self.assertEqual(len(cold_data["tracks"]), 3)
            self.assertEqual(cold_data["index"]["parsed"], 3)
            self.assertEqual(cold_data["index"]["cache_hits"], 0)
            self.assertEqual(mp4_mock.call_count, 2)
            self.assertEqual(file_mock.call_count, 1)

            # 2. Warm scan serves all 3 from SQLite without invoking Mutagen
            mp4_mock.reset_mock()
            file_mock.reset_mock()
            warm = self.client.get("/api/library", auth=self.auth)
            self.assertEqual(warm.status_code, 200)
            warm_data = warm.json()
            self.assertEqual(warm_data["index"]["cache_hits"], 3)
            self.assertEqual(warm_data["index"]["parsed"], 0)
            self.assertEqual(mp4_mock.call_count, 0)
            self.assertEqual(file_mock.call_count, 0)

            # 3. Adding a sidecar .lrc updates has_lyrics without re-parsing audio
            alac_file.with_suffix(".lrc").write_text("[00:00.00]Hello", encoding="utf-8")
            with_lyrics = self.client.get("/api/library", auth=self.auth).json()
            self.assertEqual(with_lyrics["index"]["cache_hits"], 3)
            self.assertEqual(with_lyrics["index"]["parsed"], 0)
            by_path = {t["filepath"]: t for t in with_lyrics["tracks"]}
            self.assertTrue(by_path[str(alac_file)]["has_lyrics"])

            # 4. Modify 1 file, move 1 file, delete 1 file -> only changed/moved parsed, old pruned
            alac_file.write_bytes(b"alac-v2-modified")
            moved_aac = self.music / "AAC" / "02. aac-moved.m4a"
            aac_file.rename(moved_aac)
            mp3_file.unlink()

            updated = self.client.get("/api/library", auth=self.auth).json()
            self.assertEqual(len(updated["tracks"]), 2)
            self.assertEqual(updated["index"]["parsed"], 2)
            self.assertEqual(updated["index"]["cache_hits"], 0)
            self.assertEqual(updated["index"]["pruned"], 2)
            indexed_paths = set(self.store.get_library_index_map().keys())
            self.assertEqual(indexed_paths, {"ALAC/01. alac.m4a", "AAC/02. aac-moved.m4a"})

            # 5. Explicit rebuild=1 re-parses every file even when unchanged
            mp4_mock.reset_mock()
            rebuilt = self.client.get("/api/library?rebuild=1", auth=self.auth).json()
            self.assertTrue(rebuilt["index"]["rebuilt"])
            self.assertEqual(rebuilt["index"]["parsed"], 2)
            self.assertEqual(rebuilt["index"]["cache_hits"], 0)
            self.assertEqual(mp4_mock.call_count, 2)

    def test_quality_gap_summary_identifies_lossy_vs_lossless_read_only(self):
        alac_file = self.music / "01. alac.m4a"
        flac_file = self.music / "02. track.flac"
        aac_file = self.music / "03. aac.m4a"
        mp3_file = self.music / "04. track.mp3"
        originals = {
            alac_file: b"alac-bytes",
            flac_file: b"flac-bytes",
            aac_file: b"aac-bytes",
            mp3_file: b"mp3-bytes",
        }
        for path, data in originals.items():
            path.write_bytes(data)

        fake_mp4, fake_file = self._fake_mutagen()
        with patch("mutagen.mp4.MP4", side_effect=fake_mp4), \
             patch("mutagen.File", side_effect=fake_file):
            lib_resp = self.client.get("/api/library", auth=self.auth)
            self.assertEqual(lib_resp.status_code, 200)
            summary = lib_resp.json()["quality_summary"]
            self.assertEqual(summary["target"], "lossless")
            self.assertEqual(summary["total_tracks"], 4)
            self.assertEqual(summary["lossless_count"], 2)
            self.assertEqual(summary["lossy_count"], 2)
            self.assertEqual(summary["below_target_count"], 2)
            self.assertEqual(summary["by_codec"], {"ALAC": 1, "FLAC": 1, "AAC LC": 1, "MP3": 1})

            gaps_resp = self.client.get("/api/library/gaps", auth=self.auth)
            self.assertEqual(gaps_resp.status_code, 200)
            gaps_data = gaps_resp.json()
            self.assertTrue(gaps_data["read_only"])
            self.assertEqual(gaps_data["target"], "lossless")
            self.assertEqual(len(gaps_data["gaps"]), 2)
            gap_codecs = {item["codec"] for item in gaps_data["gaps"]}
            self.assertEqual(gap_codecs, {"AAC LC", "MP3"})
            self.assertTrue(all(item["below_lossless"] and not item["is_lossless"] for item in gaps_data["gaps"]))

        # Read-only guarantee: no files modified, moved, or deleted
        for path, data in originals.items():
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), data)

