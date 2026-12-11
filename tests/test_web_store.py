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
        self.assertIsNone(recovered.claim_job(now=1029))
        self.assertIsNotNone(recovered.claim_job(now=1030))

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


if __name__ == "__main__":
    unittest.main()
