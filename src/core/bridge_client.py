import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from .resources import resource_path

from backend.router.common import BackendError, snapshot, terminate_tree
from backend.shared.progress import PROGRESS_INTERVAL
from backend.shared.files import cleanup_publications


def command():
    if getattr(sys, "frozen", False):
        name = "bridge.exe" if sys.platform == "win32" else "bridge"
        path = Path(resource_path("backend/bin/bridge")) / name
        if not path.is_file():
            raise BackendError(
                "missing_dependency", "Bundled backend bridge is missing."
            )
        return [str(path)]
    return [sys.executable, resource_path("backend/bridge.py")]


def request_for(operation, url="", settings=None, **data):
    config = snapshot(settings or {})
    return {
        "version": 1,
        "request_id": uuid.uuid4().hex,
        "operation": operation,
        "wrapper": config["wrapper"],
        "settings": config,
        "url": url,
        **data,
    }


def start_process(request, scratch):
    dl_conns = (request.get("settings") or {}).get("download-connections", 4)
    process = subprocess.Popen(
        command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={
            **os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "APMYX_PROGRESS_INTERVAL_MS": str(int(PROGRESS_INTERVAL * 1000)),
            "APMYX_DOWNLOAD_CONNECTIONS": str(max(1, min(16, int(dl_conns or 4)))),
        },
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    process.stdin.write(json.dumps({**request, "work_dir": scratch}))
    process.stdin.close()
    process._apmyx_request = {**request, "work_dir": scratch}
    process._apmyx_scratch = scratch
    return process


def _resolve_idle_timeout(idle_timeout):
    if idle_timeout is not None:
        try:
            val = float(idle_timeout)
            return val if val > 0 else None
        except (TypeError, ValueError):
            return None
    raw = os.environ.get("APMYX_BRIDGE_IDLE_TIMEOUT_SECONDS", "300")
    try:
        val = float(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return 300.0


def consume(process, callback, request_id=None, idle_timeout=None):
    terminal = None
    failure = None
    effective_timeout = _resolve_idle_timeout(idle_timeout)
    lines: queue.Queue = queue.Queue()

    def logs():
        try:
            for line in process.stderr:
                logging.debug("Backend worker: %s", line.rstrip())
        except Exception:
            pass

    def read_stdout():
        try:
            for line in process.stdout:
                lines.put(("line", line))
        except Exception as exc:
            lines.put(("err", exc))
        finally:
            lines.put(("eof", None))

    reader = threading.Thread(target=logs, daemon=True)
    stdout_reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    stdout_reader.start()
    try:
        last_activity = time.monotonic()
        while True:
            if effective_timeout is None:
                kind, payload = lines.get()
            else:
                remaining = effective_timeout - (time.monotonic() - last_activity)
                if remaining <= 0:
                    terminate_tree(process)
                    raise BackendError(
                        "bridge_timeout",
                        f"Download stalled for {int(effective_timeout)}s without progress.",
                        retryable=True,
                    )
                try:
                    kind, payload = lines.get(timeout=min(1.0, remaining))
                except queue.Empty:
                    continue
            if kind == "eof":
                break
            if kind == "err":
                raise BackendError(
                    "invalid_response",
                    f"Backend bridge stream error: {payload}",
                    retryable=True,
                ) from payload
            last_activity = time.monotonic()
            line = payload
            try:
                event = json.loads(line)
            except ValueError as exc:
                raise BackendError(
                    "invalid_response", "Backend bridge returned malformed output."
                ) from exc
            if event.get("version") != 1 or (
                request_id and event.get("request_id") != request_id
            ):
                raise BackendError(
                    "invalid_response", "Backend bridge protocol mismatch."
                )
            if terminal is not None:
                raise BackendError(
                    "invalid_response", "Backend emitted events after completion."
                )
            if event["event"] == "error":
                failure = BackendError(
                    event.get("code", "backend_failed"),
                    event.get("message", "Backend failed."),
                    event.get("retryable", False),
                )
            if event["event"] == "complete":
                terminal = event
            callback(event)
        try:
            code = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            terminate_tree(process)
            code = process.wait(timeout=5)
        reader.join(timeout=2)
        stdout_reader.join(timeout=1)
        if failure:
            raise failure
        if code or terminal is None or not terminal.get("success"):
            raise BackendError(
                "backend_failed", "Backend exited without a successful completion."
            )
        return terminal.get("result")
    finally:
        terminate_tree(process)
        stdout_reader.join(timeout=1)
        if isinstance(getattr(process, "_apmyx_request", None), dict):
            cleanup_publications(process._apmyx_request, process._apmyx_scratch)
        for stream in (process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def run_request(request, callback=lambda event: None):
    with tempfile.TemporaryDirectory(prefix="apmyx-job-") as scratch:
        return consume(start_process(request, scratch), callback, request["request_id"])
