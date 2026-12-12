"""High-throughput HTTP downloader utilities (IDM dynamic segmentation, AIMD, resume).

Implements:
- IDM-style dynamic file segmentation (work-stealing / range halving) with an
  aria2-style ``min_split_size`` floor and clean single-stream fallback.
- AIMD (Additive Increase / Multiplicative Decrease) adaptive concurrency and
  jittered exponential backoff (honoring ``Retry-After``).
- Rolling-window throughput meter (bytes/sec + ETA).
- Buffered random-access ``.part`` file writes (64 KiB - 256 KiB) with JSON
  checkpointing so retries resume from completed byte intervals.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import threading
import time
from typing import Callable, Optional


DEFAULT_MIN_SPLIT_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_WRITE_BUFFER_SIZE = 256 * 1024  # 256 KiB
DEFAULT_MAX_CONNECTIONS = 4


def clamp_buffer_size(size: int | None) -> int:
    if not size:
        return DEFAULT_WRITE_BUFFER_SIZE
    return max(64 * 1024, min(1024 * 1024, int(size)))


def parse_content_range_total(header_value: str | None) -> int | None:
    """Extract total entity length from a ``Content-Range`` header, if present."""
    if not header_value:
        return None
    _, _, total_part = header_value.strip().partition("/")
    if total_part.isdigit():
        return int(total_part)
    return None


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent inclusive ``(start, end)`` byte intervals."""
    if not intervals:
        return []
    ordered = sorted((int(s), int(e)) for s, e in intervals if e >= s)
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + 1:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def subtract_intervals(
    total_start: int, total_end: int, completed: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return remaining inclusive ``(start, end)`` intervals after removing ``completed``."""
    if total_end < total_start:
        return []
    cursor = total_start
    remaining: list[tuple[int, int]] = []
    for comp_start, comp_end in merge_intervals(completed):
        if comp_end < cursor:
            continue
        if comp_start > total_end:
            break
        if comp_start > cursor:
            remaining.append((cursor, min(total_end, comp_start - 1)))
        cursor = max(cursor, comp_end + 1)
        if cursor > total_end:
            break
    if cursor <= total_end:
        remaining.append((cursor, total_end))
    return remaining


@dataclass
class SegmentRange:
    start: int
    end: int
    cursor: int
    active: bool = False
    done: bool = False
    worker_id: int | None = None

    @property
    def remaining(self) -> int:
        if self.done:
            return 0
        return max(0, self.end - self.cursor + 1)


class SegmentScheduler:
    """IDM-style dynamic byte-range scheduler with work-stealing halving."""

    def __init__(
        self,
        total_length: int,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        min_split_size: int = DEFAULT_MIN_SPLIT_SIZE,
        base_offset: int = 0,
        completed_ranges: list[tuple[int, int]] | None = None,
    ):
        self.total_length = max(0, int(total_length))
        self.base_offset = int(base_offset)
        self.max_connections = max(1, int(max_connections))
        self.min_split_size = max(64 * 1024, int(min_split_size))
        self._lock = threading.Lock()
        self.segments: list[SegmentRange] = []
        self._completed: list[tuple[int, int]] = merge_intervals(completed_ranges or [])

        if self.total_length <= 0:
            return

        total_end = self.base_offset + self.total_length - 1
        gaps = subtract_intervals(self.base_offset, total_end, self._completed)
        if not gaps:
            return

        # Decide initial split count across gaps without going below min_split_size.
        remaining_total = sum(e - s + 1 for s, e in gaps)
        target_parts = min(
            self.max_connections,
            max(1, remaining_total // self.min_split_size),
        )
        if target_parts <= len(gaps):
            for gap_start, gap_end in gaps:
                self.segments.append(
                    SegmentRange(start=gap_start, end=gap_end, cursor=gap_start)
                )
        else:
            # Subdivide larger gaps proportionally up to target_parts.
            per_gap = [1] * len(gaps)
            extra = target_parts - len(gaps)
            sizes = [e - s + 1 for s, e in gaps]
            while extra > 0:
                best_idx = max(range(len(gaps)), key=lambda i: sizes[i] / per_gap[i])
                if sizes[best_idx] // (per_gap[best_idx] + 1) < self.min_split_size:
                    break
                per_gap[best_idx] += 1
                extra -= 1
            for (gap_start, gap_end), parts in zip(gaps, per_gap):
                length = gap_end - gap_start + 1
                step = length // parts
                pos = gap_start
                for idx in range(parts):
                    seg_end = gap_end if idx == parts - 1 else pos + step - 1
                    self.segments.append(
                        SegmentRange(start=pos, end=seg_end, cursor=pos)
                    )
                    pos = seg_end + 1

    def claim_or_steal(self, worker_id: int) -> SegmentRange | None:
        """Assign an unclaimed segment or halve the largest active remaining range."""
        with self._lock:
            for seg in self.segments:
                if not seg.done and not seg.active and seg.remaining > 0:
                    seg.active = True
                    seg.worker_id = worker_id
                    return seg

            # IDM work-stealing: find active segment with largest remaining bytes.
            best: SegmentRange | None = None
            for seg in self.segments:
                if seg.active and not seg.done and seg.remaining >= 2 * self.min_split_size:
                    if best is None or seg.remaining > best.remaining:
                        best = seg
            if best is None:
                return None

            rem = best.remaining
            mid = best.cursor + (rem // 2) - 1
            if mid < best.cursor or mid >= best.end:
                return None
            stolen = SegmentRange(
                start=mid + 1,
                end=best.end,
                cursor=mid + 1,
                active=True,
                done=False,
                worker_id=worker_id,
            )
            best.end = mid
            self.segments.append(stolen)
            return stolen

    def advance(self, segment: SegmentRange, byte_count: int) -> int:
        """Advance segment cursor by ``byte_count``; returns accepted byte count."""
        with self._lock:
            if segment.done or byte_count <= 0:
                return 0
            allowed = min(byte_count, max(0, segment.end - segment.cursor + 1))
            if allowed <= 0:
                segment.done = True
                segment.active = False
                return 0
            start = segment.cursor
            segment.cursor += allowed
            self._completed = merge_intervals(self._completed + [(start, segment.cursor - 1)])
            if segment.cursor > segment.end:
                segment.done = True
                segment.active = False
            return allowed

    def release(self, segment: SegmentRange, completed: bool = False) -> None:
        with self._lock:
            segment.active = False
            segment.worker_id = None
            if completed or segment.cursor > segment.end:
                segment.done = True

    def completed_ranges(self) -> list[tuple[int, int]]:
        with self._lock:
            return list(self._completed)

    def is_complete(self) -> bool:
        with self._lock:
            return all(seg.done or seg.remaining == 0 for seg in self.segments)


class AdaptiveConcurrency:
    """AIMD concurrency controller + jittered exponential backoff."""

    def __init__(
        self,
        initial: int = 2,
        min_limit: int = 1,
        max_limit: int = 8,
        increase_threshold: int = 2,
        base_backoff: float = 0.5,
        max_backoff: float = 30.0,
    ):
        self.min_limit = max(1, int(min_limit))
        self.max_limit = max(self.min_limit, int(max_limit))
        self.limit = max(self.min_limit, min(self.max_limit, int(initial)))
        self.increase_threshold = max(1, int(increase_threshold))
        self.base_backoff = max(0.05, float(base_backoff))
        self.max_backoff = max(self.base_backoff, float(max_backoff))
        self._success_streak = 0
        self._failure_streak = 0
        self._lock = threading.Lock()

    def record_success(self) -> int:
        with self._lock:
            self._failure_streak = 0
            self._success_streak += 1
            if self._success_streak >= self.increase_threshold and self.limit < self.max_limit:
                self.limit += 1
                self._success_streak = 0
            return self.limit

    def record_throttle(self, retry_after: float | None = None) -> tuple[int, float]:
        with self._lock:
            self._success_streak = 0
            self._failure_streak += 1
            self.limit = max(self.min_limit, self.limit // 2)
            if retry_after is not None and retry_after > 0:
                delay = min(self.max_backoff, float(retry_after))
            else:
                cap = min(self.max_backoff, self.base_backoff * (2 ** (self._failure_streak - 1)))
                delay = cap * (0.5 + 0.5 * random.random())
            return self.limit, delay


class ThroughputMeter:
    """Rolling-window byte throughput and ETA calculator."""

    def __init__(self, window_seconds: float = 2.0):
        self.window_seconds = max(0.2, float(window_seconds))
        self._samples: deque[tuple[float, int]] = deque()
        self._total_bytes = 0
        self._started_at = time.monotonic()
        self._lock = threading.Lock()

    def record(self, byte_count: int, now: float | None = None) -> None:
        if byte_count <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._total_bytes += int(byte_count)
            self._samples.append((ts, int(byte_count)))
            self._evict(ts)

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def speed_bps(self, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._evict(ts)
            if not self._samples:
                return 0.0
            span = max(0.25, min(self.window_seconds, ts - self._samples[0][0] or self.window_seconds))
            total = sum(item[1] for item in self._samples)
            return total / span

    def eta_seconds(self, remaining_bytes: int, now: float | None = None) -> float | None:
        bps = self.speed_bps(now=now)
        if bps <= 0 or remaining_bytes <= 0:
            return None
        return remaining_bytes / bps


def _write_at_offset(fd: int, offset: int, data: bytes, io_lock: threading.Lock) -> None:
    if hasattr(os, "pwrite"):
        written = 0
        view = memoryview(data)
        while written < len(data):
            n = os.pwrite(fd, view[written:], offset + written)
            if n <= 0:
                raise OSError("Short pwrite")
            written += n
        return
    with io_lock:
        os.lseek(fd, offset, os.SEEK_SET)
        written = 0
        view = memoryview(data)
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write")
            written += n


def load_checkpoint(meta_path: Path) -> tuple[int | None, list[tuple[int, int]]]:
    if not meta_path.is_file():
        return None, []
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        total = payload.get("total_length")
        ranges = [(int(s), int(e)) for s, e in payload.get("completed", [])]
        return (int(total) if total else None), merge_intervals(ranges)
    except (OSError, ValueError, TypeError):
        return None, []


def save_checkpoint(meta_path: Path, total_length: int, completed: list[tuple[int, int]]) -> None:
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    tmp.write_text(
        json.dumps({"total_length": total_length, "completed": completed}),
        encoding="utf-8",
    )
    os.replace(tmp, meta_path)


async def probe_range_support(
    client,
    url: str,
    headers: dict[str, str] | None = None,
) -> tuple[int | None, bool]:
    """Return ``(content_length, accepts_ranges)`` via HEAD, falling back to 0-0 GET."""
    req_headers = dict(headers or {})
    try:
        resp = await client.head(url, headers=req_headers, follow_redirects=True)
        if resp.status_code < 400:
            length = resp.headers.get("Content-Length")
            total = int(length) if length and length.isdigit() else None
            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            if total is not None and accept_ranges:
                return total, True
    except Exception:
        pass

    probe_headers = {**req_headers, "Range": "bytes=0-0"}
    try:
        async with client.stream("GET", url, headers=probe_headers, follow_redirects=True) as resp:
            if resp.status_code == 206:
                total = parse_content_range_total(resp.headers.get("Content-Range"))
                return total, total is not None
            if resp.status_code < 400:
                length = resp.headers.get("Content-Length")
                total = int(length) if length and length.isdigit() else None
                return total, False
    except Exception:
        pass
    return None, False


async def download_to_file(
    client,
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str] | None = None,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    min_split_size: int = DEFAULT_MIN_SPLIT_SIZE,
    buffer_size: int = DEFAULT_WRITE_BUFFER_SIZE,
    max_retries: int = 4,
    on_progress: Optional[Callable[[int, int | None, float, int], None]] = None,
) -> Path:
    """Download ``url`` to ``dest_path`` using dynamic segmentation & resume.

    ``on_progress(downloaded_bytes, total_bytes, speed_bps, active_connections)``
    is invoked periodically as bytes arrive.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(dest.name + ".part")
    meta_path = dest.with_name(dest.name + ".part.meta")
    buf_size = clamp_buffer_size(buffer_size)

    total_length, accepts_ranges = await probe_range_support(client, url, headers=headers)
    meter = ThroughputMeter()

    if not accepts_ranges or not total_length or total_length < min_split_size or max_connections <= 1:
        # Single-stream fallback (supports basic resume if Range works).
        downloaded = 0
        req_headers = dict(headers or {})
        if accepts_ranges and part_path.is_file():
            existing = part_path.stat().st_size
            if total_length and existing == total_length:
                os.replace(part_path, dest)
                meta_path.unlink(missing_ok=True)
                return dest
            if existing > 0 and (not total_length or existing < total_length):
                req_headers["Range"] = f"bytes={existing}-"
                downloaded = existing
        mode = "ab" if "Range" in req_headers else "wb"
        async with client.stream("GET", url, headers=req_headers, follow_redirects=True) as resp:
            if resp.status_code == 416 and downloaded:
                os.replace(part_path, dest)
                meta_path.unlink(missing_ok=True)
                return dest
            resp.raise_for_status()
            if total_length is None:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_length = int(cl) + downloaded
            with open(part_path, mode, buffering=buf_size) as handle:
                async for chunk in resp.aiter_bytes(buf_size):
                    handle.write(chunk)
                    downloaded += len(chunk)
                    meter.record(len(chunk))
                    if on_progress:
                        on_progress(downloaded, total_length, meter.speed_bps(), 1)
        os.replace(part_path, dest)
        meta_path.unlink(missing_ok=True)
        return dest

    # Multi-connection segmented download with checkpoint resume.
    saved_total, saved_completed = load_checkpoint(meta_path)
    if saved_total != total_length or not part_path.is_file():
        saved_completed = []
    scheduler = SegmentScheduler(
        total_length=total_length,
        max_connections=max_connections,
        min_split_size=min_split_size,
        completed_ranges=saved_completed,
    )
    if scheduler.is_complete() and part_path.is_file():
        os.replace(part_path, dest)
        meta_path.unlink(missing_ok=True)
        return dest

    # Pre-allocate or open .part file for random-access writes.
    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(part_path, flags, 0o644)
    io_lock = threading.Lock()
    try:
        if hasattr(os, "ftruncate"):
            os.ftruncate(fd, total_length)
        downloaded_so_far = sum(e - s + 1 for s, e in scheduler.completed_ranges())
        count_lock = threading.Lock()
        aimd = AdaptiveConcurrency(initial=min(max_connections, max(1, len(scheduler.segments))), max_limit=max_connections)
        active_workers = 0
        last_checkpoint = time.monotonic()

        async def _worker(worker_id: int) -> None:
            nonlocal downloaded_so_far, active_workers, last_checkpoint
            while True:
                if worker_id >= aimd.limit and worker_id > 0:
                    await asyncio.sleep(0.1)
                    if scheduler.is_complete():
                        return
                    continue
                seg = scheduler.claim_or_steal(worker_id)
                if seg is None:
                    return
                with count_lock:
                    active_workers += 1
                attempts = 0
                try:
                    while not seg.done and seg.remaining > 0:
                        req_headers = dict(headers or {})
                        req_headers["Range"] = f"bytes={seg.cursor}-{seg.end}"
                        try:
                            async with client.stream("GET", url, headers=req_headers, follow_redirects=True) as resp:
                                if resp.status_code in (429, 503):
                                    ra = resp.headers.get("Retry-After")
                                    ra_sec = float(ra) if ra and ra.isdigit() else None
                                    _, delay = aimd.record_throttle(ra_sec)
                                    attempts += 1
                                    if attempts > max_retries:
                                        resp.raise_for_status()
                                    await asyncio.sleep(delay)
                                    continue
                                resp.raise_for_status()
                                async for chunk in resp.aiter_bytes(buf_size):
                                    if seg.done or seg.remaining <= 0:
                                        break
                                    accepted = scheduler.advance(seg, len(chunk))
                                    if accepted <= 0:
                                        break
                                    write_offset = seg.cursor - accepted
                                    payload = chunk[:accepted] if accepted < len(chunk) else chunk
                                    await asyncio.to_thread(_write_at_offset, fd, write_offset, payload, io_lock)
                                    meter.record(accepted)
                                    with count_lock:
                                        downloaded_so_far += accepted
                                        current_dl = downloaded_so_far
                                        current_conns = active_workers
                                    now = time.monotonic()
                                    if now - last_checkpoint >= 1.0:
                                        last_checkpoint = now
                                        save_checkpoint(meta_path, total_length, scheduler.completed_ranges())
                                    if on_progress:
                                        on_progress(current_dl, total_length, meter.speed_bps(now), current_conns)
                                    if seg.done:
                                        break
                            aimd.record_success()
                        except Exception:
                            attempts += 1
                            if attempts > max_retries:
                                raise
                            _, delay = aimd.record_throttle()
                            await asyncio.sleep(delay)
                finally:
                    with count_lock:
                        active_workers = max(0, active_workers - 1)
                    scheduler.release(seg, completed=seg.remaining == 0)

        workers = [asyncio.create_task(_worker(i)) for i in range(max_connections)]
        await asyncio.gather(*workers)
    finally:
        os.close(fd)

    os.replace(part_path, dest)
    meta_path.unlink(missing_ok=True)
    return dest
