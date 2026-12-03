"""Subprocess adapter for the official Labrys CLI (`lab`).

All authentication, session sockets, and Kubernetes credentials stay strictly
inside `lab` processes; lab-tensorboard never imports Labrys internals or reads tokens.
"""

from __future__ import annotations

import errno
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lab_tensorboard.errors import LabTensorBoardError

LAB_BIN_ENV = "LAB_TENSORBOARD_LAB_BIN"
KNOWN_EXIT_CODES = frozenset({2, 3, 4, 8, 130})

_HARMLESS_STDERR_PREFIXES = (
    "Warning: Use tokens from the TokenRequest API",
    "tar: Removing leading '/' from member names",
)
_KUBECTL_EXIT_TRAILER_RE = re.compile(r"^command terminated with exit code \d+$")


def find_lab() -> str:
    """Locate the Labrys CLI binary."""
    override = os.environ.get(LAB_BIN_ENV, "").strip()
    if override:
        return override
    binary = shutil.which("lab")
    if not binary:
        raise LabTensorBoardError("Could not find 'lab' on PATH. Install Labrys first.", 4)
    return binary


def _clean_stderr(raw: str) -> str:
    lines = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith(_HARMLESS_STDERR_PREFIXES)
    ]
    while len(lines) > 1 and _KUBECTL_EXIT_TRAILER_RE.match(lines[-1]):
        lines.pop()
    return lines[-1] if lines else ""


