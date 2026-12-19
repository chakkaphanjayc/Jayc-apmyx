from urllib.parse import parse_qs, parse_qsl, urljoin, urlsplit, urlunsplit

from ..common import BackendError


BASE = "https://amp-api.music.apple.com"


def _release_kind(album_name):
    lower = str(album_name or "").strip().lower()
    if lower.endswith(" - single"):
        return "single"
    if lower.endswith(" - ep"):
        return "ep"
    return "album"


def _isrc_match_score(orig_attrs, candidate):
    cand_attrs = candidate.get("attributes") or {}
    orig_dur = orig_attrs.get("durationInMillis")
    cand_dur = cand_attrs.get("durationInMillis")
    if isinstance(orig_dur, int) and isinstance(cand_dur, int):
        dur_diff = abs(cand_dur - orig_dur)
    else:
        dur_diff = 10**9
    same_kind = 0 if _release_kind(cand_attrs.get("albumName")) == _release_kind(orig_attrs.get("albumName")) else 1
    orig_traits = set(orig_attrs.get("audioTraits") or ())
    cand_traits = set(cand_attrs.get("audioTraits") or ())
    lossless_mismatch = 0 if ("lossless" not in orig_traits or "lossless" in cand_traits) else 1
    hls_missing = 0 if (cand_attrs.get("extendedAssetUrls") or {}).get("enhancedHls") else 1
    return (dur_diff > 2000, dur_diff, same_kind, lossless_mismatch, hls_missing, str(candidate.get("id") or ""))


def pick_best_isrc_candidate(orig_raw, candidates):
    """Select the closest matching song candidate for an original catalog track."""
    orig_attrs = orig_raw.get("attributes") or {}
    orig_isrc = str(orig_attrs.get("isrc") or "").strip().upper()
    valid = []
    for item in candidates or ():
        if not isinstance(item, dict) or item.get("type") != "songs":
            continue
        item_isrc = str((item.get("attributes") or {}).get("isrc") or "").strip().upper()
        if orig_isrc and item_isrc and item_isrc != orig_isrc:
            continue
        albums = (item.get("relationships") or {}).get("albums", {}).get("data") or []
        if not albums:
            continue
        valid.append(item)
    if not valid:
        return None
    valid.sort(key=lambda item: _isrc_match_score(orig_attrs, item))
    return valid[0]


async def resolve_song_for_storefronts(api, orig_raw, source_storefront, account_storefronts, language):
    """Resolve a song into one of the Wrapper Lite account's storefronts.

    Returns ``(song_raw, album_raw, storefront, remapped)`` when available
    directly or via an exact ISRC match, or ``None`` if unavailable in all
    ``account_storefronts``.
    """
    src = str(source_storefront or "").strip().lower()
    regions = []
    for region in account_storefronts or ():
        code = str(region or "").strip().lower()
        if code and code not in regions:
            regions.append(code)
    if not regions or src in regions:
        return (orig_raw, None, src, False)

    song_id = str(orig_raw.get("id") or "")
    for region in regions:
        resp = await api._request("HEAD", f"{BASE}/v1/catalog/{region}/songs/{song_id}")
        if resp.status_code == 200:
            return (orig_raw, None, src, False)

    isrc = str((orig_raw.get("attributes") or {}).get("isrc") or "").strip()
    if not isrc:
        return None

    for region in regions:
        try:
            resp = await api._request(
                "GET",
                f"{BASE}/v1/catalog/{region}/songs",
                params={
                    "filter[isrc]": isrc,
                    "include": "albums,artists,genres,composers",
                    "extend": "extendedAssetUrls",
                    "l": language,
                },
            )
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 404:
                continue
            raise
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            continue
        chosen = pick_best_isrc_candidate(orig_raw, data["data"])
        if not chosen:
            continue
        albums = (chosen.get("relationships") or {}).get("albums", {}).get("data") or []
        album_id = albums[0].get("id")
        if not album_id:
            continue
        album_resp = await api._request(
            "GET",
            f"{BASE}/v1/catalog/{region}/albums/{album_id}",
            params={
                "include": "tracks,artists,record-labels",
                "extend": "extendedAssetUrls",
                "l": language,
            },
        )
        album_data = album_resp.json()
        if not isinstance(album_data, dict) or not isinstance(album_data.get("data"), list) or not album_data["data"]:
            continue
        return (chosen, album_data["data"][0], region, True)
    return None


class Catalog:
    def __init__(self, api, storefront, language):
        self.api = api
        self.prefix = f"/v1/catalog/{storefront}/"
        self.language = language
        self.cache = {}

    async def page(self, uri, params=None):
        url = urljoin(BASE, uri)
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc != "amp-api.music.apple.com"
            or not parts.path.startswith(self.prefix)
        ):
            raise BackendError(
                "invalid_response",
                "Wrapper Lite received an invalid catalog page URL.",
            )
        query = {
            **dict(parse_qsl(parts.query, keep_blank_values=True)),
            "l": self.language,
            **(params or {}),
        }
        response = await self.api._request(
            "GET", urlunsplit(parts._replace(query="")), params=query
        )
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise BackendError(
                "invalid_response", "Apple Music returned malformed catalog metadata."
            )
        return data

    async def items(self, uri):
        values, seen = [], set()
        while uri:
            if uri in seen:
                raise BackendError(
                    "invalid_response", "Apple Music repeated a catalog pagination URL."
                )
            seen.add(uri)
            page = await self.page(uri)
            values.extend(page["data"])
            uri = page.get("next")
        return values

    async def resource(self, kind, identifier):
        key = kind, identifier
        if key not in self.cache:
            include = {
                "songs": "albums,artists,genres,composers",
                "albums": "tracks,artists,record-labels",
                "playlists": "tracks,curator",
                "music-videos": "albums,artists,genres",
                "artists": "albums,music-videos",
            }[kind]
            page = await self.page(
                self.prefix + kind + "/" + identifier,
                {"include": include, "extend": "extendedAssetUrls"},
            )
            if not page["data"]:
                raise BackendError(
                    "no_tracks", "Apple Music returned no matching media."
                )
            value = page["data"][0]
            relation = value.get("relationships", {}).get("tracks", {})
            if relation.get("next"):
                relation["data"] = relation.get("data", []) + await self.items(
                    relation["next"]
                )
                relation.pop("next", None)
            if len(self.cache) >= 16:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = value
        return self.cache[key]

    async def collection(self, url):
        parts = urlsplit(url)
        path = parts.path.strip("/").split("/")
        identifier = parse_qs(parts.query).get("i", [path[-1]])[0]
        kind = (
            "song"
            if parse_qs(parts.query).get("i")
            else path[1]
            if len(path) > 2
            else ""
        )
        resource_type = {
            "song": "songs",
            "album": "albums",
            "playlist": "playlists",
            "music-video": "music-videos",
            "artist": "artists",
        }.get(kind)
        if not resource_type:
            raise BackendError(
                "unsupported_request",
                "Wrapper Lite requires a song, album, playlist, artist or music-video URL.",
            )
        parent = await self.resource(resource_type, identifier)
        if resource_type in {"albums", "playlists"}:
            tracks = parent.get("relationships", {}).get("tracks", {}).get("data", [])
        else:
            tracks = [parent]
        return parent, tracks
