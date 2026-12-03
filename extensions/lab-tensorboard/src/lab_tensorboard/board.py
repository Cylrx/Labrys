"""Local TensorBoard subprocess lifecycle, logdir targeting, and desktop alerts."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from lab_tensorboard.errors import LabTensorBoardError


def find_tensorboard() -> str:
    """Locate the tensorboard executable in the active environment or on PATH."""
    for candidate in (
        Path(sys.executable).parent / "tensorboard",
        Path(sys.prefix) / "bin" / "tensorboard",
    ):
        if candidate.is_file():
            return str(candidate)
    binary = shutil.which("tensorboard")
    if binary:
        return binary
    raise LabTensorBoardError("Could not find 'tensorboard'. Reinstall lab-tensorboard with its dependencies.", 4)


def resolve_board_target(
    logdir: Path,
    clusters: Sequence[str],
    *,
    filter_clusters: bool = False,
    require_existing: bool = False,
) -> tuple[list[str], str]:
    """Build TensorBoard --logdir or --logdir_spec arguments for selected clusters."""
    logdir_resolved = logdir.resolve()
    if filter_clusters and clusters:
        entries = [(cid, (logdir_resolved / cid).resolve()) for cid in clusters]
        existing = [(cid, p) for cid, p in entries if p.is_dir()]
        if require_existing and not existing:
            raise LabTensorBoardError(
                f"No cached logs found for cluster(s): {', '.join(clusters)}. "
                "Run 'lab-tensorboard' or 'lab-tensorboard sync' first.",
                4,
            )
        chosen = existing if require_existing else entries
        if len(chosen) == 1:
            _, only_path = chosen[0]
            return (["--logdir", str(only_path)], str(only_path))
        for _, path in chosen:
            if "," in str(path) or ":" in str(path):
                raise LabTensorBoardError(
                    "Multi-cluster view requires a --logdir path without ',' or ':'.", 4
                )
        spec = ",".join(f"{cid}:{path}" for cid, path in chosen)
        return (["--logdir_spec", spec], " · ".join(cid for cid, _ in chosen))

    if require_existing and not logdir_resolved.is_dir():
        raise LabTensorBoardError(
            f"No cached logs found in {logdir_resolved}. Run 'lab-tensorboard' or 'lab-tensorboard sync' first.", 4
        )
    return (["--logdir", str(logdir_resolved)], str(logdir_resolved))


def notify_desktop(title: str, message: str) -> None:
    """Send a best-effort macOS desktop notification without blocking."""
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    try:
        subprocess.Popen(
            ["osascript", "-e", script, title, message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _port_accepting(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) == 0


def ensure_port_available(host: str, port: int) -> None:
    """Fail fast before authorization if the local TensorBoard port is occupied."""
    if _port_accepting(host, port):
        raise LabTensorBoardError(
            f"Port {port} on {host} is already in use. "
            "Stop the existing TensorBoard session or retry with --port.",
            4,
        )


class TensorBoardServer:
    """Context manager running local TensorBoard bound strictly to 127.0.0.1."""

    def __init__(
        self,
        target_args: Sequence[str],
        *,
        port: int = 6006,
        reload_interval: int = 15,
        startup_timeout: float = 20.0,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self._target_args = list(target_args)
        self.host = "127.0.0.1"
        self.port = port
        self._reload_interval = reload_interval
        self._startup_timeout = startup_timeout
        self._stop_requested = stop_requested
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._drain_thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _drain_stderr_loop(self, stream: Any) -> None:
        try:
            for line in stream:
                stripped = line.strip()
                if stripped:
                    self._stderr_lines.append(stripped)
        except (OSError, ValueError):
            pass

    def _last_stderr_line(self) -> str:
        if self._drain_thread is not None:
            self._drain_thread.join(timeout=1.0)
        return self._stderr_lines[-1] if self._stderr_lines else ""

    def __enter__(self) -> TensorBoardServer:
        ensure_port_available(self.host, self.port)

        cmd = [
            find_tensorboard(),
            *self._target_args,
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--reload_interval",
            str(self._reload_interval),
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise LabTensorBoardError(f"Failed to launch TensorBoard: {exc}", 4) from None

        try:
            assert self._proc.stderr is not None
            self._drain_thread = threading.Thread(
                target=self._drain_stderr_loop,
                args=(self._proc.stderr,),
                daemon=True,
            )
            self._drain_thread.start()

            deadline = time.monotonic() + self._startup_timeout
            while time.monotonic() < deadline:
                if self._stop_requested is not None and self._stop_requested():
                    raise LabTensorBoardError("Cancelled.", 130)
                code = self._proc.poll()
                if code is not None:
                    detail = self._last_stderr_line()
                    raise LabTensorBoardError(
                        detail or f"TensorBoard exited immediately with status {code}.", 4
                    )
                if _port_accepting(self.host, self.port):
                    return self
                time.sleep(0.15)

            raise LabTensorBoardError(
                f"TensorBoard did not become ready on {self.url} within {int(self._startup_timeout)}s.",
                4,
            )
        except BaseException:
            self.stop()
            raise

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def open_browser(self) -> None:
        try:
            webbrowser.open(self.url)
        except Exception:
            pass

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)
        if self._drain_thread is not None:
            self._drain_thread.join(timeout=1.0)
            self._drain_thread = None
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