def _parse_json_line(text: str, *, context: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise LabTensorBoardError(f"Unexpected non-JSON response from {context}.", 4)


def _error_from_envelope(payload: dict[str, Any], default_code: int = 4) -> LabTensorBoardError:
    message = str(payload.get("error") or "Labrys command failed.")
    code = payload.get("code")
    exit_code = code if isinstance(code, int) and code > 0 else default_code
    return LabTensorBoardError(message, exit_code, target=payload.get("target"), data=payload.get("data"))


def _read_pty_line(fd: int) -> str:
    chunks = bytearray()
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError as exc:
            if exc.errno == errno.EIO:
                break
            raise
        if not data:
            break
        chunks.extend(data)
        while b"\n" in chunks:
            raw_line, rest = bytes(chunks).split(b"\n", 1)
            chunks = bytearray(rest)
            decoded = raw_line.decode("utf-8", errors="replace").strip()
            if decoded:
                return decoded
    return bytes(chunks).decode("utf-8", errors="replace").strip()


def _kill_process_group(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


@dataclass(frozen=True)
class SessionInfo:
    """Metadata describing an active Labrys session handle."""

    session_id: str
    expires_in: int | None
    owned: bool


class LabSession:
    """Context manager for either an owned or an externally supplied Labrys session."""

    def __init__(
        self,
        *,
        session_id: str | None = None,
        duration: str = "24h",
        clusters: Sequence[str] = (),
        request_auth: bool = False,
    ) -> None:
        self._external_id = session_id
        self._duration = duration
        self._clusters = tuple(clusters)
        self._request_auth = request_auth
        self._proc: subprocess.Popen[Any] | None = None
        self._master_fd: int | None = None
        self.info: SessionInfo | None = None

    def __enter__(self) -> SessionInfo:
        if self._external_id is not None:
            self.info = SessionInfo(session_id=self._external_id, expires_in=None, owned=False)
            return self.info

        cmd = [find_lab(), "session", "start", "--duration", self._duration]
        for cid in self._clusters:
            cmd.extend(["--cluster", cid])
        if self._request_auth:
            cmd.append("--request-auth")
        cmd.append("--json")

        # Keep stdin and stderr attached to the user's terminal so `lab` renders its
        # native prompt and reads the token directly. Attach a PTY to stdout when
        # interactive because Labrys's `terminal_required()` checks both stdin and
        # stdout TTY status while emitting only the JSON readiness line on stdout.
        use_pty = (not self._request_auth) and sys.stdin.isatty()
        slave_fd: int | None = None
        try:
            if use_pty:
                master_fd, slave_fd = pty.openpty()
                self._master_fd = master_fd
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=None,
                    stderr=None,
                    stdout=slave_fd,
                    close_fds=True,
                )
                os.close(slave_fd)
                slave_fd = None
            else:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=None,
                    stderr=None,
                    stdout=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
        except OSError as exc:
            if slave_fd is not None:
                os.close(slave_fd)
            self._terminate_proc()
            raise LabTensorBoardError(f"Failed to launch 'lab session start': {exc}", 4) from None

        try:
            if self._master_fd is not None:
                line = _read_pty_line(self._master_fd)
            else:
                assert self._proc.stdout is not None
                line = self._proc.stdout.readline().strip()

            if not line:
                returncode = self._proc.wait()
                code = returncode if returncode in KNOWN_EXIT_CODES else 3
                raise LabTensorBoardError("Labrys session did not start.", code)

            payload = _parse_json_line(line, context="lab session start")
            if payload.get("status") == "error":
                raise _error_from_envelope(payload, default_code=3)

            data = payload.get("data") or {}
            session_id = data.get("session")
            if not isinstance(session_id, str) or not session_id:
                raise LabTensorBoardError("Labrys session start did not return a session ID.", 4)

            expires_raw = data.get("expires_in")
            expires_in = int(expires_raw) if isinstance(expires_raw, (int, float)) else None
            self.info = SessionInfo(session_id=session_id, expires_in=expires_in, owned=True)
            return self.info
        except KeyboardInterrupt:
            self._terminate_proc()
            raise LabTensorBoardError("Cancelled.", 130) from None
        except BaseException:
            self._terminate_proc()
            raise

    def is_alive(self) -> bool:
        """Return False if an owned session subprocess has already exited."""
        if self._proc is None:
            return True
        return self._proc.poll() is None

    def close(self) -> None:
        """Close an owned Labrys session and reap its child process."""
        closed_sent = False
        try:
            if self.info and self.info.owned:
                try:
                    subprocess.run(
                        [find_lab(), "session", "close", self.info.session_id, "--json"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        check=False,
                    )
                    closed_sent = True
                except (OSError, subprocess.TimeoutExpired, LabTensorBoardError):
                    pass
        finally:
            self._terminate_proc(graceful=closed_sent)

    def _terminate_proc(self, *, graceful: bool = False) -> None:
        proc = self._proc
        self._proc = None
        try:
            if proc is not None:
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                if proc.poll() is None:
                    waited = False
                    if graceful:
                        try:
                            proc.wait(timeout=3.0)
                            waited = True
                        except subprocess.TimeoutExpired:
                            pass
                    if not waited and proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=2.0)
                            except subprocess.TimeoutExpired:
                                pass
        finally:
            if self._master_fd is not None:
                try:
                    os.close(self._master_fd)
                except OSError:
                    pass
                self._master_fd = None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _run_kubectl(
    session_id: str,
    cluster: str,
    kubectl_args: Sequence[str],
    *,
    stdin_data: str | None = None,
    timeout: float = 60.0,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    cmd = [
        find_lab(),
        "kubectl",
        "--session",
        session_id,
        "--cluster",
        cluster,
        "--",
        *kubectl_args,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise LabTensorBoardError(f"Failed to invoke 'lab kubectl': {exc}", 4) from None

    deadline = time.monotonic() + timeout
    pending_input = stdin_data
    try:
        while True:
            if stop_requested is not None and stop_requested():
                _kill_process_group(proc)
                raise LabTensorBoardError("Cancelled.", 130)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                raise LabTensorBoardError(
                    f"Cluster '{cluster}' kubectl request timed out after {int(timeout)}s.", 4
                )
            step = min(remaining, 0.25) if stop_requested is not None else remaining
            try:
                stdout, stderr = proc.communicate(input=pending_input, timeout=step)
                break
            except subprocess.TimeoutExpired:
                pending_input = None
                continue
    except KeyboardInterrupt:
        _kill_process_group(proc)
        raise LabTensorBoardError("Cancelled.", 130) from None
    except BaseException:
        _kill_process_group(proc)
        raise

    if stop_requested is not None and stop_requested():
        raise LabTensorBoardError("Cancelled.", 130)

    if proc.returncode != 0:
        detail = _clean_stderr(stderr) or f"kubectl exited with status {proc.returncode}."
        from_remote_exec = any(
            _KUBECTL_EXIT_TRAILER_RE.match(line.strip()) for line in stderr.splitlines()
        )
        code = 4 if from_remote_exec else (proc.returncode if proc.returncode in {2, 3} else 4)
        raise LabTensorBoardError(detail, code)
    return stdout, stderr


def kubectl_exec(
    session_id: str,
    cluster: str,
    namespace: str,
    pod: str,
    command: Sequence[str],
    *,
    container: str | None = None,
    stdin_data: str | None = None,
    timeout: float = 60.0,
    stop_requested: Callable[[], bool] | None = None,
) -> str:
    """Execute a non-interactive read-only command inside a remote pod."""
    args = ["exec"]
    if stdin_data is not None:
        args.append("-i")
    args.extend(["-n", namespace, pod])
    if container:
        args.extend(["-c", container])
    args.append("--")
    args.extend(command)
    stdout, _ = _run_kubectl(
        session_id,
        cluster,
        args,
        stdin_data=stdin_data,
        timeout=timeout,
        stop_requested=stop_requested,
    )
    return stdout


def kubectl_cp(
    session_id: str,
    cluster: str,
    namespace: str,
    pod: str,
    remote_path: str,
    local_path: Path,
    *,
    container: str | None = None,
    retries: int = -1,
    timeout: float = 120.0,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    """Copy a single file from a remote pod to a local path with tar verification."""
    args = ["cp", "-n", namespace, f"--retries={retries}"]
    if container:
        args.extend(["-c", container])
    args.extend([f"{pod}:{remote_path}", str(local_path)])
    _run_kubectl(session_id, cluster, args, timeout=timeout, stop_requested=stop_requested)
