"""Unit tests for library audio path validation and auto-categorization."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from web.library_categorize import (
    apply_library_categorization,
    plan_library_categorization,
    sanitize_path_component,
)
from web.library_duplicates import audio_mime_type, resolve_library_audio_path


class LibraryAudioPathTests(unittest.TestCase):
    def test_mime_types(self):
        self.assertEqual(audio_mime_type("song.m4a"), "audio/mp4")
        self.assertEqual(audio_mime_type("song.flac"), "audio/flac")
        self.assertEqual(audio_mime_type("song.mp3"), "audio/mpeg")
        self.assertEqual(audio_mime_type("song.opus"), "audio/opus")
        self.assertEqual(audio_mime_type("song.ogg"), "audio/ogg")
        self.assertEqual(audio_mime_type("song.wav"), "audio/wav")
        self.assertEqual(audio_mime_type("song.aiff"), "audio/aiff")
        self.assertEqual(audio_mime_type("song.aac"), "audio/aac")

    def test_resolve_valid_and_invalid_audio_paths(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp) / "music"
            root.mkdir()
            sub = root / "Artist" / "Album"
            sub.mkdir(parents=True)
            valid = sub / "track.m4a"
            valid.write_bytes(b"audio")
            non_audio = sub / "notes.txt"
            non_audio.write_text("hi", encoding="utf-8")

            outside_file = Path(outside) / "secret.m4a"
            outside_file.write_bytes(b"secret")
            symlink_escape = root / "escape.m4a"
            os.symlink(outside_file, symlink_escape)

            resolved = resolve_library_audio_path("Artist/Album/track.m4a", root)
            self.assertEqual(resolved, valid.resolve())

            with self.assertRaises(ValueError):
                resolve_library_audio_path("../secret.m4a", root)
            with self.assertRaises(ValueError):
                resolve_library_audio_path(str(valid), root)
            with self.assertRaises(ValueError):
                resolve_library_audio_path("escape.m4a", root)
            with self.assertRaises(ValueError):
                resolve_library_audio_path("Artist/Album/notes.txt", root)
            with self.assertRaises(FileNotFoundError):
                resolve_library_audio_path("Artist/Album/missing.m4a", root)


class LibraryCategorizeTests(unittest.TestCase):
    def test_sanitize_path_component(self):
        self.assertEqual(sanitize_path_component('A/B\\C:D*?"<>|', "Unknown"), "A_B_C_D_")
        self.assertEqual(sanitize_path_component(".. ", "Unknown"), "Unknown")
        self.assertEqual(sanitize_path_component("  .Hello\x00World.  ", "Unknown"), "HelloWorld")
        self.assertEqual(sanitize_path_component("", "Unknown"), "Unknown")

    def test_all_four_schemes_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "inbox" / "song.m4a"
            src.parent.mkdir()
            src.write_bytes(b"m4a")

            track = {
                "rel_path": "inbox/song.m4a",
                "title": "Song",
                "artist": "Track Artist",
                "album_artist": "Album Artist",
                "album": "Great Album",
                "genre": "Electronic",
                "codec": "ALAC",
                "quality_tier": "lossless",
            }

            p1 = plan_library_categorization([track], root, scheme="artist_album")
            self.assertEqual(p1["items"][0]["to"], "Album Artist/Great Album/song.m4a")

            p2 = plan_library_categorization([track], root, scheme="genre_artist_album")
            self.assertEqual(p2["items"][0]["to"], "Electronic/Album Artist/Great Album/song.m4a")

            p3 = plan_library_categorization([track], root, scheme="format_artist_album")
            self.assertEqual(p3["items"][0]["to"], "ALAC/Album Artist/Great Album/song.m4a")

            p4 = plan_library_categorization([track], root, scheme="artist")
            self.assertEqual(p4["items"][0]["to"], "Album Artist/song.m4a")

            # Missing metadata fallbacks
            bare = {"rel_path": "inbox/song.m4a", "codec": "", "quality_tier": "unknown"}
            p_fb = plan_library_categorization([bare], root, scheme="genre_artist_album")
            self.assertEqual(p_fb["items"][0]["to"], "Unknown Genre/Unknown Artist/Unknown Album/song.m4a")
            p_fmt = plan_library_categorization([bare], root, scheme="format_artist_album")
            self.assertEqual(p_fmt["items"][0]["to"], "Other/Unknown Artist/Unknown Album/song.m4a")

    def test_collision_unchanged_sidecars_and_empty_dir_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Track to move with sidecar
            inbox = root / "Unsorted" / "Batch1"
            inbox.mkdir(parents=True)
            f1 = inbox / "track1.flac"
            f1.write_bytes(b"flac1")
            lrc1 = inbox / "track1.lrc"
            lrc1.write_text("[00:00.00]hello", encoding="utf-8")

            # 2) Already organized track
            org = root / "Artist A" / "Album A"
            org.mkdir(parents=True)
            f2 = org / "track2.flac"
            f2.write_bytes(b"flac2")

            # 3) Conflict track where destination already exists
            dup_dir = root / "Unsorted" / "Batch2"
            dup_dir.mkdir(parents=True)
            f3 = dup_dir / "track2.flac"
            f3.write_bytes(b"different-bytes")

            tracks = [
                {"rel_path": "Unsorted/Batch1/track1.flac", "artist": "Artist B", "album": "Album B", "codec": "FLAC", "quality_tier": "lossless"},
                {"rel_path": "Artist A/Album A/track2.flac", "artist": "Artist A", "album": "Album A", "codec": "FLAC", "quality_tier": "lossless"},
                {"rel_path": "Unsorted/Batch2/track2.flac", "artist": "Artist A", "album": "Album A", "codec": "FLAC", "quality_tier": "lossless"},
            ]

            preview = plan_library_categorization(tracks, root, scheme="artist_album")
            self.assertEqual(preview["summary"]["move_count"], 1)
            self.assertEqual(preview["summary"]["unchanged_count"], 1)
            self.assertEqual(preview["summary"]["conflict_count"], 1)

            result = apply_library_categorization(tracks, root, scheme="artist_album")
            self.assertEqual(result["moved_count"], 1)
            self.assertEqual(result["unchanged_count"], 1)
            self.assertEqual(result["conflict_count"], 1)
            self.assertTrue((root / "Artist B" / "Album B" / "track1.flac").is_file())
            self.assertTrue((root / "Artist B" / "Album B" / "track1.lrc").is_file())
            # Conflict file was NOT overwritten and source still exists
            self.assertEqual(f2.read_bytes(), b"flac2")
            self.assertTrue(f3.is_file())
            # Empty Unsorted/Batch1 was removed, root still exists
            self.assertFalse(inbox.exists())
            self.assertTrue(root.exists())

    def test_sidecar_kept_when_sibling_audio_remains_and_scope_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared_dir = root / "Mixed"
            shared_dir.mkdir()
            a1 = shared_dir / "song.m4a"
            a1.write_bytes(b"m4a-copy")
            a2 = shared_dir / "song.flac"
            a2.write_bytes(b"flac-copy")
            sc = shared_dir / "song.ttml"
            sc.write_text("<tt/>", encoding="utf-8")

            other_dir = root / "Other"
            other_dir.mkdir()
            u1 = other_dir / "unique.mp3"
            u1.write_bytes(b"mp3-unique")

            tracks = [
                {"rel_path": "Mixed/song.m4a", "title": "Song", "artist": "Dup Artist", "album": "Dup Album", "codec": "AAC", "quality_tier": "lossy", "size_bytes": 8},
                {"rel_path": "Mixed/song.flac", "title": "Song", "artist": "Dup Artist", "album": "Dup Album", "codec": "FLAC", "quality_tier": "lossless", "size_bytes": 9},
                {"rel_path": "Other/unique.mp3", "title": "Unique", "artist": "Solo Artist", "album": "Solo Album", "codec": "MP3", "quality_tier": "lossy", "size_bytes": 10},
            ]

            # Scope = duplicates should exclude Other/unique.mp3
            dup_plan = plan_library_categorization(tracks, root, scheme="artist_album", scope="duplicates")
            planned_sources = {item["from"] for item in dup_plan["items"]}
            self.assertEqual(planned_sources, {"Mixed/song.m4a", "Mixed/song.flac"})

            # Moving only Mixed/song.m4a leaves Mixed/song.flac behind -> sidecar must stay
            res = apply_library_categorization(
                tracks,
                root,
                scheme="artist_album",
                scope="duplicates",
                paths=["Mixed/song.m4a"],
            )
            self.assertEqual(res["moved_count"], 1)
            self.assertEqual(res["sidecars_moved"], [])
            self.assertTrue(sc.is_file())


if __name__ == "__main__":
    unittest.main()
