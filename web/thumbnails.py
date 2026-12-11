"""Embedded cover extraction and small browser thumbnails."""
import base64
from io import BytesIO

from mutagen import File
from mutagen.flac import Picture
from PIL import Image, ImageOps


def embedded_cover(path):
    audio = File(path)
    if audio is None:
        return None
    pictures = getattr(audio, "pictures", [])
    if pictures:
        return pictures[0].data
    tags = audio.tags or {}
    if cover := tags.get("covr"):
        return bytes(cover[0])
    if blocks := tags.get("metadata_block_picture"):
        return Picture(base64.b64decode(blocks[0])).data
    if hasattr(tags, "getall"):
        pictures = tags.getall("APIC")
        if pictures:
            return pictures[0].data
    return None


def thumbnail_png(data):
    with Image.open(BytesIO(data)) as original:
        image = ImageOps.exif_transpose(original)
        image.thumbnail((96, 96))
        output = BytesIO()
        image.convert("RGBA").save(output, "PNG")
        return output.getvalue()
