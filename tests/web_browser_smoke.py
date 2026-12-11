"""Exercise the real web API and worker with web_browser_server.py fixtures."""

import json
import os
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def ensure_details_open(page, summary_text):
    details = page.locator("details").filter(has=page.locator("summary", has_text=summary_text)).first
    if details.get_attribute("open") is None:
        details.locator("summary").click()


def check_viewport_overflow(page, viewports=(("desktop", {"width": 1280, "height": 800}), ("phone", {"width": 390, "height": 844}))):
    for viewport_name, viewport in viewports:
        page.set_viewport_size(viewport)
        for section in ("discover", "watchlists", "queue", "library", "settings"):
            page.locator(f'[data-page="{section}"]').click()
            expect(page.locator(f"#{section}")).to_be_visible()
            overflow = page.evaluate(
                "() => ({scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth})"
            )
            assert overflow["scrollWidth"] <= overflow["clientWidth"], (
                f"{viewport_name} {section}: horizontal overflow {overflow['scrollWidth']} > {overflow['clientWidth']}"
            )


def run_step(results, name, fn):
    try:
        fn()
        print(f"PASS: {name}")
        results.append((name, True, ""))
    except Exception as exc:
        print(f"FAIL: {name}: {exc}")
        results.append((name, False, str(exc)))


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path=os.environ.get("APMYX_CHROMIUM"),
    )
    page = browser.new_page(
        viewport={"width": 1280, "height": 800},
        http_credentials={
            "username": os.environ["APMYX_WEB_USER"],
            "password": os.environ["APMYX_WEB_PASSWORD"],
        },
    )
    for filename, content_type in (("audio.wav", "audio/wav"), ("video.webm", "video/webm")):
        page.route(
            f"https://preview.fixture.invalid/{filename}",
            lambda route, _request, path=Path(os.environ["APMYX_DATA_DIR"]) / filename, mime=content_type:
                route.fulfill(path=path, content_type=mime),
        )

    base_url = os.environ.get("APMYX_WEB_TEST_URL", "http://127.0.0.1:8080")
    page.goto(base_url)
    expect(page.locator("#mount-status")).to_have_text("/music ready")

    results = []

    def test_discover_and_keyboard():
        page.locator('[data-page="discover"]').click()
        page.get_by_label("Storefront", exact=True).first.fill("gb")
        page.get_by_label("Search Apple Music").fill("Fixture")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_label("Preview Fixture song")).to_be_visible()
        page.get_by_label("Preview Fixture song").evaluate("(audio) => { audio.muted = true; return audio.play(); }")
        page.wait_for_function("document.querySelector('audio').currentTime > 0.15")

        # Keyboard navigation: Escape closes preview dialog and returns focus to trigger
        preview_btn = page.get_by_role("button", name="Preview video")
        preview_btn.focus()
        preview_btn.click()
        expect(page.get_by_role("dialog")).to_be_visible()
        video = page.locator("#video-player")
        expect(video).to_have_attribute("src", "https://preview.fixture.invalid/video.webm")
        video.evaluate("(video) => { video.muted = true; return video.play(); }")
        page.wait_for_function("document.querySelector('video').videoWidth === 160 && document.querySelector('video').currentTime > 0.15")
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).not_to_be_visible()
        assert page.evaluate("document.activeElement?.textContent?.trim()") == "Preview video", "Focus did not return to Preview video button after Escape"

        expect(page.get_by_role("link", name="Download lyrics")).to_have_attribute("href", "/api/lyrics/999?storefront=gb")

        # Review tracks (probe) -> Escape closes probe panel and returns focus -> reopen & queue
        review_btn = page.get_by_role("button", name="Review tracks")
        review_btn.focus()
        review_btn.click()
        expect(page.get_by_label("Select First track")).to_be_checked()
        page.locator("#close-probe").focus()
        page.keyboard.press("Escape")
        expect(page.locator("#probe-panel")).to_be_hidden()
        assert page.evaluate("document.activeElement?.textContent?.trim()") == "Review tracks", "Focus did not return to Review tracks button after Escape"

        review_btn.click()
        expect(page.get_by_label("Select First track")).to_be_checked()
        page.get_by_role("button", name="Select none").click()
        expect(page.get_by_role("button", name="Queue selected")).to_be_disabled()
        page.get_by_label("Select Second track").check()
        page.locator("#quality").select_option("AAC")
        page.get_by_role("button", name="Queue selected").click()
        expect(page.get_by_role("status")).to_contain_text("Added to the persistent download queue.")

    def test_discover_artist_discography():
        page.locator('[data-page="discover"]').click()
        page.get_by_label("Storefront", exact=True).first.fill("gb")
        page.get_by_label("Search Apple Music").fill("Fixture")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_role("button", name="Discography")).to_be_visible()
        page.get_by_role("button", name="Discography").click()
        expect(page.get_by_text("Fixture Album")).to_be_visible(timeout=2500)
        with page.expect_event("dialog") as notice:
            page.get_by_role("button", name="Save artwork").click()
        assert "123.jpg" in notice.value.message
        notice.value.accept()
        page.get_by_label("Apple Music URL", exact=True).fill("https://music.apple.com/gb/artist/fixture/456")
        with page.expect_response("**/api/artists/456?storefront=gb", timeout=2500) as discography:
            page.get_by_role("button", name="Inspect link").click()
        assert discography.value.ok

    def test_discover_search_states_and_pagination():
        page.locator('[data-page="discover"]').click()
        # Slow search state
        page.get_by_label("Search Apple Music").fill("SlowQuery")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text('Searching Apple Music for "SlowQuery"')).to_be_visible()
        expect(page.get_by_text('No results found for "SlowQuery"')).to_be_visible()

        # Empty search via route
        page.route("**/api/search", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
        page.get_by_label("Search Apple Music").fill("EmptyQuery")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text('No results found for "EmptyQuery"')).to_be_visible()
        page.unroute("**/api/search")

        # Failed search via route
        page.route(
            "**/api/search",
            lambda route: route.fulfill(
                status=502,
                content_type="application/json",
                body=json.dumps({"detail": "Upstream search error"}),
            ),
        )
        page.get_by_label("Search Apple Music").fill("FailQuery")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text("Search failed: Upstream search error")).to_be_visible()
        expect(page.get_by_role("button", name="Retry search")).to_be_visible()
        page.unroute("**/api/search")

        # Pagination via route
        def handle_paginated(route, request):
            body = json.loads(request.post_data or "{}")
            offset = body.get("offset", 0)
            if offset == 0:
                payload = {"songs": [{"id": "901", "type": "songs", "name": "Page One Song"}]}
            elif offset == 25:
                payload = {"songs": [{"id": "902", "type": "songs", "name": "Page Two Song"}]}
            else:
                payload = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

        page.route("**/api/search", handle_paginated)
        page.get_by_label("Search Apple Music").fill("PageQuery")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text("Page One Song")).to_be_visible()
        page.get_by_role("button", name="Load more from Apple Music").click()
        expect(page.get_by_text("Page Two Song")).to_be_visible()
        page.get_by_role("button", name="Load more from Apple Music").click()
        expect(page.locator("#toast-text")).to_have_text("No more results from Apple Music.")
        page.unroute("**/api/search")

    def test_direct_download():
        page.locator('[data-page="discover"]').click()
        page.get_by_label("Apple Music URL", exact=True).fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
        page.get_by_role("button", name="Inspect link").click()
        expect(page.get_by_label("Select Second track")).to_be_visible()
        page.get_by_role("button", name="Select none").click()
        page.get_by_label("Select Second track").check()
        page.locator("#download-mode").select_option("browser")

        # Success
        page.route(
            "**/api/direct-download",
            lambda route: route.fulfill(
                status=200,
                headers={
                    "Content-Type": "audio/mp4",
                    "Content-Disposition": 'attachment; filename="direct-fixture.m4a"',
                },
                body=b"fixture direct audio",
            ),
        )
        with page.expect_download() as dl:
            page.get_by_role("button", name="Queue selected").click()
        assert dl.value.suggested_filename == "direct-fixture.m4a"
        assert dl.value.path().read_bytes() == b"fixture direct audio"
        expect(page.locator("#queue-message")).to_have_text("Direct download finished (direct-fixture.m4a).")
        page.unroute("**/api/direct-download")

        # Failure
        page.route(
            "**/api/direct-download",
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"detail": "Direct stream unavailable"}),
            ),
        )
        page.get_by_role("button", name="Queue selected").click()
        expect(page.locator("#queue-message")).to_have_text("Direct download failed: Direct stream unavailable")
        page.unroute("**/api/direct-download")
        page.locator("#download-mode").select_option("server")

    def test_watchlists_and_real_queue():
        page.locator('[data-page="watchlists"]').click()
        expect(page.locator("#watch-list")).to_contain_text("No playlists watched yet.")
        expect(page.locator("#favorite-status")).to_contain_text("Favorite Songs")
        page.get_by_label("Playlist link").fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
        page.get_by_role("button", name="Add watch").click()
        expect(page.locator("#watch-list")).to_contain_text("Last checked", timeout=7000)

        # P2: Preview backfill (dry_run: true) and History (GET /api/watches/{id}/runs)
        with page.expect_response(lambda r: "/api/watches/" in r.url and r.url.endswith("/backfill") and r.request.method == "POST") as dry_resp:
            page.get_by_role("button", name="Preview backfill").click()
        assert dry_resp.value.ok
        assert json.loads(dry_resp.value.request.post_data or "{}").get("dry_run") is True
        expect(page.locator("#watch-list")).to_contain_text("Backfill preview:")
        expect(page.locator("#watch-list")).to_contain_text("already seen")

        with page.expect_response(lambda r: "/api/watches/" in r.url and "/runs" in r.url and r.request.method == "GET") as runs_resp:
            page.get_by_role("button", name="History", exact=True).click()
        assert runs_resp.value.ok
        expect(page.locator("#watch-list")).to_contain_text("Recent run history")
        page.get_by_role("button", name="Hide history").click()

        page.get_by_role("button", name="Pause").click()
        expect(page.get_by_role("button", name="Resume")).to_be_visible()
        page.get_by_role("button", name="Check now").click()
        page.get_by_role("button", name="Backfill", exact=True).click()

        page.locator('[data-page="queue"]').click()
        expect(page.get_by_text("Live queue")).to_be_visible()
        expect(page.locator("#job-list").get_by_text("complete · attempt 1")).to_have_count(2, timeout=10000)

        page.locator('[data-page="discover"]').click()
        page.get_by_label("Apple Music URL", exact=True).fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
        page.get_by_role("button", name="Inspect link").click()
        expect(page.get_by_label("Select First track")).to_be_visible()
        page.get_by_role("button", name="Select none").click()
        page.get_by_label("Select First track").check()
        page.get_by_role("button", name="Queue selected").click()
        page.locator('[data-page="queue"]').click()
        expect(page.get_by_label("Download progress")).to_have_attribute("value", "50", timeout=7000)
        page.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.locator("#error-job-list")).to_contain_text("cancelled")

    def test_queue_retry_batch_and_focus_stability():
        page.locator('[data-page="queue"]').click()
        poll_state = {"count": 0, "retried": [], "batch_retried": [], "batch_cancelled": []}

        def jobs_handler(route):
            poll_state["count"] += 1
            now = int(time.time())
            jobs = [
                {
                    "id": "job-active",
                    "state": "running",
                    "attempts": 1,
                    "max_attempts": 3,
                    "track_id": "501",
                    "request": {"title": "Active Track", "artist": "Fixture Artist", "quality": "ALAC"},
                    "progress": {"phase": "downloading", "percent": 20 + poll_state["count"] * 5},
                },
                {
                    "id": "job-done",
                    "state": "complete",
                    "attempts": 1,
                    "max_attempts": 3,
                    "track_id": "502",
                    "request": {"title": "Completed Track", "artist": "Fixture Artist", "quality": "ALAC"},
                    "progress": None,
                },
                {
                    "id": "job-wait",
                    "state": "retry_waiting",
                    "attempts": 1,
                    "max_attempts": 3,
                    "next_run_at": now + 25,
                    "error": "Temporary network blip",
                    "track_id": "503",
                    "request": {"title": "Waiting Track", "artist": "Fixture Artist", "quality": "ALAC"},
                    "progress": None,
                },
                {
                    "id": "job-fail",
                    "state": "failed",
                    "attempts": 3,
                    "max_attempts": 3,
                    "error": "Max retries exhausted",
                    "track_id": "504",
                    "request": {"title": "Exhausted Track", "artist": "Fixture Artist", "quality": "ALAC"},
                    "progress": None,
                },
            ]
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobs": jobs}))

        page.route("**/api/jobs?*", jobs_handler)
        page.route("**/api/jobs", jobs_handler)
        page.route(
            "**/api/jobs/job-fail/retry",
            lambda route: (
                poll_state["retried"].append("job-fail"),
                route.fulfill(status=200, content_type="application/json", body='{"ok": true}'),
            ),
        )
        page.route(
            "**/api/jobs/batch-retry",
            lambda route, req: (
                poll_state["batch_retried"].extend(json.loads(req.post_data or "{}").get("job_ids", [])),
                route.fulfill(status=200, content_type="application/json", body='{"retried": ["job-fail"], "skipped": [], "jobs": []}'),
            ),
        )
        page.route(
            "**/api/jobs/batch-cancel",
            lambda route, req: (
                poll_state["batch_cancelled"].extend(json.loads(req.post_data or "{}").get("job_ids", [])),
                route.fulfill(status=200, content_type="application/json", body='{"cancelled": ["job-active", "job-wait"], "skipped": [], "jobs": []}'),
            ),
        )

        page.locator("#refresh-queue").click()
        expect(page.locator("#job-list")).to_contain_text("Active")
        expect(page.locator("#job-list")).to_contain_text("History")
        expect(page.locator("#job-list")).to_contain_text("Active Track")
        expect(page.locator("#job-list")).to_contain_text("Completed Track")
        expect(page.locator("#error-job-list")).to_contain_text("Waiting to retry")
        expect(page.locator("#error-job-list")).to_contain_text("waiting to retry")
        expect(page.locator("#error-job-list")).to_contain_text("Error / Skipped / Cancelled")
        expect(page.locator("#error-job-list")).to_contain_text("failed · attempt 3 / 3")

        # Focus stability across 3-second polling refresh (with changing snapshot so DOM re-renders)
        retry_btn = page.locator('#queue [data-job-id="job-fail"][data-role="retry"]')
        retry_btn.focus()
        before_polls = poll_state["count"]
        page.wait_for_timeout(3400)
        assert poll_state["count"] > before_polls, "Expected 3-second poll to fire"
        active_info = page.evaluate("() => ({jobId: document.activeElement?.dataset?.jobId, role: document.activeElement?.dataset?.role})")
        assert active_info == {"jobId": "job-fail", "role": "retry"}, f"Focus lost across poll: {active_info}"

        # Manual retry on exhausted job
        retry_btn.click()
        assert "job-fail" in poll_state["retried"]

        # Batch select, batch retry, batch cancel
        page.locator('#queue [data-job-id="job-fail"][data-role="select"]').check()
        page.locator('#queue [data-job-id="job-wait"][data-role="select"]').check()
        expect(page.locator("#queue-sel-count")).to_have_text("2 selected")
        expect(page.locator("#queue-batch-retry")).to_be_enabled()
        expect(page.locator("#queue-batch-cancel")).to_be_enabled()
        page.locator("#queue-batch-retry").click()
        assert "job-fail" in poll_state["batch_retried"]
        page.locator("#queue-batch-cancel").click()
        assert "job-wait" in poll_state["batch_cancelled"]

        page.unroute("**/api/jobs?*")
        page.unroute("**/api/jobs")
        page.unroute("**/api/jobs/job-fail/retry")
        page.unroute("**/api/jobs/batch-retry")
        page.unroute("**/api/jobs/batch-cancel")

    def test_settings_templates_preview():
        page.locator('[data-page="settings"]').click()
        ensure_details_open(page, "Download and output settings")
        # Token insertion + live path preview
        song_tpl = page.locator('#output-settings input[name="song-file-format"]')
        song_tpl.fill("{TrackNumber}. {SongName}")
        with page.expect_response("**/api/settings/preview-templates") as preview_resp:
            page.locator('#output-settings .token-chip', has_text="{Quality}").first.click()
        assert preview_resp.value.ok
        expect(song_tpl).to_have_value("{TrackNumber}. {SongName}{Quality}")
        expect(page.locator("#path-preview-status")).to_have_text("Live preview", timeout=2500)
        assert page.locator("#preview-song").inner_text() != "—", f"Song preview did not render: {page.locator('#preview-song').inner_text()!r}"

        # Invalid token warning/error
        with page.expect_response("**/api/settings/preview-templates"):
            song_tpl.fill("{TrackNumber}. {BadToken}")
        expect(page.locator("#preview-errors")).to_be_visible(timeout=2500)
        expect(page.locator("#preview-errors")).to_contain_text("BadToken")

    def test_settings_persistence():
        page.locator('[data-page="settings"]').click()
        page.get_by_role("button", name="Check wrapper").click()
        expect(page.locator("#settings-message")).to_have_text("Wrapper is connected.")

        ensure_details_open(page, "Download and output settings")
        page.locator('#output-settings input[name="song-file-format"]').fill("{TrackNumber}. {SongName}")
        page.get_by_label("Metadata language").fill("en-GB")
        page.get_by_label("Embed artwork").uncheck()
        ensure_details_open(page, "Metadata Tagging")
        page.get_by_label("Write title", exact=True).uncheck()
        ensure_details_open(page, "Advanced")
        page.get_by_label("Network Attempts").fill("5")
        ensure_details_open(page, "Automation & Quiet Hours")
        page.locator("#quiet-hours-enabled").check()
        page.locator("#quiet-hours-start").fill("22:30")
        page.locator("#quiet-hours-end").fill("06:45")
        page.locator("#quiet-hours-tz").fill("America/New_York")
        page.locator("#setting-media-token").fill("fixture")
        page.get_by_role("button", name="Save settings").click()
        expect(page.locator("#settings-message")).to_have_text("Saved.")

        page.reload()
        page.locator('[data-page="settings"]').click()
        ensure_details_open(page, "Download and output settings")
        expect(page.get_by_label("Metadata language")).to_have_value("en-GB")
        expect(page.get_by_label("Embed artwork")).not_to_be_checked()
        ensure_details_open(page, "Metadata Tagging")
        expect(page.get_by_label("Write title", exact=True)).not_to_be_checked()
        ensure_details_open(page, "Advanced")
        expect(page.get_by_label("Network Attempts")).to_have_value("5")
        ensure_details_open(page, "Automation & Quiet Hours")
        expect(page.locator("#quiet-hours-enabled")).to_be_checked()
        expect(page.locator("#quiet-hours-start")).to_have_value("22:30")
        expect(page.locator("#quiet-hours-end")).to_have_value("06:45")
        expect(page.locator("#quiet-hours-tz")).to_have_value("America/New_York")

    def test_library_scan_playback_download_lyrics():
        page.locator('[data-page="library"]').click()

        # Scan failure feedback
        page.route(
            "**/api/library",
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"detail": "Disk scan failed"}),
            ),
        )
        page.get_by_role("button", name="Scan library").click()
        expect(page.locator("#library-scan-status")).to_be_visible()
        expect(page.locator("#library-scan-status")).to_contain_text("Library scan failed: Disk scan failed")
        page.unroute("**/api/library")

        # Real scan
        page.get_by_role("button", name="Scan library").click()
        expect(page.get_by_text("Fixture local song")).to_be_visible()
        expect(page.locator("#library-count")).to_have_text("3 of 3 tracks")
        expect(page.locator("#library-scan-status")).to_be_hidden()
        page.wait_for_function("Array.from(document.images).some(img => img.alt === 'Artwork for Fixture local song' && img.naturalWidth === 96 && img.naturalHeight === 48)")

        # Playback
        local_song = page.locator(".lib-row").filter(has_text="Fixture local song")
        local_song.get_by_title("Play Fixture local song").click()
        expect(page.locator("#library-player-bar")).to_be_visible()
        expect(page.locator("#library-now-playing")).to_have_text("Fixture local song — Fixture artist")
        page.wait_for_function("document.getElementById('library-audio').readyState >= 1")
        page.locator("#library-player-close").click()
        expect(page.locator("#library-player-bar")).to_be_hidden()

        # Download local track
        with page.expect_download() as lib_dl:
            local_song.get_by_title("Download Fixture local song to device").click()
        assert lib_dl.value.path().stat().st_size > 0

        # Lyrics sync (single + batch)
        page.locator("#library-lyrics-format").select_option("ttml")
        local_song.get_by_role("button", name="Sync lyrics", exact=True).click()
        expect(local_song.get_by_role("button", name="Synced")).to_be_visible()
        page.get_by_role("button", name="Select eligible tracks").click()
        page.get_by_role("button", name="Sync selected lyrics").click()
        expect(page.locator("#batch-lyrics-status")).to_have_text("1 synced, 1 failed.")
        expect(page.locator(".lib-row").filter(has_text="Missing lyrics song")).to_contain_text("Apple Music did not return lyrics")

    def test_output_profiles():
        page.locator('[data-page="settings"]').click()
        page.locator("#profile-name").fill("Atmos Lounge")
        page.locator("#profile-quality").select_option("ATMOS")
        page.locator("#profile-song-format").fill("{TrackNumber}. {SongName} [{Quality}]")
        page.locator("#create-profile-btn").click()
        expect(page.locator("#profiles-list")).to_contain_text("Atmos Lounge")

        page.locator('[data-page="discover"]').click()
        page.get_by_label("Apple Music URL", exact=True).fill("https://music.apple.com/gb/playlist/fixture/pl.fixture")
        page.get_by_role("button", name="Inspect link").click()
        expect(page.get_by_label("Select First track")).to_be_visible()
        profile_opt = page.locator("#profile-select option", has_text="Atmos Lounge")
        expect(profile_opt).to_have_count(1)
        profile_val = profile_opt.get_attribute("value")
        page.locator("#profile-select").select_option(profile_val)
        expect(page.locator("#probe-meta-bar")).to_contain_text("Profile: Atmos Lounge")
        page.locator("#close-probe").click()

        page.locator('[data-page="settings"]').click()
        page.once("dialog", lambda d: d.accept())
        page.locator("#profiles-list .watch", has_text="Atmos Lounge").get_by_role("button", name="Delete").click()
        expect(page.locator("#profiles-list")).not_to_contain_text("Atmos Lounge")
        expect(page.locator("#profile-select option", has_text="Atmos Lounge")).to_have_count(0)

    def test_batch_paste_urls():
        page.locator('[data-page="discover"]').click()
        details = page.locator("#batch-paste-details")
        if details.get_attribute("open") is None:
            details.locator("summary").click()
        page.locator("#batch-urls").fill(
            "https://music.apple.com/gb/song/901\n"
            "https://music.apple.com/gb/song/901\n"
            "not-a-valid-url"
        )
        page.locator("#batch-queue-btn").click()
        expect(page.locator("#batch-paste-status")).to_have_text("1 queued, 1 duplicate skipped, 1 invalid.")
        expect(page.locator("#batch-paste-result")).to_be_visible()
        expect(page.locator("#batch-paste-result")).to_contain_text("1 queued")
        expect(page.locator("#batch-paste-result")).to_contain_text("1 duplicate skipped")
        expect(page.locator("#batch-paste-result")).to_contain_text("1 invalid")

    def test_discover_lyrics_download():
        page.locator('[data-page="discover"]').click()
        page.get_by_label("Storefront", exact=True).first.fill("gb")
        page.get_by_label("Search Apple Music").fill("Fixture")
        page.get_by_role("button", name="Search", exact=True).click()
        with page.expect_download() as downloaded:
            page.get_by_role("link", name="Download lyrics").click()
        assert "Fixture lyrics" in downloaded.value.path().read_text(encoding="utf-8")

    run_step(results, "1_viewport_overflow_baseline", lambda: check_viewport_overflow(page))
    run_step(results, "2a_discover_flow_and_keyboard", test_discover_and_keyboard)
    run_step(results, "2b_discover_artist_discography", test_discover_artist_discography)
    run_step(results, "2c_discover_search_states_pagination", test_discover_search_states_and_pagination)
    run_step(results, "3_direct_download_success_and_failure", test_direct_download)
    run_step(results, "4a_watchlists_and_real_queue", test_watchlists_and_real_queue)
    run_step(results, "4b_queue_retry_batch_and_focus_stability", test_queue_retry_batch_and_focus_stability)
    run_step(results, "5a_settings_templates_preview", test_settings_templates_preview)
    run_step(results, "5b_settings_persistence", test_settings_persistence)
    run_step(results, "5c_output_profiles", test_output_profiles)
    run_step(results, "6a_library_scan_playback_download_lyrics", test_library_scan_playback_download_lyrics)
    run_step(results, "6b_discover_lyrics_download", test_discover_lyrics_download)
    run_step(results, "7_batch_paste_urls", test_batch_paste_urls)
    run_step(results, "1b_viewport_overflow_populated", lambda: check_viewport_overflow(page))

    browser.close()

music = Path(os.environ["APMYX_MUSIC_DIR"])
assert (music / "200.m4a").is_file() and not (music / "100.m4a").exists()
assert (music / "300.m4a").is_file()
assert "Fixture lyrics" in (music / "tagged.ttml").read_text(encoding="utf-8")
assert "Fixture lyrics" in (music / "batch.ttml").read_text(encoding="utf-8")
assert not (music / "missing.ttml").exists()
if any(name == "2b_discover_artist_discography" and ok for name, ok, _ in results):
    assert (music / "Artwork" / "123.jpg").read_bytes() == b"fixture artwork"

failures = [(name, err) for name, ok, err in results if not ok]
assert not failures, f"Failed checks: {[name for name, _ in failures]}"
