import tempfile
import time
import unittest
from pathlib import Path

from web.store import Store


TRACK_A = {
    "id": "101",
    "name": "First track",
    "url": "https://music.apple.com/us/song/first/101",
}
TRACK_B = {
    "id": "202",
    "name": "Second track",
    "url": "https://music.apple.com/us/song/second/202",
}


def settings(quality="ALAC"):
    return {
        "wrapper": "applemusicdecrypt",
        "watch-quality": quality,
        "alac-save-folder": "/music/ALAC",
        "aac-save-folder": "/music/AAC",
    }


class WatchStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.watch_id = self.store.create_watch(
            "https://music.apple.com/us/playlist/mix/pl.1",
            "catalog",
            "Mix",
            900,
            settings(),
        )
        self.watch = self.store.get_watch(self.watch_id)

    def test_first_complete_scan_is_baseline_without_backlog_downloads(self):
        result = self.store.observe_snapshot(self.watch, [TRACK_A, TRACK_B])
        self.assertEqual(result, {"baseline": True, "queued": 0})
        self.assertEqual(self.store.pending_count(), 0)
        self.assertTrue(self.store.get_watch(self.watch_id)["baseline_done"])

    def test_new_tracks_enqueue_once_and_removed_tracks_are_not_deleted(self):
        self.store.observe_snapshot(self.watch, [TRACK_A])
        watch = self.store.get_watch(self.watch_id)
        result = self.store.observe_snapshot(watch, [TRACK_A, TRACK_B])
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.store.observe_snapshot(watch, [TRACK_A, TRACK_B])["queued"], 0)
        self.assertEqual(self.store.pending_count(), 1)

    def test_explicit_backfill_can_queue_the_first_snapshot(self):
        self.store.request_poll(self.watch_id, backfill=True)
        watch = self.store.get_watch(self.watch_id)
        result = self.store.observe_snapshot(watch, [TRACK_A, TRACK_B])
        self.assertEqual(result, {"baseline": True, "queued": 2})

    def test_duplicates_are_suppressed_per_track_and_output_profile(self):
        self.store.observe_snapshot(self.watch, [TRACK_A])
        watch = self.store.get_watch(self.watch_id)
        self.store.observe_snapshot(watch, [TRACK_A, TRACK_B])
        second = self.store.create_watch(
            "https://music.apple.com/us/playlist/another/pl.2",
            "catalog",
            "Another",
            900,
            settings(),
        )
        self.store.observe_snapshot(self.store.get_watch(second), [TRACK_B])
        self.store.request_poll(second, backfill=True)
        result = self.store.observe_snapshot(self.store.get_watch(second), [TRACK_B])
        self.assertEqual(result["queued"], 0)
        different_profile = self.store.create_watch(
            "https://music.apple.com/us/playlist/atmos/pl.3",
            "catalog",
            "Atmos",
            900,
            settings("ATMOS"),
        )
        self.store.observe_snapshot(self.store.get_watch(different_profile), [])
        self.store.request_poll(different_profile, backfill=True)
        result = self.store.observe_snapshot(
            self.store.get_watch(different_profile), [TRACK_B]
        )
        self.assertEqual(result["queued"], 1)

    def test_restart_recovers_running_jobs_and_retry_uses_backoff(self):
        self.store.observe_snapshot(self.watch, [])
        self.store.request_poll(self.watch_id, backfill=True)
        self.store.observe_snapshot(self.store.get_watch(self.watch_id), [TRACK_A])
        job = self.store.claim_job()
        self.assertEqual(job["state"], "pending")
        # Simulate the process disappearing between claim and bridge completion.
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (job["id"],))
        recovered = Store(self.path)
        self.assertEqual(recovered.job_state(job["id"]), "pending")
        claimed = recovered.claim_job()
        recovered.finish_job(claimed["id"], False, "Temporary outage", retryable=True, now=1000)
        self.assertEqual(recovered.job_state(claimed["id"]), "pending")
        self.assertIsNone(recovered.claim_job(now=1059))
        self.assertIsNotNone(recovered.claim_job(now=1060))

    def test_cancelled_work_cannot_be_marked_delivered_afterward(self):
        self.store.observe_snapshot(self.watch, [])
        self.store.request_poll(self.watch_id, backfill=True)
        self.store.observe_snapshot(self.store.get_watch(self.watch_id), [TRACK_A])
        job = self.store.claim_job()
        self.assertTrue(self.store.cancel_job(job["id"]))
        self.store.finish_job(job["id"], True)
        self.assertEqual(self.store.job_state(job["id"]), "cancelled")
        self.assertEqual(self.store.pending_count(), 0)

    def test_incomplete_or_unmapped_track_is_not_queued(self):
        self.store.request_poll(self.watch_id, backfill=True)
        result = self.store.observe_snapshot(
            self.store.get_watch(self.watch_id),
            [{"id": "x", "name": "No catalog mapping", "url": None}],
        )
        self.assertEqual(result["queued"], 0)
        self.assertEqual(self.store.pending_count(), 0)

    def test_batch_retry_jobs_only_retries_terminal_non_complete_states(self):
        failed_id = self.store.enqueue({"url": "https://music.apple.com/us/song/a/1"})
        cancelled_id = self.store.enqueue({"url": "https://music.apple.com/us/song/b/2"})
        complete_id = self.store.enqueue({"url": "https://music.apple.com/us/song/c/3"})
        pending_id = self.store.enqueue({"url": "https://music.apple.com/us/song/d/4"})

        self.store.finish_job(failed_id, False, "boom", retryable=False)
        self.store.cancel_job(cancelled_id)
        self.store.finish_job(complete_id, True)

        retried = self.store.retry_jobs([failed_id, cancelled_id, complete_id, pending_id, "missing"])
        self.assertEqual(retried, [failed_id, cancelled_id])
        self.assertEqual(self.store.job_state(failed_id), "pending")
        self.assertEqual(self.store.job_state(cancelled_id), "pending")
        self.assertEqual(self.store.job_state(complete_id), "complete")
        self.assertEqual(self.store.job_state(pending_id), "pending")

    def test_transactional_v1_to_v2_migration_preserves_jobs_watches_and_delivery_markers(self):
        import sqlite3

        legacy_path = Path(self.tmp.name) / "legacy_v1.sqlite3"
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript(
                """
                PRAGMA user_version = 0;
                CREATE TABLE watches (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'catalog',
                    name TEXT NOT NULL DEFAULT '',
                    interval_seconds INTEGER NOT NULL DEFAULT 900,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    baseline_done INTEGER NOT NULL DEFAULT 0,
                    backfill_next INTEGER NOT NULL DEFAULT 0,
                    next_poll REAL NOT NULL DEFAULT 0,
                    last_checked REAL,
                    last_error TEXT,
                    settings_json TEXT NOT NULL,
                    created REAL NOT NULL
                );
                CREATE TABLE watch_tracks (
                    watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
                    track_id TEXT NOT NULL,
                    track_json TEXT NOT NULL,
                    first_seen REAL NOT NULL,
                    delivered REAL,
                    PRIMARY KEY (watch_id, track_id)
                );
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    track_id TEXT,
                    watch_id TEXT REFERENCES watches(id) ON DELETE SET NULL,
                    request_json TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL,
                    error TEXT,
                    created REAL NOT NULL,
                    updated REAL NOT NULL
                );
                """
            )
            conn.execute(
                """INSERT INTO watches
                   (id,url,kind,name,interval_seconds,enabled,baseline_done,backfill_next,next_poll,last_checked,last_error,settings_json,created)
                   VALUES ('w1','https://music.apple.com/us/playlist/mix/pl.1','catalog','Legacy Mix',900,1,1,0,2000.0,1100.0,NULL,'{"watch-quality":"ALAC"}',1000.0)"""
            )
            conn.execute(
                """INSERT INTO watch_tracks (watch_id,track_id,track_json,first_seen,delivered)
                   VALUES ('w1','101','{"id":"101"}',1000.0,1050.0)"""
            )
            conn.execute(
                """INSERT INTO jobs (id,track_id,watch_id,request_json,dedupe_key,state,attempts,available_at,error,created,updated)
                   VALUES ('job-pending','101','w1','{"url":"https://music.apple.com/us/song/101"}','dedupe-101','pending',2,12345.0,'Temporary',1000.0,1100.0)"""
            )
            conn.execute(
                """INSERT INTO jobs (id,track_id,watch_id,request_json,dedupe_key,state,attempts,available_at,error,created,updated)
                   VALUES ('job-running','202','w1','{"url":"https://music.apple.com/us/song/202"}','dedupe-202','running',1,1000.0,NULL,1000.0,1100.0)"""
            )
            conn.commit()
        finally:
            conn.close()

        migrated = Store(legacy_path)
        with migrated.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row["name"]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            delivered = db.execute(
                "SELECT delivered FROM watch_tracks WHERE watch_id='w1' AND track_id='101'"
            ).fetchone()["delivered"]

        self.assertEqual(version, 2)
        self.assertIn("profiles", tables)
        self.assertIn("watch_runs", tables)
        self.assertEqual(delivered, 1050.0)

        watch = migrated.get_watch("w1")
        self.assertIsNotNone(watch)
        self.assertTrue(watch["baseline_done"])
        self.assertEqual(watch["name"], "Legacy Mix")

        pending = migrated.get_job("job-pending")
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(pending["attempts"], 2)
        self.assertEqual(pending["available_at"], 12345.0)
        self.assertEqual(pending["dedupe_key"], "dedupe-101")

        running = migrated.get_job("job-running")
        self.assertEqual(running["state"], "pending")
        self.assertEqual(running["attempts"], 0)

        # Repeatable initialization must be idempotent.
        migrated_again = Store(legacy_path)
        self.assertEqual(migrated_again.get_job("job-pending")["attempts"], 2)

    def test_profile_dedupe_key_allows_different_profiles_for_same_track(self):
        p_aac = self.store.create_profile("AAC Profile", {"quality": "AAC", "watch-quality": "AAC"})
        p_alac = self.store.create_profile("ALAC Profile", {"quality": "ALAC", "watch-quality": "ALAC"})

        w_aac = self.store.create_watch(
            "https://music.apple.com/us/playlist/aac/pl.aac",
            "catalog",
            "AAC Watch",
            900,
            {**settings("AAC"), "profile-id": p_aac["id"], "profile-name": p_aac["name"]},
            profile_id=p_aac["id"],
        )
        w_alac = self.store.create_watch(
            "https://music.apple.com/us/playlist/alac/pl.alac",
            "catalog",
            "ALAC Watch",
            900,
            {**settings("ALAC"), "profile-id": p_alac["id"], "profile-name": p_alac["name"]},
            profile_id=p_alac["id"],
        )
        self.store.request_poll(w_aac, backfill=True)
        self.store.request_poll(w_alac, backfill=True)
        res_aac = self.store.observe_snapshot(self.store.get_watch(w_aac), [TRACK_A])
        res_alac = self.store.observe_snapshot(self.store.get_watch(w_alac), [TRACK_A])
        self.assertEqual(res_aac["queued"], 1)
        self.assertEqual(res_alac["queued"], 1)

    def test_watch_runs_and_dry_run_backfill_do_not_mutate_state(self):
        self.store.observe_snapshot(self.watch, [TRACK_A], now=1000.0, started_at=999.0)
        runs = self.store.list_watch_runs(self.watch_id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "ok")
        self.assertEqual(runs[0]["new_count"], 0)

        # Dry-run backfill when TRACK_A has no job yet -> would_queue
        preview = self.store.preview_backfill(self.store.get_watch(self.watch_id), [TRACK_A, TRACK_B])
        self.assertTrue(preview["dry_run"])
        self.assertEqual([t["id"] for t in preview["would_queue"]], ["101", "202"])
        self.assertEqual(preview["already_seen"], [])
        self.assertEqual(self.store.pending_count(), 0)
        self.assertEqual(len(self.store.list_watch_runs(self.watch_id)), 1)

        # Queue TRACK_B via normal snapshot, then dry-run backfill shows TRACK_B in already_seen
        self.store.observe_snapshot(self.store.get_watch(self.watch_id), [TRACK_A, TRACK_B], now=1100.0)
        preview2 = self.store.preview_backfill(self.store.get_watch(self.watch_id), [TRACK_A, TRACK_B])
        self.assertEqual([t["id"] for t in preview2["would_queue"]], ["101"])
        self.assertEqual([t["id"] for t in preview2["already_seen"]], ["202"])

        self.store.fail_watch_scan(self.watch_id, "Network timeout", now=1200.0, started_at=1199.0)
        runs = self.store.list_watch_runs(self.watch_id)
        self.assertEqual(runs[0]["status"], "error")
        self.assertEqual(runs[0]["error_count"], 1)
        self.assertIn("Network timeout", runs[0]["error_message"])

    def test_batch_retry_jobs_over_200_items(self):
        job_ids = []
        for idx in range(250):
            jid = self.store.enqueue(
                {"url": f"https://music.apple.com/us/song/test/{1000 + idx}", "quality": "ALAC"},
                dedupe_key=f"batch-250-{idx}",
            )
            self.store.claim_job()
            self.store.finish_job(jid, False, f"Failure {idx}")
            job_ids.append(jid)
        retried = self.store.retry_jobs(job_ids)
        self.assertEqual(len(retried), 250)
        jobs = {j["id"]: j for j in self.store.list_jobs(limit=0)}
        for jid in job_ids:
            self.assertEqual(jobs[jid]["state"], "pending")
            self.assertIsNone(jobs[jid]["error"])
            self.assertIsNone(jobs[jid]["error_details"])

    def test_job_error_details_persisted_and_cleared(self):
        jid = self.store.enqueue(
            {"url": "https://music.apple.com/us/song/test/999", "quality": "ALAC"},
            dedupe_key="err-detail-1",
        )
        self.store.claim_job()
        self.store.finish_job(
            jid,
            False,
            "Wrapper returned 502",
            error_details={
                "message": "Wrapper returned 502 Bad Gateway",
                "code": "wrapper_502",
                "type": "BackendError",
                "stage": "Decrypting",
                "retryable": False,
                "attempt": 1,
                "timestamp": 1700000000.0,
                "details": "Upstream stack trace line 1",
            },
        )
        job = self.store.get_job(jid)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["error"], "Wrapper returned 502")
        self.assertEqual(job["error_details"]["code"], "wrapper_502")
        self.assertEqual(job["error_details"]["stage"], "Decrypting")
        self.assertEqual(job["error_details"]["details"], "Upstream stack trace line 1")

        self.assertTrue(self.store.retry_job(jid))
        retried_job = self.store.get_job(jid)
        self.assertEqual(retried_job["state"], "pending")
        self.assertIsNone(retried_job["error"])
        self.assertIsNone(retried_job["error_details"])

    def test_get_catalog_status_for_songs_albums_playlists(self):
        # Completed album job
        album_job = self.store.enqueue(
            {"url": "https://music.apple.com/us/album/my-album/555111?l=en-US", "quality": "ALAC"},
            dedupe_key="cat-album-555111",
        )
        self.store.claim_job()
        self.store.finish_job(album_job, True)

        # Completed song-in-album (?i=) job
        song_job = self.store.enqueue(
            {"url": "https://music.apple.com/us/album/other-album/666222?i=777333", "quality": "ALAC"},
            dedupe_key="cat-song-777333",
        )
        self.store.claim_job()
        self.store.finish_job(song_job, True)

        # Library index track
        self.store.sync_library_index(
            [
                {
                    "rel_path": "Artist/Album/01 Track.m4a",
                    "mtime_ns": 1,
                    "size_bytes": 100,
                    "track_id": "888444",
                    "title": "Track",
                    "artist": "Artist",
                    "album": "Album",
                }
            ]
        )

        # Watchlist tracks from existing self.watch
        self.store.observe_snapshot(self.watch, [TRACK_A], now=1000.0)

        status = self.store.get_catalog_status()
        self.assertIn("album:555111", status["downloaded_keys"])
        self.assertIn("song:777333", status["downloaded_keys"])
        self.assertNotIn("album:666222", status["downloaded_keys"])
        self.assertIn("777333", status["downloaded_track_ids"])
        self.assertIn("888444", status["downloaded_track_ids"])
        self.assertIn("playlist:pl.1", status["watchlisted_keys"])
        self.assertIn("101", status["watchlisted_track_ids"])
        self.assertIn("song:101", status["watchlisted_keys"])

    def test_already_exists_result_details_and_watch_delivered(self):
        self.store.request_poll(self.watch_id, backfill=True)
        self.store.observe_snapshot(self.store.get_watch(self.watch_id), [TRACK_A], now=1000.0)
        job = self.store.claim_job(now=1001.0)
        self.store.finish_job(
            job["id"],
            True,
            now=1002.0,
            quality_info={
                "requested_quality": "ALAC",
                "actual_quality": "ALAC",
                "downgraded_from": None,
                "already_exists": True,
                "skipped": ["First track"],
                "skipped_count": 1,
                "status_note": "Already exists",
            },
        )
        saved = self.store.get_job(job["id"])
        self.assertEqual(saved["state"], "complete")
        self.assertTrue(saved["already_exists"])
        self.assertEqual(saved["result_details"]["skipped"], ["First track"])
        with self.store.connect() as db:
            delivered = db.execute(
                "SELECT delivered FROM watch_tracks WHERE watch_id=? AND track_id=?",
                (self.watch_id, TRACK_A["id"]),
            ).fetchone()["delivered"]
        self.assertEqual(delivered, 1002.0)

    def test_get_job_direct_lookup_beyond_1000_jobs_and_get_jobs_by_ids(self):
        created_ids = []
        for idx in range(1050):
            jid = self.store.enqueue(
                {"url": f"https://music.apple.com/us/song/s/{idx}", "quality": "ALAC"},
                dedupe_key=f"bulk-lookup-{idx}",
            )
            created_ids.append(jid)
        oldest = self.store.get_job(created_ids[0])
        self.assertIsNotNone(oldest)
        self.assertEqual(oldest["id"], created_ids[0])
        self.assertIsNone(self.store.get_job("nonexistent-id"))

        # Test >500 IDs chunking in get_jobs_by_ids
        subset = created_ids[:600] + ["missing-id"]
        fetched = self.store.get_jobs_by_ids(subset)
        self.assertEqual(len(fetched), 600)
        self.assertEqual([j["id"] for j in fetched], created_ids[:600])

    def test_query_jobs_pagination_counts_search_and_ids(self):
        j_run = self.store.enqueue({"url": "https://music.apple.com/us/song/r/1", "title": "Running Track", "artist": "Alpha"}, dedupe_key="q-1")
        self.store.claim_job()

        j_q1 = self.store.enqueue({"url": "https://music.apple.com/us/song/q/2", "title": "Queued One", "artist": "Beta"}, dedupe_key="q-2")
        j_q2 = self.store.enqueue({"url": "https://music.apple.com/us/song/q/3", "title": "Queued Two", "artist": "Alpha"}, dedupe_key="q-3")

        j_wait = self.store.enqueue({"url": "https://music.apple.com/us/song/w/4", "title": "Waiting Song"}, dedupe_key="q-4")
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET attempts=1, available_at=? WHERE id=?", (time.time() + 1000, j_wait))

        j_done = self.store.enqueue({"url": "https://music.apple.com/us/song/c/5", "title": "Done Song"}, dedupe_key="q-5")
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='complete' WHERE id=?", (j_done,))

        j_err = self.store.enqueue({"url": "https://music.apple.com/us/song/e/6", "title": "Broken Song"}, dedupe_key="q-6")
        self.store.finish_job(j_err, False, "404 not found", retryable=False)

        counts = self.store.job_counts()
        self.assertEqual(counts, {"all": 6, "downloading": 1, "queued": 2, "waiting": 1, "complete": 1, "errors": 1})

        page_all = self.store.query_jobs(limit=2, offset=0, tab="all")
        self.assertEqual(len(page_all["jobs"]), 2)
        self.assertEqual(page_all["jobs"][0]["id"], j_run)
        self.assertEqual(len(page_all["error_jobs"]), 2)
        self.assertEqual(page_all["main_total"], 4)
        self.assertEqual(page_all["error_total"], 2)

        page_q = self.store.query_jobs(limit=1, offset=1, tab="queued")
        self.assertEqual(len(page_q["jobs"]), 1)
        self.assertEqual(page_q["total"], 2)

        search = self.store.query_jobs(limit=10, offset=0, tab="all", query="alpha")
        self.assertEqual(search["counts"]["all"], 2)
        self.assertEqual({j["id"] for j in search["jobs"]}, {j_run, j_q2})

        err_ids = self.store.list_job_ids(tab="errors")
        self.assertEqual(err_ids, [(j_err, "failed")])

    def test_malformed_job_json_does_not_crash_queries_or_stall_claim(self):
        bad_id = self.store.enqueue({"url": "https://music.apple.com/us/song/bad/1", "quality": "ALAC"})
        good_id = self.store.enqueue({"url": "https://music.apple.com/us/song/good/2", "quality": "ALAC", "title": "Good"})
        with self.store.connect() as db:
            db.execute(
                """UPDATE jobs
                   SET request_json='{not-json', error_details_json='["bad"]', result_details_json='123'
                   WHERE id=?""",
                (bad_id,),
            )

        listed = self.store.list_jobs(limit=0)
        self.assertEqual(len(listed), 2)
        queried = self.store.query_jobs(limit=0, offset=0, tab="all")
        self.assertEqual(queried["total"], 2)
        searched_ids = self.store.list_job_ids(tab="all", query="good")
        self.assertEqual(searched_ids, [(good_id, "pending")])

        claimed = self.store.claim_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], good_id)
        self.assertEqual(self.store.job_state(bad_id), "failed")

    def test_finish_job_handles_non_numeric_retry_settings(self):
        job_id = self.store.enqueue({"url": "https://music.apple.com/us/song/retry/3", "quality": "ALAC"})
        self.store.claim_job()
        self.store.finish_job(
            job_id,
            False,
            "temporary error",
            retryable=True,
            max_attempts="bad",
            retry_delay="",
            retry_multiplier=None,
        )
        self.assertEqual(self.store.job_state(job_id), "pending")


if __name__ == "__main__":
    unittest.main()
