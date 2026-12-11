"""Provider-facing lyric helpers shared by the desktop and web clients."""
import requests


def wrapper_ttml(settings, song_id, storefront, syllable=False):
    from backend.router.applemusicdecrypt.config import wrapper_headers
    from backend.router.common import migrate_wrapper

    settings = migrate_wrapper(settings)
    if settings.get("wrapper", "applemusicdecrypt") != "applemusicdecrypt":
        return None
    url = settings.get("applemusicdecrypt-url")
    if not url:
        return None
    response = requests.get(
        str(url).rstrip("/") + "/lyrics",
        params={"adamId": song_id, "language": settings.get("language") or "en-US",
                "region": storefront or "us", "syllable": "1" if syllable else "0"},
        headers=wrapper_headers(settings),
        timeout=(5, 30),
    )
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise ValueError(body.get("msg") or "The wrapper returned no lyrics.")
    return (body.get("data") or {}).get("lyrics")


def catalog_ttml(body):
    data = body.get("data") or []
    attrs = data[0].get("attributes", {}) if data else {}
    if attrs.get("ttml"):
        return attrs["ttml"]
    localized = attrs.get("ttmlLocalizations")
    if isinstance(localized, dict):
        localized = [localized.get("en"), *localized.values()]
    if isinstance(localized, list):
        return next((row["ttml"] for row in localized if isinstance(row, dict) and row.get("ttml")), None)
    return None
