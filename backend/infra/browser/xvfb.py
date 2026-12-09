"""Linux Xvfb virtual display supervisor (SPK-01)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import shutil
import sys

import psutil

logger = logging.getLogger(__name__)


class XvfbSupervisor:
    """Supervises `Xvfb :99 -screen 0 1366x900x24 -nolisten tcp` on headless Linux hosts."""

    def __init__(
        self,
        *,
        display: str = ":99",
        screen_spec: str = "1366x900x24",
        enable_xvfb: bool = True,
    ) -> None:
        self.display = display if display.startswith(":") else f":{display}"
        self.screen_spec = screen_spec
        self.enable_xvfb = enable_xvfb
        self._process: asyncio.subprocess.Process | None = None
        self._managed_env: bool = False

    @property
    def display_number(self) -> str:
        return self.display.lstrip(":").split(".", 1)[0]

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def should_start(self) -> bool:
        return (
            sys.platform.startswith("linux")
            and self.enable_xvfb
            and not bool(os.environ.get("DISPLAY", "").strip())
        )

    def _inspect_existing_display_lock(self) -> bool:
        """Return True if an active Xvfb already owns self.display; clean stale lock if dead."""
        num = self.display_number
        lock_file = Path(f"/tmp/.X{num}-lock")
        sock_file = Path(f"/tmp/.X11-unix/X{num}")

        if not lock_file.exists():
            return False

        try:
            raw_pid = lock_file.read_text(encoding="utf-8", errors="ignore").strip()
            pid = int(raw_pid) if raw_pid.isdigit() else None
        except OSError:
            pid = None

        if pid is not None and psutil.pid_exists(pid):
            try:
                proc = psutil.Process(pid)
                if proc.status() != psutil.STATUS_ZOMBIE:
                    return True
            except psutil.Error:
                pass

        for stale in (lock_file, sock_file):
            try:
                if stale.exists() or stale.is_socket():
                    stale.unlink()
            except OSError:
                pass
        return False

    async def start(self) -> str | None:
        """Start Xvfb if required on Linux; sets DISPLAY and returns active DISPLAY or None."""
        if not self.should_start():
            return os.environ.get("DISPLAY")

        if self._inspect_existing_display_lock():
            os.environ["DISPLAY"] = self.display
            self._managed_env = True
            logger.info("Reusing existing Xvfb display %s", self.display)
            return self.display

        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin:
            raise FileNotFoundError(
                "Xvfb binary not found on Linux without DISPLAY. Install `xvfb` or set DISPLAY."
            )

        self._process = await asyncio.create_subprocess_exec(
            xvfb_bin,
            self.display,
            "-screen",
            "0",
            self.screen_spec,
            "-nolisten",
            "tcp",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        sock_path = Path(f"/tmp/.X11-unix/X{self.display_number}")
        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            if self._process.returncode is not None:
                stderr_out = b""
                if self._process.stderr is not None:
                    stderr_out = await self._process.stderr.read()
                raise RuntimeError(
                    f"Xvfb {self.display} exited prematurely (code={self._process.returncode}): "
                    f"{stderr_out.decode('utf-8', errors='replace').strip()}"
                )
            if sock_path.exists():
                break
            await asyncio.sleep(0.05)

        os.environ["DISPLAY"] = self.display
        self._managed_env = True
        logger.info(
            "Started Xvfb on %s (%s, pid=%s)",
            self.display,
            self.screen_spec,
            self._process.pid,
        )
        return self.display

    async def stop(self) -> None:
        proc = self._process
        self._process = None
        if self._managed_env and os.environ.get("DISPLAY") == self.display:
            os.environ.pop("DISPLAY", None)
        self._managed_env = False

        if proc is None or proc.returncode is not None:
            return

        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except Exception:
                pass
        except ProcessLookupError:
            pass
