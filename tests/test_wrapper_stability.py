import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "wrappers"))

import setup_qemu
from web.wrapper_auth import WrapperAuthManager


class FakeSetupQemu:
    def __init__(self, runtime_dir: Path):
        self.RUNTIME = runtime_dir
        self.install_calls = 0
        self.start_calls = 0
        self.wait_calls = 0
        self._installed = True
        self._running_proc = None
        self._status = (False, False)
        self._wait_auth = True

    def is_installed(self):
        return self._installed

    def install(self):
        self.install_calls += 1
        self._installed = True

    def running_process(self):
        return self._running_proc

    def wrapper_status(self, http_port, timeout=5):
        return self._status

    def start(self, http_port, accel, login=False):
        self.start_calls += 1
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    def wait_ready(self, http_port, timeout=180):
        self.wait_calls += 1
        return self._wait_auth


class WrapperStabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name)

    def test_run_start_does_not_reinstall_or_restart_when_qemu_already_running(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._running_proc = {"pid": 4321, "http_port": 12340}
        sq._status = (False, False)
        sq._wait_auth = True

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq):
            mgr._run_start()

        self.assertEqual(sq.install_calls, 0)
        self.assertEqual(sq.start_calls, 0)
        self.assertEqual(sq.wait_calls, 1)
        sq._status = (True, True)
        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq):
            snap = mgr.status()
        self.assertEqual(snap["state"], "ready")
        self.assertTrue(snap["running"])
        self.assertTrue(snap["authenticated"])

    def test_run_start_skips_install_when_already_installed(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._installed = True
        sq._running_proc = None
        sq._status = (False, False)

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq):
            mgr._run_start()

        self.assertEqual(sq.install_calls, 0)
        self.assertEqual(sq.start_calls, 1)
        self.assertEqual(sq.wait_calls, 1)

    def test_status_tolerates_transient_probe_timeout_while_qemu_is_alive(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._running_proc = {"pid": 4321, "http_port": 12340}
        sq._status = (True, True)

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq):
            first = mgr.status()
            self.assertEqual(first["state"], "ready")
            self.assertTrue(first["running"])

            # Simulate transient /status timeout under heavy TCG load
            sq._status = (False, False)
            busy = mgr.status()
            self.assertEqual(busy["state"], "ready")
            self.assertTrue(busy["running"])
            self.assertIn("busy", busy["warning"].lower())

            # Simulate actual process exit
            sq._running_proc = None
            (self.runtime / "service-error.log").write_text("qemu: fatal error\n", encoding="utf-8")
            crashed = mgr.status()
            self.assertEqual(crashed["state"], "error")
            self.assertFalse(crashed["running"])
            self.assertTrue(any("service-error.log" in line for line in crashed["details"]))

    def test_running_process_cleans_up_stale_non_qemu_pid(self):
        proc_file = self.runtime / "process.json"
        proc_file.write_text(json.dumps({"pid": 99999, "identity": "Mon Jan 1 qemu-system-x86_64"}), encoding="utf-8")
        with patch.object(setup_qemu, "RUNTIME", self.runtime), \
                patch.object(setup_qemu, "process_identity", return_value="Mon Jan 1 python3 -m uvicorn"):
            self.assertIsNone(setup_qemu.running_process())
        self.assertFalse(proc_file.exists())

    def test_running_process_raises_when_different_qemu_owns_pid(self):
        proc_file = self.runtime / "process.json"
        proc_file.write_text(json.dumps({"pid": 99999, "identity": "Mon Jan 1 qemu-system-x86_64 -m 512"}), encoding="utf-8")
        with patch.object(setup_qemu, "RUNTIME", self.runtime), \
                patch.object(setup_qemu, "process_identity", return_value="Tue Jan 2 qemu-system-x86_64 -m 1024"):
            with self.assertRaises(setup_qemu.SetupError):
                setup_qemu.running_process()

    def test_qemu_instance_drains_stderr_and_uses_new_session(self):
        # Load qemu.py with lightweight stubs so it runs without third-party packages.
        fake_httpx = types.ModuleType("httpx")
        class _FakeClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def get(self, url):
                return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"regions": ["us"]}})
        fake_httpx.AsyncClient = _FakeClient

        fake_pkg = types.ModuleType("applemusicdecrypt")
        fake_services = types.ModuleType("applemusicdecrypt.services")
        cfg = types.SimpleNamespace(
            localInstance=types.SimpleNamespace(
                launcherBin="wrapper-lite-qemu",
                wrapperType="lite",
                hardwareAccelerator="tcg",
                startArgs="",
                hostPort=12340,
                guestPort=12340,
                memorySize="512M",
                smp=2,
            )
        )
        fake_logger = types.SimpleNamespace(logger=MagicMock())
        fake_services.it = lambda cls: cfg if cls.__name__ == "Config" else fake_logger
        fake_config = types.ModuleType("applemusicdecrypt.config")
        fake_config.Config = type("Config", (), {})
        fake_log_mod = types.ModuleType("applemusicdecrypt.logger")
        fake_log_mod.GlobalLogger = type("GlobalLogger", (), {})

        qemu_path = ROOT / "backend/providers/applemusicdecrypt/applemusicdecrypt/qemu.py"
        spec = importlib.util.spec_from_file_location("test_amd_qemu", qemu_path)
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            "httpx": fake_httpx,
            "applemusicdecrypt": fake_pkg,
            "applemusicdecrypt.services": fake_services,
            "applemusicdecrypt.config": fake_config,
            "applemusicdecrypt.logger": fake_log_mod,
        }):
            spec.loader.exec_module(mod)

            class FakeStream:
                def __init__(self):
                    self.lines = [b"line1\n", b"line2\n", b""]
                async def readline(self):
                    return self.lines.pop(0) if self.lines else b""

            fake_proc = MagicMock()
            fake_proc.pid = 54321
            fake_proc.returncode = None
            fake_proc.stderr = FakeStream()
            async def _wait():
                fake_proc.returncode = 0
                return 0
            fake_proc.wait = _wait
            captured_kwargs = {}

            async def fake_exec(*args, **kwargs):
                captured_kwargs.update(kwargs)
                return fake_proc

            async def scenario():
                inst = mod.QemuInstance()
                with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
                    await inst.launch_instance(asyncio.get_running_loop())
                    await asyncio.sleep(0.02)
                    self.assertTrue(captured_kwargs.get("start_new_session"))
                    self.assertEqual(list(inst._stderr_tail), ["line1", "line2"])
                    with patch("os.getpgrp", return_value=100), \
                            patch("os.getpgid", return_value=54321), \
                            patch("os.killpg") as killpg_mock:
                        await inst.terminate()
                        killpg_mock.assert_called_once_with(54321, 15)

            asyncio.run(scenario())

    def test_status_surfaces_guest_and_qemu_logs_when_qemu_exits_with_code_0(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._running_proc = {"pid": 4321, "http_port": 12340}
        sq._status = (True, True)
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        mgr._process = fake_proc

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq), \
                patch("web.wrapper_auth._default_accel", return_value="tcg"):
            ready = mgr.status()
            self.assertEqual(ready["state"], "ready")

            # Simulate guest service failure triggering poweroff (QEMU exit code 0)
            fake_proc.poll.return_value = 0
            sq._running_proc = None
            sq._status = (False, False)
            (self.runtime / "service-error.log").write_text("qemu-system-x86_64: warning: tcg slow\n", encoding="utf-8")
            (self.runtime / "service-output.log").write_text(
                "[apmyx] service-exited code=137\n"
                "[apmyx] service-failed code=137\n"
                "[apmyx] shutting-down\n"
                "reboot: Power down\n",
                encoding="utf-8",
            )
            stopped = mgr.status()
            self.assertEqual(stopped["state"], "error")
            self.assertFalse(stopped["running"])
            self.assertIn("exit code 0", stopped["error"])
            self.assertIn("[apmyx] service-failed code=137", stopped["error"])
            self.assertTrue(any("service-error.log" in line for line in stopped["details"]))
            self.assertTrue(any("service-output.log" in line for line in stopped["details"]))

    def test_run_start_reaps_exited_process_and_surfaces_logs_on_startup_failure(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._installed = True
        sq._running_proc = None
        sq._status = (False, False)
        fake_proc = MagicMock()
        fake_proc.poll.return_value = 0
        sq.start = MagicMock(return_value=fake_proc)

        def fail_wait(port, timeout=300):
            (self.runtime / "service-output.log").write_text(
                "[apmyx] session-disk-failed\nreboot: Power down\n",
                encoding="utf-8",
            )
            raise setup_qemu.SetupError("QEMU exited during startup.")

        sq.wait_ready = fail_wait

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq), \
                patch("web.wrapper_auth._default_accel", return_value="tcg"):
            mgr._run_start()
            snap = mgr.status()

        self.assertEqual(snap["state"], "error")
        self.assertEqual(snap["message"], "Wrapper Lite failed to start.")
        self.assertIn("exit code 0", snap["error"])
        self.assertIn("[apmyx] session-disk-failed", snap["error"])
        self.assertTrue(any("[apmyx] session-disk-failed" in line for line in snap["details"]))

    def test_run_start_uses_extended_timeout_in_tcg_mode(self):
        mgr = WrapperAuthManager(http_port=12340)
        sq = FakeSetupQemu(self.runtime)
        sq._installed = True
        sq._running_proc = None
        sq._status = (False, False)
        observed_timeouts = []

        def record_wait(port, timeout=300):
            observed_timeouts.append(timeout)
            return True

        sq.wait_ready = record_wait

        with patch("web.wrapper_auth._load_setup_qemu", return_value=sq), \
                patch("web.wrapper_auth._default_accel", return_value="tcg"):
            mgr._run_start()

        self.assertEqual(observed_timeouts, [300])


if __name__ == "__main__":
    unittest.main()
