"""Exercise the real web API and worker with web_browser_server.py fixtures."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path=os.environ.get("APMYX_CHROMIUM"),
    )
    page = browser.new_page(http_credentials={
        "username": os.environ["APMYX_WEB_USER"],
        "password": os.environ["APMYX_WEB_PASSWORD"],
    })
    for filename, content_type in (("audio.wav", "audio/wav"), ("video.webm", "video/webm")):
        page.route(
            f"https://preview.fixture.invalid/{filename}",
            lambda route, _request, path=Path(os.environ["APMYX_DATA_DIR"]) / filename, mime=content_type:
                route.fulfill(path=path, content_type=mime),
        )
    page.goto(os.environ.get("APMYX_WEB_TEST_URL", "http://127.0.0.1:8080"))
    expect(page.locator("#mount-status")).to_have_text("/music ready")
    page.get_by_label("Storefront", exact=True).first.fill("gb")
    page.get_by_label("Search Apple Music").fill("Fixture")
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page.get_by_label("Preview Fixture song")).to_be_visible()
    page.get_by_label("Preview Fixture song").evaluate("(audio) => { audio.muted = true; return audio.play(); }")
    page.wait_for_function("document.querySelector('audio').currentTime > 0.15")
    page.get_by_role("button", name="Preview video").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    video = page.locator("#video-player")
    expect(video).to_have_attribute("src", "https://preview.fixture.invalid/video.webm")
    video.evaluate("(video) => { video.muted = true; return video.play(); }")
    page.wait_for_function("document.querySelector('video').videoWidth === 160 && document.querySelector('video').currentTime > 0.15")
    page.get_by_role("button", name="Close preview").click()
    expect(page.get_by_role("dialog")).not_to_be_visible()
    expect(page.get_by_role("link", name="Download lyrics")).to_have_attribute("href", "/api/lyrics/999?storefront=gb")
    page.get_by_role("button", name="Discography").click()
    expect(page.get_by_text("Fixture Album")).to_be_visible()
    with page.expect_event("dialog") as notice:
        page.get_by_role("button", name="Save artwork").click()
    assert "123.jpg" in notice.value.message
    notice.value.accept()
    page.get_by_label("Apple Music URL").fill("https://music.apple.com/gb/artist/fixture/456")
    with page.expect_response("**/api/artists/456?storefront=gb") as discography:
        page.get_by_role("button", name="Inspect link").click()
    assert discography.value.ok
    page.get_by_label("Apple Music URL").fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
    page.get_by_role("button", name="Inspect link").click()
    expect(page.get_by_label("Select First track")).to_be_checked()
    page.get_by_role("button", name="Select none").click()
    expect(page.get_by_role("button", name="Queue selected")).to_be_disabled()
    page.get_by_label("Select Second track").check()
    page.locator("#quality").select_option("AAC")
    page.get_by_role("button", name="Queue selected").click()
    expect(page.get_by_role("status")).to_contain_text("Added to the persistent download queue.")
    page.locator('[data-page="watchlists"]').click()
    expect(page.locator("#watch-list")).to_contain_text("No playlists watched yet.")
    expect(page.locator("#favorite-status")).to_contain_text("Favorite Songs")
    page.get_by_label("Playlist link").fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
    page.get_by_role("button", name="Add watch").click()
    expect(page.locator("#watch-list")).to_contain_text("Last checked", timeout=7000)
    page.get_by_role("button", name="Pause").click()
    expect(page.get_by_role("button", name="Resume")).to_be_visible()
    page.get_by_role("button", name="Check now").click()
    page.get_by_role("button", name="Backfill").click()
    page.locator('[data-page="settings"]').click()
    expect(page.get_by_text("Live queue")).to_be_visible()
    expect(page.locator("#job-list").get_by_text("complete · attempt 1")).to_have_count(2, timeout=10000)
    page.locator('[data-page="discover"]').click()
    page.get_by_label("Select Second track").uncheck()
    page.get_by_label("Select First track").check()
    page.get_by_role("button", name="Queue selected").click()
    page.locator('[data-page="settings"]').click()
    expect(page.get_by_label("Download progress")).to_have_attribute("value", "50", timeout=7000)
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("#job-list")).to_contain_text("cancelled")
    page.get_by_role("button", name="Check wrapper").click()
    expect(page.locator("#settings-message")).to_have_text("Wrapper is connected.")
    page.get_by_text("Download and output settings").click()
    page.get_by_label("Metadata language").fill("en-GB")
    page.get_by_label("Embed artwork").uncheck()
    page.get_by_text("Metadata Tagging", exact=True).click()
    page.get_by_label("Write title", exact=True).uncheck()
    page.get_by_text("Advanced", exact=True).click()
    page.get_by_label("Network Attempts").fill("5")
    page.locator("#setting-media-token").fill("fixture")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("#settings-message")).to_have_text("Saved.")
    page.reload()
    page.locator('[data-page="settings"]').click()
    page.get_by_text("Download and output settings").click()
    expect(page.get_by_label("Metadata language")).to_have_value("en-GB")
    expect(page.get_by_label("Embed artwork")).not_to_be_checked()
    page.get_by_text("Metadata Tagging", exact=True).click()
    expect(page.get_by_label("Write title", exact=True)).not_to_be_checked()
    page.get_by_text("Advanced", exact=True).click()
    expect(page.get_by_label("Network Attempts")).to_have_value("5")
    page.locator('[data-page="library"]').click()
    page.get_by_role("button", name="Scan library").click()
    expect(page.get_by_text("Fixture local song")).to_be_visible()
    page.wait_for_function("Array.from(document.images).some(img => img.alt === 'Artwork for Fixture local song' && img.naturalWidth === 96 && img.naturalHeight === 48)")
    page.locator("#library-lyrics-format").select_option("ttml")
    local_song = page.locator(".track").filter(has_text="Fixture local song")
    local_song.get_by_role("button", name="Sync lyrics", exact=True).click()
    expect(local_song.get_by_role("button", name="Synced")).to_be_visible()
    page.get_by_role("button", name="Select eligible tracks").click()
    page.get_by_role("button", name="Sync selected lyrics").click()
    expect(page.locator("#batch-lyrics-status")).to_have_text("1 synced, 1 failed.")
    expect(page.locator(".track").filter(has_text="Missing lyrics song")).to_contain_text("Apple Music did not return lyrics")
    page.locator('[data-page="discover"]').click()
    page.get_by_label("Storefront", exact=True).first.fill("gb")
    page.get_by_label("Search Apple Music").fill("Fixture")
    page.get_by_role("button", name="Search", exact=True).click()
    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Download lyrics").click()
    assert "Fixture lyrics" in downloaded.value.path().read_text(encoding="utf-8")
    browser.close()

music = Path(os.environ["APMYX_MUSIC_DIR"])
assert (music / "200.m4a").is_file() and not (music / "100.m4a").exists()
assert (music / "300.m4a").is_file()
assert "Fixture lyrics" in (music / "tagged.ttml").read_text(encoding="utf-8")
assert "Fixture lyrics" in (music / "batch.ttml").read_text(encoding="utf-8")
assert not (music / "missing.ttml").exists()
assert (music / "Artwork" / "123.jpg").read_bytes() == b"fixture artwork"
