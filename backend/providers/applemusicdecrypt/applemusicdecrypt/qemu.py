"""Local wrapper-lite launcher (thin wrapper around ``wrapper-lite-qemu``).

Delegates the actual QEMU invocation to the wrapper repo's ``wrapper-lite-qemu``
launcher, which boots the guest, forwards the lite args and port-forwards the
HTTP service. This module only:

- locates the launcher binary
- builds its command line (``--accel`` + forwarded lite args) and env
- spawns it, polls ``http://127.0.0.1:<hostPort>/status`` until ready
- terminates it on shutdown
"""

import asyncio
from collections import deque
import os
import shlex
import shutil

import httpx
from applemusicdecrypt.services import it

from applemusicdecrypt.config import Config
from applemusicdecrypt.logger import GlobalLogger


class QemuCrashedException(Exception):
    def __init__(self, msg: str):
        self.msg = msg
        super().__init__(msg)


def _launcher_binary(cfg) -> str:
    if cfg.launcherBin:
        return cfg.launcherBin
    base = "wrapper-manager-qemu" if cfg.wrapperType == "manager" else "wrapper-lite-qemu"
    name = base + (".exe" if os.name == "nt" else "")
    return shutil.which(name) or name


def _manager_mode(cfg) -> bool:
    """True when the configured local backend is wrapper-manager."""
    return getattr(cfg, "wrapperType", "manager") == "manager"


def _lite_args(start_args: str) -> list[str]:
    """Forwarded args, parsed like a shell command line (newlines are
    whitespace); each token becomes one forwarded argument."""
    return shlex.split(start_args) if start_args.strip() else []


def _memory_mb(memory_size: str) -> str:
    digits = "".join(ch for ch in memory_size if ch.isdigit())
    return digits or "512"


def build_launcher_args(cfg) -> list[str]:
    """Return the wrapper launcher argv for the current config.

    wrapper-manager-qemu only takes QEMU options (no forwarded guest args);
    wrapper-lite-qemu additionally forwards ``startArgs`` to the lite guest.
    """
    args = [_launcher_binary(cfg)]
    if cfg.hardwareAccelerator:
        args += ["--accel", cfg.hardwareAccelerator]
    if not _manager_mode(cfg):
        args += _lite_args(cfg.startArgs)
    return args


def build_launcher_env(cfg) -> dict:
    env = dict(os.environ)
    env["HOST_PORT"] = str(cfg.hostPort)
    env["GUEST_PORT"] = str(cfg.guestPort)
    env["MEMORY"] = _memory_mb(cfg.memorySize)
    env["SMP"] = str(cfg.smp)
    if cfg.hardwareAccelerator:
        env["LITE_QEMU_ACCEL"] = cfg.hardwareAccelerator
    return env


def kill_all_qemu():
    """Forcibly terminate any lingering wrapper or QEMU processes."""
    if os.name == "nt":
        import subprocess as _sp
        for name in ("wrapper-lite-qemu.exe", "wrapper-manager-qemu.exe", "qemu-system-x86_64.exe"):
            try:
                _sp.run(["taskkill", "/IM", name, "/T", "/F"], capture_output=True, timeout=5)
            except Exception:
                pass


