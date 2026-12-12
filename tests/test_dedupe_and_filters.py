"""Unit tests for track version filtering, duplicate song detection, and library duplicate cleaning."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from web.library_duplicates import clean_library_duplicates, find_library_duplicates
from web.store import Store
from web.track_filters import (
    classify_track_version,
    evaluate_tracks_for_download,
    normalize_song_identity,
)


class TrackVersionClassifierTests(unittest.TestCase):
    def test_instrumental_positive_cases(self):
        positives = [
            "Cruel Angel's Thesis (Instrumental)",
            "Song Name [Off Vocal]",
            "Track Title - Inst.",
            "Track Title - Instrumental",
            "Ballad (Karaoke)",
            "Opening (Minus One)",
            "Track【インスト】",
            "Track (オフボーカル)",
            "Track (カラオケ)",
            "Song (Backing Track)",
        ]
        for title in positives:
            with self.subTest(title=title):
                res = classify_track_version(title)
                self.assertTrue(res["is_instrumental"], f"Expected instrumental for {title!r}")
                self.assertFalse(res["is_tv_version"], f"Unexpected tv_version for {title!r}")

    def test_tv_version_positive_cases(self):
        positives = [
            "Gurenge (TV Size)",
            "Idol - TV ver.",
            "Opening Theme [TV Version]",
            "Ending (TV Edit)",
            "Theme (TV Mix)",
            "Song (Anime Size)",
            "Opening [TVサイズ]",
            "Ending (テレビサイズ)",
        ]
        for title in positives:
            with self.subTest(title=title):
                res = classify_track_version(title)
                self.assertTrue(res["is_tv_version"], f"Expected tv_version for {title!r}")
                self.assertFalse(res["is_instrumental"], f"Unexpected instrumental for {title!r}")

    def test_no_false_positives_on_normal_titles(self):
        normal_titles = [
            "The Instrument",
            "Instrument of Peace",
            "Instrumentalists",
            "Constitution",
            "MTV Unplugged",
            "TV Party",
            "Live on TV",
            "Kill Your TV",
            "Television",
            "Instead of You",
        ]
        for title in normal_titles:
            with self.subTest(title=title):
                res = classify_track_version(title)
                self.assertFalse(res["is_instrumental"], f"False positive instrumental for {title!r}")
                self.assertFalse(res["is_tv_version"], f"False positive tv_version for {title!r}")


class DuplicateDetectionAndStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")
        self.store.initialize()

    def tearDown(self):
        self.tmp.cleanup()

    def test_duplicate_detection_against_store_and_library_and_batch(self):
        # Seed library index with an already-downloaded song
        self.store.sync_library_index(
            [
                {
                    "rel_path": "ALAC/Daft Punk/Get Lucky.m4a",
                    "mtime_ns": 1000,
                    "size_bytes": 25_000_000,
                    "track_id": "617154366",
                    "title": "Get Lucky (feat. Pharrell Williams)",
                    "artist": "Daft Punk",
                    "album": "Random Access Memories",
                    "codec": "ALAC",
                    "quality_tier": "lossless",
                    "is_lossless": True,
                    "below_lossless": False,
                }
            ]
        )
        # Seed pending job for another song
        self.store.enqueue(
            {
                "operation": "download",
                "url": "https://music.apple.com/us/song/instant-crush/617154369",
                "title": "Instant Crush",
                "artist": "Daft Punk",
                "track_ids": ["617154369"],
            },
            track_id="617154369",
        )

        known = self.store.get_known_song_index(include_pending=True)
        tracks = [
            # Duplicate by library track_id
            {"id": "617154366", "name": "Get Lucky", "artist": "Daft Punk", "url": "https://music.apple.com/us/song/617154366"},
            # Duplicate by normalized (artist, title) even with different ID
            {"id": "999999999", "name": "Get Lucky", "artist": "Daft Punk", "url": "https://music.apple.com/us/song/999999999"},
            # Duplicate by pending job
            {"id": "617154369", "name": "Instant Crush", "artist": "Daft Punk", "url": "https://music.apple.com/us/song/617154369"},
            # Filtered instrumental
            {"id": "1001", "name": "Fresh Song (Instrumental)", "artist": "Artist A", "url": "https://music.apple.com/us/song/1001"},
            # Filtered TV size
            {"id": "1002", "name": "Anime OP (TV Size)", "artist": "Artist B", "url": "https://music.apple.com/us/song/1002"},
            # Allowed new track
            {"id": "1003", "name": "Touch", "artist": "Daft Punk", "url": "https://music.apple.com/us/song/1003"},
            # Intra-batch duplicate of 1003
            {"id": "1004", "name": "Touch", "artist": "Daft Punk", "url": "https://music.apple.com/us/song/1004"},
        ]

        res = evaluate_tracks_for_download(
            tracks,
            known_track_ids=known["track_ids"],
            known_urls=known["urls"],
            known_song_keys=known["song_keys"],
            settings={
                "prevent-duplicate-songs": True,
                "refuse-instrumental": True,
                "refuse-tv-version": True,
            },
        )
        self.assertEqual([t["id"] for t in res["allowed"]], ["1003"])
        self.assertEqual(len(res["skipped_duplicates"]), 4)
        self.assertEqual(len(res["skipped_filtered"]), 2)

    def test_watch_observe_snapshot_respects_filter_flags(self):
        watch_id = self.store.create_watch(
            "https://music.apple.com/us/playlist/test/pl.1",
            "catalog",
            "Test Playlist",
            900,
            {
                "watch-quality": "ALAC",
                "prevent-duplicate-songs": True,
                "refuse-instrumental": True,
                "refuse-tv-version": True,
            },
        )
        self.store.observe_snapshot(self.store.get_watch(watch_id), [])
        tracks = [
            {"id": "201", "name": "Main Track", "artist": "Singer", "url": "https://music.apple.com/us/song/201"},
            {"id": "202", "name": "Main Track (Instrumental)", "artist": "Singer", "url": "https://music.apple.com/us/song/202"},
            {"id": "203", "name": "Main Track (TV Size)", "artist": "Singer", "url": "https://music.apple.com/us/song/203"},
        ]
        result = self.store.observe_snapshot(self.store.get_watch(watch_id), tracks)
        self.assertEqual(result, {"baseline": False, "queued": 1})
        jobs = self.store.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["track_id"], "201")


class LibraryDuplicatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "music"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_grouping_keep_best_and_distinct_versions(self):
        # Create identical-content files for exact_hash test
        f1 = self.root / "ALAC" / "Artist" / "Song.m4a"
        f2 = self.root / "ALAC" / "Artist" / "Song (1).m4a"
        f3 = self.root / "AAC" / "Artist" / "Song.m4a"
        f_live = self.root / "ALAC" / "Artist" / "Song (Live).m4a"
        for p in (f1, f2, f3, f_live):
            p.parent.mkdir(parents=True, exist_ok=True)
        f1.write_bytes(b"same-audio-bytes" * 100)
        f2.write_bytes(b"same-audio-bytes" * 100)
        f3.write_bytes(b"smaller-aac" * 50)
        f_live.write_bytes(b"live-version-bytes" * 80)

        tracks = [
            {
                "filepath": str(f1),
                "rel_path": "ALAC/Artist/Song.m4a",
                "size_bytes": f1.stat().st_size,
                "track_id": "111",
                "title": "Song",
                "artist": "Artist",
                "album": "Album",
                "codec": "ALAC",
                "quality_tier": "lossless",
                "is_lossless": True,
                "bitrate": 900000,
                "sample_rate": 44100,
                "bits_per_sample": 16,
                "duration": 200.0,
            },
            {
                "filepath": str(f2),
                "rel_path": "ALAC/Artist/Song (1).m4a",
                "size_bytes": f2.stat().st_size,
                "track_id": "111",
                "title": "Song",
                "artist": "Artist",
                "album": "Album",
                "codec": "ALAC",
                "quality_tier": "lossless",
                "is_lossless": True,
                "bitrate": 900000,
                "sample_rate": 44100,
                "bits_per_sample": 16,
                "duration": 200.0,
            },
            {
                "filepath": str(f3),
                "rel_path": "AAC/Artist/Song.m4a",
                "size_bytes": f3.stat().st_size,
                "track_id": None,
                "title": "Song",
                "artist": "Artist",
                "album": "Album",
                "codec": "AAC",
                "quality_tier": "lossy",
                "is_lossless": False,
                "bitrate": 256000,
                "sample_rate": 44100,
                "bits_per_sample": None,
                "duration": 200.0,
            },
            {
                "filepath": str(f_live),
                "rel_path": "ALAC/Artist/Song (Live).m4a",
                "size_bytes": f_live.stat().st_size,
                "track_id": "222",
                "title": "Song (Live)",
                "artist": "Artist",
                "album": "Live Album",
                "codec": "ALAC",
                "quality_tier": "lossless",
                "is_lossless": True,
                "bitrate": 900000,
                "sample_rate": 44100,
                "bits_per_sample": 16,
                "duration": 240.0,
            },
        ]

        res = find_library_duplicates(tracks, self.root)
        self.assertEqual(res["summary"]["group_count"], 1)
        grp = res["groups"][0]
        self.assertEqual(grp["match_reason"], "exact_hash")
        self.assertEqual(len(grp["items"]), 3)
        # Live version must NOT be grouped as a duplicate of studio Song
        rels = [it["rel_path"] for it in grp["items"]]
        self.assertNotIn("ALAC/Artist/Song (Live).m4a", rels)
        # Clean ALAC Song.m4a should be KEEP over Song (1).m4a and AAC
        self.assertEqual(grp["items"][0]["rel_path"], "ALAC/Artist/Song.m4a")
        self.assertTrue(grp["items"][0]["keep"])
        self.assertFalse(grp["items"][1]["keep"])
        self.assertFalse(grp["items"][2]["keep"])

    def test_clean_path_traversal_and_sidecar_cleanup(self):
        outside = Path(self.tmp.name) / "secret.m4a"
        outside.write_bytes(b"do-not-delete")

        dup_dir = self.root / "AAC" / "Artist"
        dup_dir.mkdir(parents=True)
        audio = dup_dir / "Dup.m4a"
        lrc = dup_dir / "Dup.lrc"
        note = dup_dir / "readme.txt"
        audio.write_bytes(b"audio-bytes")
        lrc.write_text("[00:00.00]Lyrics", encoding="utf-8")
        note.write_text("unrelated", encoding="utf-8")

        res = clean_library_duplicates(
            [
                "../secret.m4a",
                str(outside),
                "AAC/Artist/readme.txt",
                "AAC/Artist/Dup.m4a",
            ],
            self.root,
        )
        self.assertTrue(outside.exists())
        self.assertTrue(note.exists())
        self.assertFalse(audio.exists())
        self.assertFalse(lrc.exists())
        self.assertEqual(res["deleted"], ["AAC/Artist/Dup.m4a"])
        self.assertEqual(res["sidecars_deleted"], ["AAC/Artist/Dup.lrc"])
        self.assertEqual(len(res["errors"]), 3)

    def test_normalize_song_identity_preserves_version_tags(self):
        self.assertNotEqual(
            normalize_song_identity("Artist", "Song"),
            normalize_song_identity("Artist", "Song (Live)"),
        )
        self.assertEqual(
            normalize_song_identity("Artist", "Song (feat. Guest)"),
            normalize_song_identity("Artist", "Song"),
        )


if __name__ == "__main__":
    unittest.main()
