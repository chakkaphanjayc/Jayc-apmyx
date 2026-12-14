"""Background Wrapper Lite lifecycle and interactive Apple sign-in for the web UI."""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import socket
import threading
import time
from collections import deque
from pathlib import Path

LOGGER = logging.getLogger("apmyx.wrapper")
ROOT = Path(__file__).resolve().parents[1]
SETUP_QEMU_PATH = ROOT / "scripts" / "wrappers" / "setup_qemu.py"


def _load_setup_qemu():
    spec = importlib.util.spec_from_file_location("apmyx_setup_qemu", SETUP_QEMU_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _default_accel() -> str:
    override = os.environ.get("APMYX_WRAPPER_ACCEL", "").strip().lower()
    if override in {"kvm", "tcg", "auto"}:
        return override
    if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK):
        return "kvm"
    return "tcg"


def _sanitize_line(line: str) -> str:
    text = line.strip()
    if not text:
        return ""
    text = re.sub(r"(?i)(password|token|secret|cookie|authorization)[^\s,;]*", r"\1=[redacted]", text)
    return text[:240]


def _summarize_log_reason(lines: list[str]) -> str:
    """Pick the most informative recent log line for concise error reporting."""
    if not lines:
        return ""
    for marker in (
        "[apmyx] service-failed",
        "[apmyx] session-disk-failed",
        "[apmyx] service-exited",
        "[service-error.log]",
    ):
        for line in reversed(lines):
            if marker in line:
                return line
    for line in reversed(lines):
        if "shutting-down" not in line and "Power down" not in line:
            return line
    return lines[-1]


