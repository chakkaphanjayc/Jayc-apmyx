"""Read-only Apple Music catalog/library access for search and watch snapshots."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests

from backend.shared.token import DeveloperTokenProvider

ROOT = Path(__file__).resolve().parents[1]
AMP = "https://amp-api.music.apple.com"
MUSIC_HOSTS = {"music.apple.com", "classical.music.apple.com", "beta.music.apple.com"}
_tokens = DeveloperTokenProvider(requests.Session())


def validate_music_url(value):
    parts = urlsplit(str(value or "").strip())
    if parts.scheme != "https" or parts.hostname not in MUSIC_HOSTS:
        raise ValueError("Use an HTTPS Apple Music link.")
    return parts


def _developer_token():
    return _tokens.get()


def _catalog_get(path, storefront, params=None):
    response = _tokens.get_response(
        f"{AMP}/v1/catalog/{storefront}/{path.lstrip('/')}",
        storefront,
        params=params,
        timeout=30,
    )
    if response.status_code in (401, 403):
        raise RuntimeError("Apple Music catalog access was rejected.")
    response.raise_for_status()
    return response.json()


def search(term, storefront="us", types="songs,albums,artists,music-videos,playlists", offset=0):
    from src.core.parsers.catalog import parse_api_item

    params = {"term": term, "types": types, "limit": 25}
    if offset and int(offset) > 0:
        params["offset"] = int(offset)
    data = _catalog_get("search", storefront, params)
    result = {}
    for kind, body in data.get("results", {}).items():
        result[kind.replace("-", "_")] = [
            parsed
            for item in body.get("data", [])
            if (parsed := parse_api_item(item))
        ]
    return result


def suggestions(storefront="us", limit=10):
    from src.core.parsers.catalog import parse_api_item

    data = _catalog_get(
        "charts",
        storefront,
        {"types": "songs,albums,playlists", "limit": max(1, min(25, int(limit or 10)))},
    )
    results = {}
    for kind, buckets in (data.get("results") or {}).items():
        items = []
        seen = set()
        for bucket in buckets or []:
            for raw in bucket.get("data", []):
                parsed = parse_api_item(raw)
                if parsed and parsed.get("id") not in seen:
                    seen.add(parsed.get("id"))
                    items.append(parsed)
        results[kind.replace("-", "_")] = items
    return results


def artist_discography(artist_id, storefront="us"):
    data = _catalog_get(
        f"artists/{artist_id}",
        storefront,
        {"include": "albums,music-videos", "views": "full-albums,compilation-albums,live-albums,singles"},
    )
    artist = (data.get("data") or [{}])[0]
    groups = list(artist.get("views", {}).values())
    groups.extend(relation for key, relation in artist.get("relationships", {}).items()
                  if key in {"albums", "music-videos"})
    from src.core.parsers.catalog import parse_api_item

    result = {}
    prefix = f"/v1/catalog/{storefront}/artists/{artist_id}/"
    for relation in groups:
        page = relation
        seen = set()
        while True:
            for raw in page.get("data", []):
                key = (raw.get("type"), raw.get("id"))
                if key not in result and (item := parse_api_item(raw)):
                    result[key] = item
            if not (next_url := page.get("next")):
                break
            parsed = urlsplit(next_url)
            if (
                (parsed.netloc and parsed.netloc != "amp-api.music.apple.com")
                or not parsed.path.startswith(prefix)
                or next_url in seen
            ):
                raise ValueError("Apple Music returned an unexpected discography pagination link.")
            seen.add(next_url)
            path = parsed.path.removeprefix(f"/v1/catalog/{storefront}/")
            page = _catalog_get(path, storefront, dict(parse_qsl(parsed.query)))
            _page_tracks(page)
    return list(result.values())


def _track(raw, storefront="us"):
    attrs = raw.get("attributes") or {}
    catalog_id = (attrs.get("playParams") or {}).get("catalogId")
    if raw.get("type") == "songs":
        catalog_id = raw.get("id")
    url = attrs.get("url") if raw.get("type") == "songs" else None
    if catalog_id and str(catalog_id).isdigit():
        url = url or f"https://music.apple.com/{storefront}/song/{catalog_id}"
    return {
        "id": str(catalog_id or raw.get("id") or ""),
        "type": raw.get("type"),
        "name": attrs.get("name") or str(raw.get("id") or ""),
        "artist": attrs.get("artistName") or "",
        "album": attrs.get("albumName") or "",
        "url": url,
        "attributes": attrs,
    }


def _playlist_tracks(data):
    playlists = data.get("data")
    if not isinstance(playlists, list) or not playlists:
        raise ValueError("Apple Music did not return the requested playlist.")
    playlist = playlists[0]
    return playlist, playlist["relationships"]["tracks"]


def _page_tracks(page):
    tracks = page.get("data")
    if not isinstance(tracks, list):
        raise ValueError("Apple Music returned an incomplete playlist page.")
    return tracks


def _snapshot_public(url, storefront="us"):
    parts = validate_music_url(url)
    album_match = re.search(r"/album/(?:[^/]+/)?(\d+)", parts.path)
    if album_match:
        album_id = album_match.group(1)
        data = _catalog_get(f"albums/{album_id}", storefront, {"include": "tracks"})
        albums = data.get("data")
        if not isinstance(albums, list) or not albums:
            raise ValueError("Apple Music did not return the requested album.")
        album = albums[0]
        relation = (album.get("relationships") or {}).get("tracks") or {}
        tracks = list(_page_tracks(relation))
        return album, [
            _track(item, storefront)
            for item in tracks
            if item.get("type") in {"songs", "music-videos"}
        ]
    match = re.search(r"/playlist/[^/]+/(pl\.[^/?]+)|/playlist/([^/?]+)", parts.path)
    playlist_id = (match.group(1) or match.group(2)) if match else None
    if not playlist_id:
        raise ValueError("The link must point to an Apple Music playlist or album.")
    data = _catalog_get(
        f"playlists/{playlist_id}", storefront, {"include": "tracks", "limit[tracks]": 100}
    )
    playlist, relation = _playlist_tracks(data)
    tracks = list(_page_tracks(relation))
    next_url = relation.get("next")
    seen = set()
    while next_url:
        parsed = urlsplit(next_url)
        prefix = f"/v1/catalog/{storefront}/playlists/{playlist_id}/tracks"
        if (parsed.netloc and parsed.netloc != "amp-api.music.apple.com"
                or parsed.path != prefix or next_url in seen):
            raise ValueError("Apple Music returned an unexpected pagination link.")
        seen.add(next_url)
        path = parsed.path.removeprefix(f"/v1/catalog/{storefront}/")
        page = _catalog_get(path, storefront, dict(parse_qsl(parsed.query)))
        tracks.extend(_page_tracks(page))
        next_url = page.get("next")
    return playlist, [_track(item, storefront) for item in tracks if item.get("type") == "songs"]


def _read_library(settings, read):
    if settings.get("wrapper") != "wrapper-v2":
        raise RuntimeError(
            "Authenticated library playlists currently require Wrapper v2; sign in there first."
        )
    runtime = ROOT / "backend" / "runtime"
    if runtime.is_dir() and str(runtime) not in sys.path:
        sys.path.insert(0, str(runtime))
    from gamdl.api.apple_music import AppleMusicApi
    from gamdl.api.wrapper import WrapperApi

    async def run():
        wrapper = await WrapperApi.create(
            base_url=settings.get("wrapper-v2-url", "http://127.0.0.1")
        )
        api = None
        try:
            api = await AppleMusicApi.create_from_wrapper(
                wrapper, language=settings.get("language") or "en-US"
            )
            return await read(api)
        finally:
            if api:
                await api.client.aclose()
            await wrapper.client.aclose()

    return asyncio.run(run())


async def _library_pages(api, page):
    items = list(_page_tracks(page))
    href = page.get("href") or ""
    seen = set()
    while next_uri := page.get("next"):
        if next_uri in seen:
            raise ValueError("Apple Music returned a repeated pagination link.")
        seen.add(next_uri)
        page = await api.get_extended_api_data(next_uri, href)
        items.extend(_page_tracks(page))
    return items


def library_playlists(settings):
    async def read(api):
        playlists = await _library_pages(api, await api.get_library_playlists())
        return [
            {"id": item["id"], "name": item.get("attributes", {}).get("name")}
            for item in playlists
        ]

    return _read_library(settings, read)


def _snapshot_library(url, settings):
    parts = validate_music_url(url)
    match = re.fullmatch(r".*/playlist/(?:[^/]+/)?((?:p|pl)\.[A-Za-z0-9._-]+)/?", parts.path)
    if not match:
        raise ValueError("Paste a library playlist link with its Apple Music playlist ID.")

    async def read(api):
        playlist, relation = _playlist_tracks(await api.get_library_playlist(match[1]))
        tracks = await _library_pages(api, relation)
        return playlist, [
            _track(item, settings.get("storefront", "us"))
            for item in tracks if item.get("type") in {"library-songs", "songs"}
        ]

    return _read_library(settings, read)


def playlist_snapshot(watch):
    if watch["kind"] in {"library", "favorites"}:
        return _snapshot_library(watch["url"], watch["settings"])
    return _snapshot_public(
        watch["url"], watch["settings"].get("storefront", "us")
    )


def favorite_songs_availability(settings):
    """Do not infer a Favorite Songs resource from its localized display name."""
    if settings.get("wrapper") != "wrapper-v2":
        return {
            "available": False,
            "verified": False,
            "message": "Favorite Songs requires an authenticated Wrapper v2 library session. No account is configured.",
        }
    playlist_id = os.environ.get("APMYX_VERIFIED_FAVORITE_PLAYLIST_ID", "")
    if re.fullmatch(r"(?:p|pl)\.[A-Za-z0-9._-]+", playlist_id):
        return {
            "available": True,
            "verified": True,
            "url": f"https://music.apple.com/{settings.get('storefront', 'us')}/playlist/{playlist_id}",
            "message": "Favorite Songs is configured with the playlist ID verified by your administrator.",
        }
    return {
        "available": False,
        "verified": False,
        "message": "Apple's signed-in library resource has not been verified for this account. Ordinary library playlists remain available.",
    }

