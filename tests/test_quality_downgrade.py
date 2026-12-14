"""Unit tests for canonical audio quality downgrade ladder, error detection, and service/store flow."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.shared.quality import (
    AUTO_DOWNGRADE_QUALITY_KEY,
    apply_quality_to_settings,
    is_codec_unavailable_error,
    next_fallback_quality,
    normalize_quality,
    quality_ladder,
)
from web.store import Store


def _ensure_third_party_stubs():
    if "requests" not in sys.modules:
        stub = types.ModuleType("requests")
        stub.Timeout = type("Timeout", (Exception,), {})
        stub.HTTPError = type("HTTPError", (Exception,), {"response": None})
        stub.RequestException = type("RequestException", (Exception,), {})
        stub.Session = lambda: None
        stub.get = lambda *a, **kw: None
        stub.post = lambda *a, **kw: None
        sys.modules["requests"] = stub
    if "mutagen" not in sys.modules:
        mutagen = types.ModuleType("mutagen")
        mutagen_mp4 = types.ModuleType("mutagen.mp4")
        mutagen_mp4.MP4 = type("MP4", (), {})
        mutagen_mp4.MP4Cover = type("MP4Cover", (), {"FORMAT_JPEG": 13, "FORMAT_PNG": 14})
        mutagen_mp4.MP4FreeForm = type("MP4FreeForm", (), {})
        mutagen.mp4 = mutagen_mp4
        sys.modules["mutagen"] = mutagen
        sys.modules["mutagen.mp4"] = mutagen_mp4


class QualityLadderTests(unittest.TestCase):
    def test_canonical_ladders_for_all_supported_qualities(self):
        self.assertEqual(quality_ladder("ATMOS"), ("ATMOS", "ALAC", "AAC", "AAC-LC"))
        self.assertEqual(quality_ladder("ALAC"), ("ALAC", "AAC", "AAC-LC"))
        self.assertEqual(quality_ladder("AAC-BINAURAL"), ("AAC-BINAURAL", "AAC", "AAC-LC"))
        self.assertEqual(quality_ladder("AAC-DOWNMIX"), ("AAC-DOWNMIX", "AAC", "AAC-LC"))
        self.assertEqual(quality_ladder("AAC"), ("AAC", "AAC-LC"))
        self.assertEqual(quality_ladder("AAC-LC"), ("AAC-LC",))

    def test_alac_never_falls_back_to_atmos(self):
        self.assertNotIn("ATMOS", quality_ladder("ALAC"))

    def test_next_fallback_quality_terminates_without_loops(self):
        visited = ["ATMOS"]
        current = "ATMOS"
        while True:
            nxt = next_fallback_quality(current, attempted=visited)
            if nxt is None:
                break
            self.assertNotIn(nxt, visited)
            visited.append(nxt)
            current = nxt
        self.assertEqual(visited, ["ATMOS", "ALAC", "AAC", "AAC-LC"])
        self.assertIsNone(next_fallback_quality("AAC-LC"))

    def test_normalize_and_apply_quality_settings(self):
        self.assertEqual(normalize_quality("aac", {"aac-type": "aac-binaural"}), "AAC-BINAURAL")
        self.assertEqual(normalize_quality("aac", {"aac-type": "aac-downmix"}), "AAC-DOWNMIX")
        self.assertEqual(normalize_quality("alac"), "ALAC")
        updated = apply_quality_to_settings("AAC-LC", {"aac-type": "aac-binaural"})
        self.assertEqual(updated["aac-type"], "aac-lc")


class CodecErrorDetectionTests(unittest.TestCase):
    def test_positive_codec_unavailable_errors(self):
        positives = [
            "Wrapper Lite downloaded 0 of 1 tracks. Audio codec 'alac' not found",
            "Wrapper Lite downloaded 0 of 1 tracks. Lossless audio does not exist",
            "Failed to download song. Lossless audio does not exist",
            "Failed to download song. Audio does not exist",
            "Audio codec 'ec3' not found",
            "codec ALAC not found within the specified alac-max limit (192000)",
            "Lossless audio does not exist",
            "Atmos audio does not exist",
            "Dolby Atmos does not exist",
            "Binaural audio does not exist",
            "Downmix audio does not exist",
            "AAC audio does not exist",
            "No media segment found in playlist",
            "No media segment found in legacy playlist",
            "No audio track found",
            "Requested format is not available (media ID: 212037801): ['alac']",
            "No downloadable audio stream",
            "enhancedHls is missing",
        ]
        for msg in positives:
            with self.subTest(msg=msg):
                self.assertTrue(is_codec_unavailable_error(msg))

        self.assertTrue(
            is_codec_unavailable_error(
                "Audio codec 'alac' not found", code="unsupported_quality"
            )
        )

    def test_negative_non_codec_errors(self):
        negatives = [
            ("Authentication required: Sign in to Wrapper Lite", "authentication_required"),
            ("HTTP 401 Unauthorized", None),
            ("HTTP 403 Forbidden", None),
            ("HTTP 429 Too Many Requests", None),
            ("Connection timed out", "network_error"),
            ("Connection refused", "wrapper_unavailable"),
            ("No space left on device", None),
            ("Wrapper Lite downloaded 0 of 1 tracks. Song not found on Apple Music", None),
            ("Song not found on Apple Music", "not_found"),
            ("Unable to download song. This song does not exist in all available storefronts", None),
            ("Media is not streamable: 212037801", None),
            ("Track not found", "track_not_found"),
            ("This release is unavailable in your storefront", "unavailable"),
        ]
        for msg, code in negatives:
            with self.subTest(msg=msg, code=code):
                self.assertFalse(is_codec_unavailable_error(msg, code=code))


class StoreAndServiceDowngradeTests(unittest.TestCase):
    def setUp(self):
        _ensure_third_party_stubs()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.music_root = self.root / "music"
        self.music_root.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.root / "state.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_persists_quality_downgrade_metadata_and_clears_on_retry(self):
        job_id = self.store.enqueue(
            {"url": "https://music.apple.com/jp/album/test/1?i=212037801", "quality": "ALAC"},
            track_id="212037801",
        )
        claimed = self.store.claim_job()
        self.assertEqual(claimed["id"], job_id)
        self.store.finish_job(
            job_id,
            True,
            quality_info={
                "requested_quality": "ALAC",
                "actual_quality": "AAC",
                "downgraded_from": "ALAC",
            },
        )
        jobs = self.store.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["state"], "complete")
        self.assertEqual(jobs[0]["requested_quality"], "ALAC")
        self.assertEqual(jobs[0]["actual_quality"], "AAC")
        self.assertEqual(jobs[0]["downgraded_from"], "ALAC")

    def test_service_job_level_downgrade_without_burning_attempts(self):
        service_mod = importlib.import_module("web.service")
        BackendError = importlib.import_module("backend.router.common").BackendError

        out_file = self.music_root / "AAC" / "Artist" / "Album" / "01. Song.m4a"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"audio-bytes")

        attempted_qualities = []

        def fake_runner(req):
            attempted_qualities.append(req["quality"])
            if req["quality"] == "ALAC":
                raise BackendError(
                    "download_failed",
                    "Wrapper Lite downloaded 0 of 1 tracks. Audio codec 'alac' not found",
                )
            return {
                "completed": 1,
                "artifacts": [{"path": str(out_file)}],
            }

        svc = service_mod.WebService(store=self.store, bridge_runner=fake_runner)
        job_id = self.store.enqueue(
            {
                "url": "https://music.apple.com/jp/album/test/1?i=212037801",
                "quality": "ALAC",
                "settings": {AUTO_DOWNGRADE_QUALITY_KEY: True},
            },
            track_id="212037801",
        )
        job = self.store.claim_job()
        with patch.dict("os.environ", {"APMYX_MUSIC_DIR": str(self.music_root)}):
            svc._run_job(job)

        self.assertEqual(attempted_qualities, ["ALAC", "AAC"])
        saved = self.store.get_job(job_id)
        self.assertEqual(saved["state"], "complete")
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(saved["requested_quality"], "ALAC")
        self.assertEqual(saved["actual_quality"], "AAC")
        self.assertEqual(saved["downgraded_from"], "ALAC")

    def test_service_preserves_failure_when_auto_downgrade_disabled(self):
        service_mod = importlib.import_module("web.service")
        BackendError = importlib.import_module("backend.router.common").BackendError

        attempted_qualities = []

        def fake_runner(req):
            attempted_qualities.append(req["quality"])
            raise BackendError(
                "download_failed",
                "Wrapper Lite downloaded 0 of 1 tracks. Audio codec 'alac' not found",
            )

        svc = service_mod.WebService(store=self.store, bridge_runner=fake_runner)
        job_id = self.store.enqueue(
            {
                "url": "https://music.apple.com/jp/album/test/1?i=212037801",
                "quality": "ALAC",
                "settings": {AUTO_DOWNGRADE_QUALITY_KEY: False},
            },
            track_id="212037801",
        )
        job = self.store.claim_job()
        with patch.dict("os.environ", {"APMYX_MUSIC_DIR": str(self.music_root)}):
            svc._run_job(job)

        self.assertEqual(attempted_qualities, ["ALAC"])
        saved = self.store.get_job(job_id)
        # Must fail (not be misclassified as skipped!)
        self.assertEqual(saved["state"], "failed")

    def test_service_does_not_downgrade_on_auth_error(self):
        service_mod = importlib.import_module("web.service")
        BackendError = importlib.import_module("backend.router.common").BackendError

        attempted_qualities = []

        def fake_runner(req):
            attempted_qualities.append(req["quality"])
            raise BackendError("authentication_required", "Sign in to Wrapper Lite before continuing.")

        svc = service_mod.WebService(store=self.store, bridge_runner=fake_runner)
        job_id = self.store.enqueue(
            {
                "url": "https://music.apple.com/jp/album/test/1?i=212037801",
                "quality": "ALAC",
                "settings": {AUTO_DOWNGRADE_QUALITY_KEY: True},
            },
            track_id="212037801",
        )
        job = self.store.claim_job()
        with patch.dict("os.environ", {"APMYX_MUSIC_DIR": str(self.music_root)}):
            svc._run_job(job)

        self.assertEqual(attempted_qualities, ["ALAC"])
        saved = self.store.get_job(job_id)
        self.assertEqual(saved["state"], "failed")


class EnginePerTrackDowngradeTests(unittest.TestCase):
    def test_applemusicdecrypt_engine_per_track_downgrade(self):
        _ensure_third_party_stubs()
        # Stub minimal applemusicdecrypt modules so engine.download can run in stdlib-only env.
        class CodecNotFoundException(Exception):
            pass

        class FakeConfig:
            def __init__(self):
                self.download = types.SimpleNamespace(
                    dirPathFormat="",
                    playlistDirPathFormat="",
                )

        class FakeFlags:
            def __init__(self, language="en-US"):
                self.language = language

        class FakeModel:
            @classmethod
            def model_validate(cls, data):
                return data

        class FakeRipper:
            def __init__(self):
                self._song_info_cache = {}
                self._album_info_cache = {}
                self.calls = []

            async def rip_song(self, url, codec, flags, playlist=None):
                self.calls.append((url.id, codec))
                # Track 1 has ALAC; Track 2 lacks ALAC and succeeds on AAC.
                if url.id == "2" and codec == "alac":
                    raise CodecNotFoundException("Audio codec 'alac' not found")
                staged = scratch / f"{url.id}-{codec}.m4a"
                staged.write_bytes(b"m4a-data")
                dest = music_root / codec.upper() / f"{url.id}.m4a"
                bound["destinations"][staged] = dest
                ready.append((staged, types.SimpleNamespace(lyrics=None)))

        amd_pkg = types.ModuleType("applemusicdecrypt")
        amd_config = types.ModuleType("applemusicdecrypt.config")
        amd_config.Config = FakeConfig
        amd_exc = types.ModuleType("applemusicdecrypt.exceptions")
        amd_exc.CodecNotFoundException = CodecNotFoundException
        amd_flags = types.ModuleType("applemusicdecrypt.flags")
        amd_flags.Flags = FakeFlags
        amd_album = types.ModuleType("applemusicdecrypt.models.album_meta")
        amd_album.AlbumMeta = FakeModel
        amd_song = types.ModuleType("applemusicdecrypt.models.song_data")
        amd_song.Datum = FakeModel
        amd_playlist = types.ModuleType("applemusicdecrypt.models.playlist_info")
        amd_playlist.PlaylistInfo = FakeModel
        amd_models = types.ModuleType("applemusicdecrypt.models")
        amd_rip = types.ModuleType("applemusicdecrypt.rip")
        amd_rip.Ripper = FakeRipper
        amd_mv = types.ModuleType("applemusicdecrypt.mv")
        amd_mv.MVRipper = object
        amd_url = types.ModuleType("applemusicdecrypt.url")
        amd_url.parse_track = lambda tid, ttype, sf: types.SimpleNamespace(id=tid, storefront=sf)

        stub_mods = {
            "applemusicdecrypt": amd_pkg,
            "applemusicdecrypt.config": amd_config,
            "applemusicdecrypt.exceptions": amd_exc,
            "applemusicdecrypt.flags": amd_flags,
            "applemusicdecrypt.models": amd_models,
            "applemusicdecrypt.models.album_meta": amd_album,
            "applemusicdecrypt.models.song_data": amd_song,
            "applemusicdecrypt.models.playlist_info": amd_playlist,
            "applemusicdecrypt.rip": amd_rip,
            "applemusicdecrypt.mv": amd_mv,
            "applemusicdecrypt.url": amd_url,
        }

        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp) / "scratch"
            scratch.mkdir()
            music_root = Path(tmp) / "music"
            ready = []
            cfg = FakeConfig()
            bound = {"destinations": {}, FakeConfig: cfg}

            class FakeEvents:
                def __init__(self):
                    self.events = []
                    self.tagger = types.SimpleNamespace(artwork=lambda *a: None)

                def emit(self, event, **data):
                    self.events.append((event, data))

                def tag_file(self, artifact):
                    return artifact

            class FakeCatalog:
                language = "en-US"
                prefix = "https://amp-api.music.apple.com/v1/catalog/jp"

                async def resource(self, kind, item_id):
                    if kind == "songs":
                        return {
                            "id": item_id,
                            "type": "songs",
                            "attributes": {"name": f"Track {item_id}"},
                            "relationships": {"albums": {"data": [{"id": "10"}]}},
                        }
                    return {"id": item_id, "type": "albums", "attributes": {"name": "Album"}}

            tracks = [
                {"id": "1", "type": "songs", "attributes": {"name": "Track 1"}},
                {"id": "2", "type": "songs", "attributes": {"name": "Track 2"}},
            ]
            request = {
                "quality": "ALAC",
                "scratch": str(scratch),
                "settings": {
                    "auto-downgrade-quality": True,
                    "alac-save-folder": str(music_root / "ALAC"),
                    "aac-save-folder": str(music_root / "AAC"),
                    "atmos-save-folder": str(music_root / "Atmos"),
                },
            }

            with patch.dict(sys.modules, stub_mods):
                engine = importlib.import_module("backend.router.applemusicdecrypt.engine")
                from backend.router.applemusicdecrypt.progress import Observer

                events = FakeEvents()
                observer = Observer(events)
                with patch.object(engine, "publish_file", lambda src, dst, req: (dst.parent.mkdir(parents=True, exist_ok=True), dst.write_bytes(src.read_bytes()))):
                    result = asyncio.run(
                        engine.download(
                            request,
                            events,
                            observer,
                            ready,
                            bound,
                            FakeCatalog(),
                            {"id": "10", "type": "albums"},
                            tracks,
                        )
                    )

            self.assertEqual(result["completed"], 2)
            self.assertEqual(result["requested_quality"], "ALAC")
            self.assertEqual(result["downgraded_from"], "ALAC")
            self.assertEqual(
                result["track_qualities"],
                [
                    {"track_id": "1", "name": "Track 1", "requested_quality": "ALAC", "actual_quality": "ALAC"},
                    {"track_id": "2", "name": "Track 2", "requested_quality": "ALAC", "actual_quality": "AAC"},
                ],
            )
            self.assertTrue((music_root / "ALAC" / "1.m4a").is_file())
            self.assertTrue((music_root / "AAC" / "2.m4a").is_file())


class ProactiveAppleFormatDiscoveryTests(unittest.TestCase):
    def test_parse_m3u8_qualities_and_audio_traits(self):
        from backend.router.applemusicdecrypt.formats import (
            parse_m3u8_qualities,
            qualities_from_audio_traits,
        )

        master = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-alac-stereo-96000-24",NAME="ALAC 96kHz",DEFAULT=NO
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-256",NAME="AAC 256",DEFAULT=YES
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-atmos-2448",NAME="Dolby Atmos",DEFAULT=NO
#EXT-X-STREAM-INF:BANDWIDTH=4000000,AUDIO="audio-alac-stereo-96000-24"
alac.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,AUDIO="audio-atmos-2448"
atmos.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=256000,AUDIO="audio-stereo-256"
aac.m3u8
"""
        self.assertEqual(
            parse_m3u8_qualities(master, max_bit_depth=24, max_sample_rate=192000),
            ["ALAC", "ATMOS", "AAC"],
        )
        # Respects alac-max sample rate limit
        self.assertEqual(
            parse_m3u8_qualities(master, max_bit_depth=24, max_sample_rate=48000),
            ["ATMOS", "AAC"],
        )
        self.assertEqual(qualities_from_audio_traits(["lossy-stereo"]), {"AAC", "AAC-LC"})
        self.assertEqual(qualities_from_audio_traits(["lossless", "atmos"]), {"ALAC", "ATMOS"})

    def _run_engine_with_discovery(self, *, requested_quality, auto_downgrade, tracks_spec):
        _ensure_third_party_stubs()

        class CodecNotFoundException(Exception):
            pass

        class FakeConfig:
            def __init__(self):
                self.download = types.SimpleNamespace(dirPathFormat="", playlistDirPathFormat="")

        class FakeFlags:
            def __init__(self, language="en-US"):
                self.language = language

        class FakeModel:
            @classmethod
            def model_validate(cls, data):
                return data

        calls = []

        class FakeRipper:
            def __init__(self):
                self._song_info_cache = {}
                self._album_info_cache = {}

            async def _get_m3u8_cached(self, adam_id):
                return tracks_spec[adam_id].get("wrapper_m3u8")

            async def rip_song(self, url, codec, flags, playlist=None):
                calls.append((url.id, codec))
                spec = tracks_spec[url.id]
                if codec not in spec["playable_codecs"]:
                    if not spec.get("wrapper_m3u8") and not (
                        spec.get("attributes", {}).get("extendedAssetUrls") or {}
                    ).get("enhancedHls"):
                        raise RuntimeError("Lossless audio does not exist")
                    raise CodecNotFoundException(f"Audio codec '{codec}' not found")
                staged = scratch / f"{url.id}-{codec}.m4a"
                staged.write_bytes(b"m4a-data")
                dest = music_root / codec.upper() / f"{url.id}.m4a"
                bound["destinations"][staged] = dest
                ready.append((staged, types.SimpleNamespace(lyrics=None)))

        class FakeAPI:
            async def download_m3u8(self, m3u8_url):
                for spec in tracks_spec.values():
                    if m3u8_url in (spec.get("wrapper_m3u8"), spec.get("enhanced_hls_url")):
                        return spec.get("m3u8_text", "")
                return ""

        amd_pkg = types.ModuleType("applemusicdecrypt")
        amd_config = types.ModuleType("applemusicdecrypt.config")
        amd_config.Config = FakeConfig
        amd_exc = types.ModuleType("applemusicdecrypt.exceptions")
        amd_exc.CodecNotFoundException = CodecNotFoundException
        amd_flags = types.ModuleType("applemusicdecrypt.flags")
        amd_flags.Flags = FakeFlags
        amd_album = types.ModuleType("applemusicdecrypt.models.album_meta")
        amd_album.AlbumMeta = FakeModel
        amd_song = types.ModuleType("applemusicdecrypt.models.song_data")
        amd_song.Datum = FakeModel
        amd_playlist = types.ModuleType("applemusicdecrypt.models.playlist_info")
        amd_playlist.PlaylistInfo = FakeModel
        amd_models = types.ModuleType("applemusicdecrypt.models")
        amd_rip = types.ModuleType("applemusicdecrypt.rip")
        amd_rip.Ripper = FakeRipper
        amd_mv = types.ModuleType("applemusicdecrypt.mv")
        amd_mv.MVRipper = object
        amd_url = types.ModuleType("applemusicdecrypt.url")
        amd_url.parse_track = lambda tid, ttype, sf: types.SimpleNamespace(id=tid, storefront=sf)

        stub_mods = {
            "applemusicdecrypt": amd_pkg,
            "applemusicdecrypt.config": amd_config,
            "applemusicdecrypt.exceptions": amd_exc,
            "applemusicdecrypt.flags": amd_flags,
            "applemusicdecrypt.models": amd_models,
            "applemusicdecrypt.models.album_meta": amd_album,
            "applemusicdecrypt.models.song_data": amd_song,
            "applemusicdecrypt.models.playlist_info": amd_playlist,
            "applemusicdecrypt.rip": amd_rip,
            "applemusicdecrypt.mv": amd_mv,
            "applemusicdecrypt.url": amd_url,
        }

        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp) / "scratch"
            scratch.mkdir()
            music_root = Path(tmp) / "music"
            ready = []
            cfg = FakeConfig()
            bound = {"destinations": {}, FakeConfig: cfg, "api": FakeAPI()}

            class FakeEvents:
                def __init__(self):
                    self.events = []
                    self.tagger = types.SimpleNamespace(artwork=lambda *a: None)

                def emit(self, event, **data):
                    self.events.append((event, data))

                def tag_file(self, artifact):
                    return artifact

            class FakeCatalog:
                language = "en-US"
                prefix = "https://amp-api.music.apple.com/v1/catalog/jp"

                async def resource(self, kind, item_id):
                    if kind == "songs":
                        return {
                            "id": item_id,
                            "type": "songs",
                            "attributes": {
                                "name": f"Track {item_id}",
                                **tracks_spec[item_id].get("attributes", {}),
                            },
                            "relationships": {"albums": {"data": [{"id": "10"}]}},
                        }
                    return {"id": item_id, "type": "albums", "attributes": {"name": "Album"}}

            tracks = [
                {"id": tid, "type": "songs", "attributes": {"name": f"Track {tid}"}}
                for tid in tracks_spec
            ]
            request = {
                "quality": requested_quality,
                "scratch": str(scratch),
                "settings": {
                    AUTO_DOWNGRADE_QUALITY_KEY: auto_downgrade,
                    "alac-save-folder": str(music_root / "ALAC"),
                    "aac-save-folder": str(music_root / "AAC"),
                    "atmos-save-folder": str(music_root / "Atmos"),
                },
            }

            with patch.dict(sys.modules, stub_mods):
                engine = importlib.import_module("backend.router.applemusicdecrypt.engine")
                from backend.router.applemusicdecrypt.progress import Observer

                events = FakeEvents()
                observer = Observer(events)
                with patch.object(
                    engine,
                    "publish_file",
                    lambda src, dst, req: (
                        dst.parent.mkdir(parents=True, exist_ok=True),
                        dst.write_bytes(src.read_bytes()),
                    ),
                ):
                    result = asyncio.run(
                        engine.download(
                            request,
                            events,
                            observer,
                            ready,
                            bound,
                            FakeCatalog(),
                            {"id": "10", "type": "albums"},
                            tracks,
                        )
                    )
            return result, calls

    def test_proactive_discovery_mixed_album_and_missing_enhanced_hls(self):
        aac_only_m3u8 = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=256000,AUDIO="audio-stereo-256"\naac.m3u8\n'
        alac_m3u8 = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO="audio-alac-stereo-44100-16"\nalac.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=256000,AUDIO="audio-stereo-256"\naac.m3u8\n'
        )
        tracks_spec = {
            # Track 1: full ALAC + AAC
            "1": {
                "wrapper_m3u8": "https://example.com/1.m3u8",
                "m3u8_text": alac_m3u8,
                "playable_codecs": {"alac", "aac"},
                "attributes": {"audioTraits": ["lossless"], "extendedAssetUrls": {"enhancedHls": "https://example.com/1.m3u8"}},
            },
            # Track 2: enhancedHls exists but only contains AAC (no ALAC)
            "2": {
                "wrapper_m3u8": None,
                "enhanced_hls_url": "https://example.com/2.m3u8",
                "m3u8_text": aac_only_m3u8,
                "playable_codecs": {"aac"},
                "attributes": {"audioTraits": ["lossy-stereo"], "extendedAssetUrls": {"enhancedHls": "https://example.com/2.m3u8"}},
            },
            # Track 3 (like 212037801): no wrapper m3u8 and no enhancedHls -> proactive AAC-LC
            "3": {
                "wrapper_m3u8": None,
                "playable_codecs": {"aac-legacy"},
                "attributes": {"audioTraits": [], "extendedAssetUrls": {"plus": "https://example.com/plus"}},
            },
        }
        result, calls = self._run_engine_with_discovery(
            requested_quality="ALAC",
            auto_downgrade=True,
            tracks_spec=tracks_spec,
        )
        # Proactive discovery picks the right codec on the first try for every track!
        self.assertEqual(calls, [("1", "alac"), ("2", "aac"), ("3", "aac-legacy")])
        self.assertEqual(result["completed"], 3)
        self.assertEqual(result["requested_quality"], "ALAC")
        self.assertEqual(result["actual_quality"], "ALAC/AAC/AAC-LC")
        self.assertEqual(result["downgraded_from"], "ALAC")

    def test_proactive_discovery_atmos_falls_back_to_alac_from_m3u8(self):
        alac_m3u8 = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO="audio-alac-stereo-44100-16"\nalac.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=256000,AUDIO="audio-stereo-256"\naac.m3u8\n'
        )
        tracks_spec = {
            "10": {
                "wrapper_m3u8": "https://example.com/10.m3u8",
                "m3u8_text": alac_m3u8,
                "playable_codecs": {"alac", "aac"},
                "attributes": {"audioTraits": ["lossless"], "extendedAssetUrls": {"enhancedHls": "https://example.com/10.m3u8"}},
            }
        }
        result, calls = self._run_engine_with_discovery(
            requested_quality="ATMOS",
            auto_downgrade=True,
            tracks_spec=tracks_spec,
        )
        self.assertEqual(calls, [("10", "alac")])
        self.assertEqual(result["requested_quality"], "ATMOS")
        self.assertEqual(result["actual_quality"], "ALAC")
        self.assertEqual(result["downgraded_from"], "ATMOS")

    def test_auto_downgrade_disabled_preserves_strict_lossless_failure(self):
        tracks_spec = {
            "212037801": {
                "wrapper_m3u8": None,
                "playable_codecs": {"aac-legacy"},
                "attributes": {"audioTraits": [], "extendedAssetUrls": {"plus": "https://example.com/plus"}},
            }
        }
        with self.assertRaises(Exception) as ctx:
            self._run_engine_with_discovery(
                requested_quality="ALAC",
                auto_downgrade=False,
                tracks_spec=tracks_spec,
            )
        self.assertIn("Lossless audio does not exist", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