class QemuInstance:
    proc = None
    _stderr_task = None
    _stderr_tail: deque[str] | None = None

    async def _drain_stderr(self, proc) -> None:
        """Continuously drain child stderr so the OS pipe never fills and blocks QEMU."""
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode(errors="replace").rstrip()
                if text and self._stderr_tail is not None:
                    self._stderr_tail.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def launch_instance(self, loop: asyncio.AbstractEventLoop,
                              wait_for_regions: bool = False):
        cfg = it(Config).localInstance
        args = build_launcher_args(cfg)
        env = build_launcher_env(cfg)
        it(GlobalLogger).logger.info(
            "Launching {} via {} (port {} -> {})".format("wrapper-manager" if _manager_mode(cfg) else "wrapper-lite", args[0], cfg.hostPort, cfg.guestPort))
        # Windows: launch qemu in its own console so it cannot share (and
        # compete for) the interactive console input with the REPL/TUI.
        # Other platforms: /dev/tty stdin inheritance is prevented with
        # DEVNULL, which also stops qemu from swallowing keystrokes.
        creationflags = 0
        if os.name == "nt":
            import subprocess as _sp
            creationflags = _sp.CREATE_NO_WINDOW

        self._stderr_tail = deque(maxlen=100)
        popen_kwargs = {}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            *args, env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
            **popen_kwargs,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self.proc))

        status_url = f"http://127.0.0.1:{cfg.hostPort}/status"
        async with httpx.AsyncClient(timeout=5.0) as client:
            for _ in range(120):
                if self.proc.returncode is not None:
                    if self._stderr_task is not None:
                        try:
                            await asyncio.wait_for(self._stderr_task, timeout=1.0)
                        except Exception:
                            pass
                    stderr = "\n".join(self._stderr_tail or ())
                    raise QemuCrashedException("wrapper-lite-qemu exited early:\n" + stderr[-2000:])
                try:
                    resp = await client.get(status_url)
                    if resp.status_code == 200:
                        if not wait_for_regions:
                            it(GlobalLogger).logger.info("{} is ready".format("wrapper-manager" if _manager_mode(cfg) else "wrapper-lite"))
                            return
                        # HTTP 200 alone is not enough for login flows: the
                        # wrapper is usable only once an account region exists.
                        try:
                            regions = resp.json().get("data", {}).get("regions") or []
                        except Exception:
                            regions = []
                        if regions:
                            it(GlobalLogger).logger.info("{} is ready (regions available)".format("wrapper-manager" if _manager_mode(cfg) else "wrapper-lite"))
                            return
                except Exception:
                    pass
                await asyncio.sleep(2)
        stderr = "\n".join(self._stderr_tail or ())
        suffix = (":\n" + stderr[-2000:]) if stderr else ""
        raise QemuCrashedException(
            "timed out waiting for wrapper {} to become ready{}".format("manager" if _manager_mode(cfg) else "lite", suffix)
        )

    async def run_login(self, loop: asyncio.AbstractEventLoop) -> int:
        """Launch wrapper-lite in one-shot login mode with interactive console stdio."""
        cfg = it(Config).localInstance
        if _manager_mode(cfg):
            raise RuntimeError("wrapper-manager does not support one-shot guest login; use the client's login command")
        args = build_launcher_args(cfg)
        env = build_launcher_env(cfg)
        it(GlobalLogger).logger.info(
            f"Running one-shot login via {args[0]} (port {cfg.hostPort} -> {cfg.guestPort})")

        import subprocess as _sp

        def _exec():
            # Inherit stdin, stdout, and stderr so the user can interact directly
            # with the guest serial console when prompted for 2FA.
            self.proc = _sp.Popen(args, env=env)
            try:
                return self.proc.wait(timeout=300)
            finally:
                self.proc = None

        return await loop.run_in_executor(None, _exec)

    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def terminate(self):
        if self.proc is None:
            return
        pid = self.proc.pid
        if self.proc.returncode is None:
            if os.name == "nt":
                # wrapper-lite-qemu spawns a real qemu-system-x86_64 child;
                # killing only the launcher leaves the child holding the
                # forwarded port.  Kill the whole process tree.
                import subprocess as _sp
                try:
                    _sp.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True, timeout=10,
                    )
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
            else:
                # Unix: only signal the child's process group when it is a
                # separate session/group; never killpg our own process group.
                own_pgid = os.getpgrp()
                try:
                    child_pgid = os.getpgid(pid)
                except OSError:
                    child_pgid = own_pgid
                try:
                    if child_pgid != own_pgid:
                        os.killpg(child_pgid, 15)
                        await asyncio.wait_for(self.proc.wait(), timeout=5)
                    else:
                        self.proc.terminate()
                        await asyncio.wait_for(self.proc.wait(), timeout=5)
                except Exception:
                    try:
                        if child_pgid != own_pgid:
                            os.killpg(child_pgid, 9)
                        else:
                            self.proc.kill()
                    except Exception:
                        pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=10)
        except Exception:
            pass
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            self._stderr_task = None
        self.proc = None