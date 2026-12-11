import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from web import apple
from web.service import WebService, check_music_dir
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

    def test_expired_session_is_labeled(self):
        self.assertIn("Authentication required", WebService._friendly_error(RuntimeError("401")))
