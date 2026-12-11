"""Fixture upstreams for the browser test; API, SQLite and worker are real."""
import sys
import subprocess
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn

from web import app as web
from web.service import data_dir, music_dir

PLAYLIST = "https://music.apple.com/gb/playlist/fixture/pl.fixture"
ALBUM = "https://music.apple.com/gb/album/fixture/123"
ARTIST = {"id": "456", "type": "artists", "name": "Fixture Artist"}
RELEASE = {"id": "123", "type": "albums", "name": "Fixture Album", "appleMusicUrl": ALBUM,
           "artworkUrl": "https://is1-ssl.mzstatic.com/image/thumb/600x600bb.jpg"}


def bridge(request, callback=None):
    if request["operation"] == "status":
        return {"online": True}
    assert request["operation"] == "probe" and request["url"] == PLAYLIST
    return {"tracks": [
        {"trackData": {"id": song, "attributes": {"name": name}},
         "availableQualities": [{"quality": "ALAC"}]}
        for song, name in (("100", "First track"), ("200", "Second track"))
    ]}


def download(request):
    if request["url"] == PLAYLIST:
        if request["track_ids"] == ["100"]:
            job = next(row for row in web.service.store.list_jobs() if row["state"] == "running")
            web.service._record_progress(job["id"], {
                "event": "progress", "data": {"phase": "downloading", "percent": 50},
            })
            try:
                deadline = time.monotonic() + 15
                while web.service.store.job_state(job["id"]) == "running" and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                with web.service._active_lock:
                    web.service._progress.pop(job["id"], None)
            return {"artifacts": []}
        assert request["track_ids"] == ["200"] and request["quality"] == "AAC"
    track_id = (request.get("track_ids") or [request["url"].rstrip("/").split("/")[-1]])[0]
    path = music_dir() / f"{track_id}.m4a"
    path.write_bytes(b"fixture publication")
    return {"artifacts": [{"path": str(path)}]}


def search(term, storefront, types=None, offset=0):
    if types == "songs":
        assert term == "Batch song Fixture artist Fixture album"
        return {"songs": [{"id": "1000", "name": "Batch song", "artist": "Fixture artist",
                           "albumName": "Fixture album"}]}
    if term == "SlowQuery":
        time.sleep(0.35)
        return {}
    assert term == "Fixture" and storefront == "gb"
    if offset:
        return {}
    return {
        "artists": [ARTIST],
        "playlists": [{"id": "pl.fixture", "type": "playlists", "name": "Fixture Playlist",
                       "appleMusicUrl": PLAYLIST}],
        "songs": [{"id": "999", "type": "songs", "name": "Fixture song",
                   "previewUrl": "https://preview.fixture.invalid/audio.wav"}],
        "music_videos": [{"id": "789", "type": "music-videos", "name": "Fixture video"}],
    }


def catalog(path, storefront):
    assert path == "music-videos/789" and storefront == "gb"
    return {"data": [{"id": "789", "type": "music-videos", "attributes": {
        "name": "Fixture video", "previews": [{"url": "https://preview.fixture.invalid/video.webm"}],
    }}]}


web.apple.search = search
web.apple.suggestions = lambda storefront="us", limit=10: {"songs": [SONG], "albums": [RELEASE], "playlists": []}
web.apple._catalog_get = catalog
web.apple.artist_discography = lambda artist_id, storefront: [RELEASE]
web.run_request = bridge
web.service.bridge_runner = download
web.service.catalog_snapshot = lambda watch: (
    {"attributes": {"name": "Fixture watch"}},
    [{"id": "300", "url": "https://music.apple.com/gb/song/300"}],
)
web.apple._developer_token = lambda: "fixture"
web.wrapper_ttml = lambda *args: None


def fixture_http(url, **kwargs):
    if "mzstatic" in url:
        return SimpleNamespace(content=b"fixture artwork", raise_for_status=lambda: None)
    if "/songs/1001/lyrics" in url:
        return SimpleNamespace(status_code=404)
    assert any(f"/songs/{song}/lyrics" in url for song in (999, 1000))
    ttml = '<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p begin="00:00:01.000">Fixture lyrics</p></div></body></tt>'
    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                           json=lambda: {"data": [{"attributes": {"ttml": ttml}}]})


web.requests = SimpleNamespace(
    get=fixture_http,
    RequestException=web.requests.RequestException,
)

if __name__ == "__main__":
    from mutagen.mp4 import MP4, MP4Cover
    from PIL import Image

    media = music_dir() / "tagged.m4a"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anullsrc", "-t", "0.1", str(media)], check=True)
    cover = BytesIO()
    Image.new("RGB", (240, 120), "navy").save(cover, "PNG")
    source = media.read_bytes()
    for filename, title, song_id in (("tagged", "Fixture local song", 999),
                                      ("batch", "Batch song", None),
                                      ("missing", "Missing lyrics song", 1001)):
        target = music_dir() / f"{filename}.m4a"
        target.write_bytes(source)
        tags = MP4(target)
        tags["\xa9nam"] = [title]
        if song_id:
            tags["cnID"] = [song_id]
        tags["\xa9ART"] = ["Fixture artist"]
        tags["\xa9alb"] = ["Fixture album"]
        tags["covr"] = [MP4Cover(cover.getvalue(), imageformat=MP4Cover.FORMAT_PNG)]
        tags.save()
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine",
                    "-t", "1.5", str(data_dir() / "audio.wav")], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=navy:size=160x90:rate=15", "-t", "1.5", "-c:v", "libvpx",
                    str(data_dir() / "video.webm")], check=True)
    uvicorn.run(web.app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8080)
