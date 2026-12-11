"""Apple artwork URL sizing shared by desktop and web."""
import re


def sized_artwork_url(url, size):
    match = re.fullmatch(r"([1-9]\d{0,3})x([1-9]\d{0,3})", str(size))
    width, height = match.groups() if match else ("5000", "5000")
    if "{w}" in url and "{h}" in url:
        return url.replace("{w}", width).replace("{h}", height)
    if "w=600" in url or "h=600" in url:
        return url.replace("w=600", f"w={width}").replace("h=600", f"h={height}")
    if "w=" in url and "h=" in url:
        url = re.sub(r"([?&]w=)\d+", lambda m: m[1] + width, url)
        return re.sub(r"([?&]h=)\d+", lambda m: m[1] + height, url)
    return re.sub(r"/\d{2,4}x\d{2,4}", f"/{width}x{height}", url)
