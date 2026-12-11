import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from PIL import Image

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
