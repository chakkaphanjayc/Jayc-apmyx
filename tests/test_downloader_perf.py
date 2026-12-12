import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.shared.downloader import (
    AdaptiveConcurrency,
    SegmentScheduler,
    ThroughputMeter,
    download_to_file,
    merge_intervals,
    subtract_intervals,
)


class _FakeStreamResponse:
    def __init__(self, data: bytes, status_code: int = 200, headers: dict | None = None):
        self._data = data
        self.status_code = status_code
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self, chunk_size: int = 65536):
        for idx in range(0, len(self._data), chunk_size):
            yield self._data[idx:idx + chunk_size]


class _FakeRangeClient:
    def __init__(self, payload: bytes, supports_range: bool = True, fail_once_on_range: bool = False):
        self.payload = payload
        self.supports_range = supports_range
        self.fail_once_on_range = fail_once_on_range
        self.requests: list[tuple[str, dict]] = []

    async def head(self, url, headers=None, follow_redirects=True):
        hdrs = {"Content-Length": str(len(self.payload))}
        if self.supports_range:
            hdrs["Accept-Ranges"] = "bytes"
        return _FakeStreamResponse(b"", status_code=200, headers=hdrs)

    def stream(self, method, url, headers=None, follow_redirects=True):
        req_headers = dict(headers or {})
        self.requests.append((method, req_headers))
        range_hdr = req_headers.get("Range")
        if self.supports_range and range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr.removeprefix("bytes=")
            start_s, _, end_s = spec.partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(self.payload) - 1
            if self.fail_once_on_range and start > 0:
                self.fail_once_on_range = False
                return _FakeStreamResponse(b"", status_code=503, headers={"Retry-After": "0"})
            chunk = self.payload[start:end + 1]
            return _FakeStreamResponse(
                chunk,
                status_code=206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(self.payload)}", "Content-Length": str(len(chunk))},
            )
        return _FakeStreamResponse(
            self.payload,
            status_code=200,
            headers={"Content-Length": str(len(self.payload))},
        )


class DownloaderPerfTests(unittest.TestCase):
    def test_interval_merge_and_subtract(self):
        merged = merge_intervals([(0, 9), (10, 19), (25, 30), (28, 35)])
        self.assertEqual(merged, [(0, 19), (25, 35)])
        rem = subtract_intervals(0, 49, merged)
        self.assertEqual(rem, [(20, 24), (36, 49)])

    def test_segment_scheduler_dynamic_halving_and_checkpoint_resume(self):
        min_split = 64 * 1024
        total = 4 * min_split
        sched = SegmentScheduler(total_length=total, max_connections=2, min_split_size=min_split)
        seg0 = sched.claim_or_steal(0)
        seg1 = sched.claim_or_steal(1)
        self.assertIsNotNone(seg0)
        self.assertIsNotNone(seg1)
        self.assertEqual((seg0.start, seg0.end), (0, 2 * min_split - 1))
        self.assertEqual((seg1.start, seg1.end), (2 * min_split, 4 * min_split - 1))

        # Worker 1 finishes early and steals half of Worker 0's active range.
        sched.advance(seg1, seg1.remaining)
        sched.release(seg1, completed=True)
        stolen = sched.claim_or_steal(1)
        self.assertIsNotNone(stolen)
        self.assertEqual(seg0.end + 1, stolen.start)
        self.assertEqual(stolen.end, 2 * min_split - 1)

        # Resume from checkpoint skips already completed bytes.
        resumed = SegmentScheduler(
            total_length=total,
            max_connections=2,
            min_split_size=min_split,
            completed_ranges=[(0, min_split - 1)],
        )
        self.assertEqual(resumed.segments[0].start, min_split)

    def test_adaptive_concurrency_aimd(self):
        aimd = AdaptiveConcurrency(initial=2, min_limit=1, max_limit=4, increase_threshold=2, base_backoff=0.05)
        self.assertEqual(aimd.record_success(), 2)
        self.assertEqual(aimd.record_success(), 3)
        limit, delay = aimd.record_throttle(retry_after=0.1)
        self.assertEqual(limit, 1)
        self.assertEqual(delay, 0.1)

    def test_throughput_meter(self):
        meter = ThroughputMeter(window_seconds=2.0)
        meter.record(1024 * 1024, now=10.0)
        meter.record(1024 * 1024, now=11.0)
        bps = meter.speed_bps(now=11.0)
        self.assertGreater(bps, 1024 * 1024)
        self.assertIsNotNone(meter.eta_seconds(1024 * 1024, now=11.0))

    def test_download_to_file_segmented_and_fallback(self):
        payload = bytes(i % 251 for i in range(512 * 1024))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Segmented download with 4 connections + retry on 503
            client = _FakeRangeClient(payload, supports_range=True, fail_once_on_range=True)
            progress_events = []
            dest1 = asyncio.run(
                download_to_file(
                    client,
                    "https://cdn.example.com/track.m4a",
                    root / "seg.m4a",
                    max_connections=4,
                    min_split_size=64 * 1024,
                    buffer_size=64 * 1024,
                    on_progress=lambda dl, tot, bps, conns: progress_events.append((dl, tot, bps, conns)),
                )
            )
            self.assertEqual(dest1.read_bytes(), payload)
            self.assertTrue(progress_events)
            self.assertGreater(len([r for r in client.requests if r[0] == "GET"]), 1)

            # Single-stream fallback when Accept-Ranges is absent
            fallback_client = _FakeRangeClient(payload, supports_range=False)
            dest2 = asyncio.run(
                download_to_file(
                    fallback_client,
                    "https://cdn.example.com/fallback.m4a",
                    root / "fallback.m4a",
                    max_connections=4,
                    min_split_size=64 * 1024,
                )
            )
            self.assertEqual(dest2.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