class WrapperAuthManager:
    """Manages local Wrapper Lite startup and Apple ID + 2FA sign-in without blocking HTTP."""

    def __init__(self, http_port: int = 12340):
        self.http_port = http_port
        self._lock = threading.Lock()
        self._state = "idle"
        self._message = "Wrapper Lite has not been checked yet."
        self._warning: str | None = None
        self._error: str | None = None
        self._details: deque[str] = deque(maxlen=12)
        self._code_event = threading.Event()
        self._pending_code: str | None = None
        self._busy = False
        self._process = None
        self._was_ready = False
        self._last_authenticated = False
        self._consecutive_probe_failures = 0
        self._max_transient_probe_failures = 4

    def _reap_process(self) -> int | None:
        proc = self._process
        if proc is None:
            return None
        code = proc.poll()
        if code is not None:
            self._process = None
            return code
        return None

    def _tail_runtime_logs(self, sq, limit: int = 12) -> list[str]:
        runtime = getattr(sq, "RUNTIME", None)
        if runtime is None:
            return []
        per_file = max(4, limit // 2)
        buckets: list[list[str]] = []
        for name in ("service-error.log", "service-host.log", "service-output.log"):
            path = Path(runtime) / name
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            file_lines: list[str] = []
            for item in raw[-per_file:]:
                cleaned = _sanitize_line(item)
                if cleaned:
                    file_lines.append(f"[{name}] {cleaned}")
            if file_lines:
                buckets.append(file_lines)
        lines = [item for bucket in buckets for item in bucket]
        if len(lines) <= limit:
            return lines
        # Keep the tail of each non-empty log so service-output.log cannot crowd out service-error.log.
        quota = max(1, limit // len(buckets))
        balanced = [item for bucket in buckets for item in bucket[-quota:]]
        return balanced[-limit:]

    def _set(self, state: str, message: str, *, warning: str | None = None, error: str | None = None):
        with self._lock:
            self._state = state
            self._message = message
            if warning is not None:
                self._warning = warning or None
            if error is not None:
                self._error = error or None

    def _log(self, line: str):
        cleaned = _sanitize_line(line)
        if not cleaned:
            return
        with self._lock:
            self._details.append(cleaned)

    def _snapshot(self, state: str, message: str, *, authenticated: bool, running: bool, warning: str | None = None, error: str | None = None) -> dict:
        with self._lock:
            details = list(self._details)
            warn = warning if warning is not None else self._warning
            err = error if error is not None else self._error
        return {
            "state": state,
            "message": message,
            "warning": warn,
            "error": err,
            "details": details,
            "authenticated": authenticated,
            "running": running,
        }

    def status(self) -> dict:
        with self._lock:
            busy = self._busy
            state = self._state
            message = self._message
        if busy:
            return self._snapshot(state, message, authenticated=False, running=False)
        if not SETUP_QEMU_PATH.exists():
            return self._snapshot(
                "unavailable",
                "Wrapper Lite launcher is not installed in this environment.",
                authenticated=False,
                running=False,
                error="Missing scripts/wrappers/setup_qemu.py.",
            )
        try:
            sq = _load_setup_qemu()
            exit_code = self._reap_process()
            ready, authenticated = sq.wrapper_status(self.http_port)
        except Exception as exc:
            return self._snapshot(
                "error",
                "Could not reach Wrapper Lite status.",
                authenticated=False,
                running=False,
                error=str(exc),
            )
        accel = _default_accel()
        accel_warn = (
            "Running QEMU in software (TCG) mode without /dev/kvm; boot and sign-in may take 15–45 seconds."
            if accel == "tcg"
            else None
        )
        if ready and authenticated:
            with self._lock:
                self._was_ready = True
                self._last_authenticated = True
                self._consecutive_probe_failures = 0
            return self._snapshot(
                "ready",
                f"Wrapper Lite is running and signed in on 127.0.0.1:{self.http_port}.",
                authenticated=True,
                running=True,
                warning=accel_warn,
                error="",
            )
        if ready:
            with self._lock:
                self._was_ready = True
                self._last_authenticated = False
                self._consecutive_probe_failures = 0
            return self._snapshot(
                "needs_login",
                "Wrapper Lite is running. Sign in with your Apple ID below.",
                authenticated=False,
                running=True,
                warning=accel_warn,
            )
        proc_state = None
        try:
            proc_state = sq.running_process()
        except Exception as exc:
            LOGGER.warning("Wrapper Lite process check failed: %s", exc)
        if proc_state:
            with self._lock:
                self._consecutive_probe_failures += 1
                failures = self._consecutive_probe_failures
                was_ready = self._was_ready
                last_auth = self._last_authenticated
            max_failures = 6 if accel == "tcg" else self._max_transient_probe_failures
            if was_ready and failures <= max_failures:
                busy_warn = "Wrapper Lite is busy; health probe timed out temporarily."
                return self._snapshot(
                    "ready" if last_auth else "needs_login",
                    "Wrapper Lite is running (busy).",
                    authenticated=last_auth,
                    running=True,
                    warning=busy_warn,
                    error="",
                )
            if not was_ready:
                return self._snapshot(
                    "starting",
                    "Wrapper Lite QEMU is booting...",
                    authenticated=False,
                    running=True,
                    warning=accel_warn,
                )
            return self._snapshot(
                "error",
                "Wrapper Lite process is running but not responding on HTTP.",
                authenticated=False,
                running=True,
                warning=accel_warn,
                error=f"Status probe failed {failures} times in a row on 127.0.0.1:{self.http_port}.",
            )
        with self._lock:
            was_ready = self._was_ready
            self._was_ready = False
            self._last_authenticated = False
            self._consecutive_probe_failures = 0
        if was_ready or exit_code is not None:
            log_lines = self._tail_runtime_logs(sq)
            for line in log_lines:
                self._log(line)
            detail = f"exit code {exit_code}" if exit_code is not None else "process exited unexpectedly"
            reason = _summarize_log_reason(log_lines)
            err_msg = f"Wrapper Lite QEMU stopped ({detail}: {reason})." if reason else f"Wrapper Lite QEMU stopped ({detail})."
            LOGGER.warning("Wrapper Lite stopped unexpectedly (%s).", detail)
            self._set("error", "Wrapper Lite stopped unexpectedly.", error=err_msg)
            return self._snapshot(
                "error",
                "Wrapper Lite stopped unexpectedly.",
                authenticated=False,
                running=False,
                warning=accel_warn,
                error=err_msg,
            )
        return self._snapshot(
            state if state == "error" else "stopped",
            message if state == "error" else "Wrapper Lite is stopped.",
            authenticated=False,
            running=False,
            warning=accel_warn,
        )

    def ensure_started(self) -> dict:
        with self._lock:
            if self._busy:
                return self._snapshot(self._state, self._message, authenticated=False, running=False)
            self._busy = True
            self._state = "starting"
            self._message = "Preparing Wrapper Lite..."
            self._error = None
            self._details.clear()
        threading.Thread(target=self._run_start, daemon=True).start()
        return self._snapshot("starting", "Preparing Wrapper Lite...", authenticated=False, running=False)

    def _run_start(self):
        sq = None
        try:
            sq = _load_setup_qemu()
            self._reap_process()
            ready, authenticated = sq.wrapper_status(self.http_port)
            if ready:
                with self._lock:
                    self._was_ready = True
                    self._last_authenticated = authenticated
                    self._consecutive_probe_failures = 0
                self._set(
                    "ready" if authenticated else "needs_login",
                    "Wrapper Lite is running." if authenticated else "Wrapper Lite is running. Sign in with your Apple ID.",
                    error="",
                )
                return
            accel = _default_accel()
            ready_timeout = 300 if accel == "tcg" else 180
            warn = (
                "Running in TCG software emulation mode (no /dev/kvm). Startup can take up to a minute."
                if accel == "tcg"
                else ""
            )
            existing = sq.running_process()
            if existing:
                port = existing.get("http_port", self.http_port)
                self._set("starting", f"Waiting for existing Wrapper Lite ({accel})...", warning=warn)
                self._log(f"Wrapper Lite QEMU (PID {existing.get('pid')}) is already running on port {port}; waiting for readiness...")
                authenticated = sq.wait_ready(port, timeout=ready_timeout)
            else:
                installed = sq.is_installed() if hasattr(sq, "is_installed") else False
                if not installed:
                    self._set("installing", "Installing/checking Wrapper Lite runtime...")
                    self._log("Installing Wrapper Lite QEMU runtime package...")
                    sq.install()
                self._set("starting", f"Starting Wrapper Lite ({accel})...", warning=warn)
                self._log(f"Launching Wrapper Lite QEMU ({accel}) on port {self.http_port}...")
                self._process = sq.start(self.http_port, accel)
                authenticated = sq.wait_ready(self.http_port, timeout=ready_timeout)
            with self._lock:
                self._was_ready = True
                self._last_authenticated = authenticated
                self._consecutive_probe_failures = 0
            if authenticated:
                self._set("ready", "Wrapper Lite is running and signed in.", error="")
            else:
                self._set("needs_login", "Wrapper Lite is running. Sign in with your Apple ID.", error="")
        except Exception as exc:
            exit_code = self._reap_process()
            log_lines = self._tail_runtime_logs(sq) if sq is not None else []
            for line in log_lines:
                self._log(line)
            reason = _summarize_log_reason(log_lines)
            err_msg = str(exc)
            if exit_code is not None and f"exit code {exit_code}" not in err_msg:
                err_msg = f"{err_msg} (exit code {exit_code})"
            if reason and reason not in err_msg:
                err_msg = f"{err_msg} — {reason}"
            LOGGER.warning("Wrapper Lite startup failed: %s", err_msg)
            self._log(f"Startup error: {err_msg}")
            self._set("error", "Wrapper Lite failed to start.", error=err_msg)
        finally:
            with self._lock:
                self._busy = False

    def start_login(self, username: str, password: str) -> dict:
        username = (username or "").strip()
        if not username or re.search(r"[:\r\n]", username) or not password:
            raise ValueError("Enter a valid Apple ID email and password.")
        if re.search(r"[\r\n]", password):
            raise ValueError("Password cannot contain newlines.")
        with self._lock:
            if self._busy:
                raise RuntimeError(f"Wrapper is busy ({self._state}): {self._message}")
            self._busy = True
            self._state = "logging_in"
            self._message = "Starting Apple sign-in session..."
            self._error = None
            self._details.clear()
            self._pending_code = None
            self._code_event.clear()
        threading.Thread(target=self._run_login, args=(username, password), daemon=True).start()
        return self._snapshot("logging_in", "Starting Apple sign-in session...", authenticated=False, running=False)

    def submit_2fa(self, code: str) -> dict:
        cleaned = re.sub(r"\s+", "", code or "")
        if not re.fullmatch(r"\d{6}", cleaned):
            raise ValueError("Enter the 6-digit Apple verification code.")
        with self._lock:
            if self._state != "awaiting_2fa":
                raise RuntimeError("Wrapper is not waiting for a 2FA code.")
            self._pending_code = cleaned
            self._state = "logging_in"
            self._message = "Submitting verification code..."
            self._error = None
            self._code_event.set()
        return self._snapshot("logging_in", "Submitting verification code...", authenticated=False, running=False)

    def _run_login(self, username: str, password: str):
        sq = None
        process = None
        connection = None
        try:
            sq = _load_setup_qemu()
            installed = sq.is_installed() if hasattr(sq, "is_installed") else False
            if not installed:
                self._set("installing", "Checking Wrapper Lite runtime...")
                self._log("Installing Wrapper Lite QEMU runtime...")
                sq.install()
            accel = _default_accel()
            warn = (
                "Running sign-in guest in TCG mode (no /dev/kvm). Booting may take 15–45 seconds."
                if accel == "tcg"
                else ""
            )
            self._set("logging_in", f"Stopping running Wrapper Lite before sign-in...", warning=warn)
            self._log("Stopping existing Wrapper Lite instance if running...")
            try:
                sq.stop()
            except Exception:
                pass
            for _ in range(20):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    if probe.connect_ex(("127.0.0.1", self.http_port)) != 0:
                        break
                time.sleep(0.25)
            self._set("logging_in", f"Booting Wrapper Lite sign-in guest ({accel})...", warning=warn)
            self._log(f"Starting QEMU sign-in guest ({accel})...")
            process = sq.start(self.http_port, accel, login=True)
            deadline = time.time() + 20
            while connection is None:
                if process.poll() is not None:
                    raise RuntimeError("QEMU exited before its login console became available.")
                try:
                    connection = socket.create_connection(("127.0.0.1", process.serial_port), timeout=1)
                except OSError:
                    if time.time() > deadline:
                        raise RuntimeError("QEMU login console did not become available.") from None
                    time.sleep(0.1)
            connection.settimeout(None)
            sent = complete = False
            codes = 0
            last_guest_error = ""
            for line in sq.serial_lines(connection, timeout=300):
                if "[apmyx]" in line or "2FA:" in line or "error" in line.lower() or "fail" in line.lower():
                    self._log(line)
                if any(tok in line.lower() for tok in ("invalid", "incorrect", "locked", "denied", "failed", "error")):
                    if "[apmyx]" not in line:
                        last_guest_error = _sanitize_line(line)
                if not sent and "[apmyx] credentials-ready" in line:
                    connection.sendall(f"{username}\n{password}\n".encode("utf-8"))
                    password = ""
                    sent = True
                    self._set("logging_in", "Signing in with Apple...")
                if re.search(r"2FA:\s*true", line):
                    codes += 1
                    if codes > 3:
                        raise RuntimeError("Apple verification did not complete after 3 attempts.")
                    self._code_event.clear()
                    with self._lock:
                        self._pending_code = None
                    retry_warn = (
                        f"Previous verification code was not accepted. Attempt {codes} of 3."
                        if codes > 1
                        else warn
                    )
                    self._set(
                        "awaiting_2fa",
                        "Apple requested a 6-digit verification code. Enter it below.",
                        warning=retry_warn,
                    )
                    if not self._code_event.wait(timeout=240):
                        raise RuntimeError("Timed out waiting for Apple 2FA verification code.")
                    with self._lock:
                        code = self._pending_code or ""
                        self._pending_code = None
                    connection.sendall(f"{code}\n".encode("ascii"))
                if "[apmyx] login-complete" in line:
                    complete = True
                if "[apmyx] login-failed" in line or "[apmyx] session-disk-failed" in line:
                    detail = f" ({last_guest_error})" if last_guest_error else ""
                    raise RuntimeError(
                        f"Apple sign-in failed{detail}. Check your Apple ID, password, and account status."
                    )
            process.wait(timeout=30)
            if not (sent and complete and process.returncode == 0):
                detail = f" ({last_guest_error})" if last_guest_error else ""
                raise RuntimeError(f"Apple sign-in did not complete cleanly{detail}.")
            self._set("starting", "Sign-in succeeded! Starting Wrapper Lite service...", error="")
            self._log("Sign-in complete; starting persistent Wrapper Lite service...")
            ready_timeout = 300 if accel == "tcg" else 180
            self._process = sq.start(self.http_port, accel)
            authenticated = sq.wait_ready(self.http_port, timeout=ready_timeout)
            if authenticated:
                with self._lock:
                    self._was_ready = True
                    self._last_authenticated = True
                    self._consecutive_probe_failures = 0
                self._set("ready", "Signed in to Apple and Wrapper Lite is ready.", error="")
            else:
                self._set(
                    "error",
                    "Wrapper Lite restarted but is not authenticated.",
                    error="Session was not accepted after restart. Try signing in again.",
                )
        except Exception as exc:
            self._log(f"Sign-in error: {exc}")
            self._set("error", "Apple sign-in failed.", error=str(exc))
        finally:
            password = ""
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
            if process is not None and process.poll() is None and sq is not None:
                try:
                    sq.stop()
                except Exception:
                    pass
            with self._lock:
                self._busy = False
