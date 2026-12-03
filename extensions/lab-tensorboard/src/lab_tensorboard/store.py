"""Encrypted local state, validation, and per-field input history for lab-tensorboard."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from lab_tensorboard.errors import LabTensorBoardError

STATE_ENV = "LAB_TENSORBOARD_STATE"
KEY_ENV = "LAB_TENSORBOARD_KEY"
DEFAULT_STATE_PATH = Path.home() / ".config" / "lab-tensorboard" / "state.enc"
DEFAULT_LOGDIR = Path.home() / ".cache" / "lab-tensorboard" / "runs"

KEYCHAIN_SERVICE = "lab-tensorboard"
KEYCHAIN_ACCOUNT = "state-key"
HISTORY_FIELDS = ("cluster", "namespace", "pod", "remote_dir", "duration")
MAX_HISTORY_ITEMS = 50
LOCK_TIMEOUT = 5.0
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_CIPHERTEXT_BYTES = 4 * ((MAX_STATE_BYTES + 128) // 3 + 1)

_LABEL_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_DURATION_RE = re.compile(r"[1-9][0-9]{0,3}[mhd]")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in value)


def validate_cluster_id(value: str) -> str:
    """Validate a registered Labrys cluster identifier (DNS label, not 'template')."""
    if not isinstance(value, str) or not _LABEL_RE.fullmatch(value) or value == "template":
        raise LabTensorBoardError(f"Invalid cluster ID: {value!r}.", 2)
    return value


def validate_namespace(value: str) -> str:
    """Validate a Kubernetes namespace (DNS-1123 label)."""
    if not isinstance(value, str) or not _LABEL_RE.fullmatch(value):
        raise LabTensorBoardError(f"Invalid namespace: {value!r}.", 2)
    return value


def validate_pod(value: str) -> str:
    """Validate a Kubernetes pod name (DNS-1123 subdomain)."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 253
        or not all(_LABEL_RE.fullmatch(part) for part in value.split("."))
    ):
        raise LabTensorBoardError(f"Invalid pod name: {value!r}.", 2)
    return value


def validate_container(value: str) -> str:
    """Validate a Kubernetes container name (DNS-1123 label)."""
    if not isinstance(value, str) or not _LABEL_RE.fullmatch(value):
        raise LabTensorBoardError(f"Invalid container name: {value!r}.", 2)
    return value


def validate_remote_dir(value: str) -> str:
    """Validate and normalize an absolute POSIX remote TensorBoard directory."""
    if not isinstance(value, str) or not value or _has_control_chars(value) or "\\" in value:
        raise LabTensorBoardError(f"Invalid remote directory: {value!r}.", 2)
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or str(path) == "/":
        raise LabTensorBoardError(
            f"Remote directory must be a non-root absolute POSIX path without '..': {value!r}.",
            2,
        )
    return str(path)


def validate_logdir(value: str) -> Path:
    """Validate and normalize a local cache directory to an absolute Path."""
    if not isinstance(value, str) or not value.strip() or _has_control_chars(value):
        raise LabTensorBoardError(f"Invalid local cache directory: {value!r}.", 2)
    return Path(value).expanduser().resolve()


def validate_duration(value: str) -> str:
    """Validate a Labrys session duration such as 8m, 24h, or 3d."""
    if not isinstance(value, str) or not _DURATION_RE.fullmatch(value):
        raise LabTensorBoardError("Duration must look like 8m, 24h, or 3d.", 2)
    return value


def state_path() -> Path:
    """Resolve the encrypted local state file path."""
    override = os.environ.get(STATE_ENV, "").strip()
    return Path(override).expanduser() if override else DEFAULT_STATE_PATH


def _parse_fernet(raw_key: bytes) -> Fernet:
    try:
        return Fernet(raw_key)
    except (ValueError, TypeError):
        raise LabTensorBoardError("Configured state encryption key is not a valid Fernet key.", 4) from None


def _keychain_read() -> bytes | None:
    if sys.platform != "darwin" or not shutil.which("security"):
        raise LabTensorBoardError(
            "macOS Keychain is unavailable. Set LAB_TENSORBOARD_KEY to a Fernet key to use encrypted state.",
            4,
        )
    try:
        res = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise LabTensorBoardError("Timed out reading state key from macOS Keychain.", 4) from None
    except (OSError, UnicodeError) as exc:
        raise LabTensorBoardError(f"Could not read state key from macOS Keychain: {exc}", 4) from None

    if res.returncode == 0:
        token = res.stdout.strip()
        if not token:
            return None
        try:
            return token.encode("ascii")
        except UnicodeEncodeError:
            raise LabTensorBoardError(
                "State key stored in macOS Keychain is not a valid ASCII Fernet key.", 4
            ) from None
    if res.returncode == 44:  # errSecItemNotFound
        return None
    detail = res.stderr.strip() or f"security exited with status {res.returncode}."
    raise LabTensorBoardError(f"Could not read state key from macOS Keychain: {detail}", 4)


def _keychain_write(key: bytes) -> None:
    if sys.platform != "darwin" or not shutil.which("security"):
        raise LabTensorBoardError(
            "macOS Keychain is unavailable. Set LAB_TENSORBOARD_KEY to a Fernet key to use encrypted state.",
            4,
        )
    key_str = key.decode("ascii")
    # Pass the key via `security -i` stdin so it never appears in process argv.
    script = (
        f'add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} '
        f'-l "lab-tensorboard state key" -w {key_str}\n'
    )
    try:
        res = subprocess.run(
            ["security", "-i"],
            input=script,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise LabTensorBoardError("Timed out saving state key in macOS Keychain.", 4) from None
    except (OSError, UnicodeError) as exc:
        raise LabTensorBoardError(f"Could not save state key in macOS Keychain: {exc}", 4) from None
    if res.returncode != 0:
        detail = res.stderr.strip() or f"security exited with status {res.returncode}."
        raise LabTensorBoardError(f"Could not save state key in macOS Keychain: {detail}", 4)


def _get_cipher(*, create_if_missing: bool) -> Fernet | None:
    env_key = os.environ.get(KEY_ENV, "").strip()
    if env_key:
        try:
            raw_env = env_key.encode("ascii")
        except UnicodeEncodeError:
            raise LabTensorBoardError(
                "Configured state encryption key is not a valid Fernet key.", 4
            ) from None
        return _parse_fernet(raw_env)
    existing = _keychain_read()
    if existing is not None:
        return _parse_fernet(existing)
    if not create_if_missing:
        return None
    fresh = Fernet.generate_key()
    _keychain_write(fresh)
    return _parse_fernet(fresh)


def _dedupe_history(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        if isinstance(item, str) and item and item not in seen and not _has_control_chars(item):
            seen.add(item)
            cleaned.append(item)
            if len(cleaned) >= MAX_HISTORY_ITEMS:
                break
    return cleaned


@dataclass(frozen=True)
class ClusterTarget:
    """Remote TensorBoard log source on one registered Labrys cluster."""

    namespace: str
    pod: str
    remote_dir: str
    container: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ClusterTarget:
        if not isinstance(raw, dict):
            raise LabTensorBoardError("Cluster entry in state must be a JSON object.", 4)
        namespace = validate_namespace(raw.get("namespace", ""))
        pod = validate_pod(raw.get("pod", ""))
        remote_dir = validate_remote_dir(raw.get("remote_dir", ""))
        container_raw = raw.get("container")
        container = validate_container(container_raw) if container_raw is not None else None
        return cls(namespace=namespace, pod=pod, remote_dir=remote_dir, container=container)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": self.namespace,
            "pod": self.pod,
            "remote_dir": self.remote_dir,
        }
        if self.container is not None:
            payload["container"] = self.container
        return payload


@dataclass(frozen=True)
class State:
    """Encrypted local configuration and per-field input history."""

    logdir: Path = DEFAULT_LOGDIR
    clusters: dict[str, ClusterTarget] = field(default_factory=dict)
    history: dict[str, list[str]] = field(
        default_factory=lambda: {name: [] for name in HISTORY_FIELDS}
    )

    def candidates(self, field_name: str, *, prefer: str | None = None) -> list[str]:
        """Return ordered history candidates for a form field, most recent first."""
        items: list[str] = []
        if prefer:
            items.append(prefer)
        items.extend(self.history.get(field_name, []))
        return _dedupe_history(items)

    def with_history(self, **entries: str | None) -> State:
        """Return a copy with non-empty field values prepended to history."""
        updated = {name: list(self.history.get(name, [])) for name in HISTORY_FIELDS}
        for name, value in entries.items():
            if name in updated and isinstance(value, str) and value:
                updated[name] = _dedupe_history([value, *updated[name]])
        return State(logdir=self.logdir, clusters=dict(self.clusters), history=updated)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "logdir": str(self.logdir),
            "clusters": {cid: self.clusters[cid].to_dict() for cid in sorted(self.clusters)},
            "history": {name: list(self.history.get(name, [])) for name in HISTORY_FIELDS},
        }

    def public_dict(self) -> dict[str, Any]:
        """Return configuration fields suitable for CLI --json output."""
        return {
            "schema_version": 1,
            "logdir": str(self.logdir),
            "clusters": {cid: self.clusters[cid].to_dict() for cid in sorted(self.clusters)},
        }


def _parse_state(raw: dict[str, Any], target_path: Path) -> State:
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise LabTensorBoardError(f"Unsupported encrypted state schema in {target_path}.", 4)

    logdir_raw = raw.get("logdir")
    if logdir_raw is None:
        logdir = DEFAULT_LOGDIR
    else:
        try:
            logdir = validate_logdir(logdir_raw)
        except LabTensorBoardError:
            raise LabTensorBoardError(f"Invalid logdir in {target_path}.", 4) from None

    clusters_raw = raw.get("clusters", {})
    if not isinstance(clusters_raw, dict):
        raise LabTensorBoardError(f"'clusters' in {target_path} must be a JSON object.", 4)
    clusters: dict[str, ClusterTarget] = {}
    for cid, entry in clusters_raw.items():
        try:
            valid_cid = validate_cluster_id(cid)
            clusters[valid_cid] = ClusterTarget.from_dict(entry)
        except LabTensorBoardError as exc:
            raise LabTensorBoardError(f"Invalid state for cluster '{cid}': {exc}", 4) from None

    history_raw = raw.get("history", {})
    if not isinstance(history_raw, dict):
        history_raw = {}
    history = {
        name: _dedupe_history(history_raw.get(name, []) if isinstance(history_raw.get(name), list) else [])
        for name in HISTORY_FIELDS
    }
    return State(logdir=logdir, clusters=clusters, history=history)


@contextmanager
def _locked_dir(target_path: Path, *, create: bool) -> Iterator[Path]:
    parent = target_path.parent
    if create:
        existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if not existed:
            os.chmod(parent, 0o700)
    lock_path = parent / f".{target_path.name}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise LabTensorBoardError(f"Could not lock local state directory {parent}: {exc}", 4) from None
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LabTensorBoardError("Local state is busy; retry in a moment.", 4) from None
                time.sleep(0.025)
        yield parent
    finally:
        os.close(fd)


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    tmp_path = target_path.parent / f".{target_path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _read_regular_bytes(target_path: Path) -> bytes | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(target_path, flags)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise LabTensorBoardError(
                f"State file {target_path} must be a user-owned regular file.", 4
            )
        if info.st_size > MAX_CIPHERTEXT_BYTES:
            raise LabTensorBoardError(f"State file {target_path} exceeds size limit.", 4)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_CIPHERTEXT_BYTES + 1)
            if len(data) > MAX_CIPHERTEXT_BYTES:
                raise LabTensorBoardError(f"State file {target_path} exceeds size limit.", 4)
            return data
    finally:
        if fd >= 0:
            os.close(fd)


def _decrypt_state(ciphertext: bytes, cipher: Fernet, target_path: Path) -> State:
    try:
        plaintext = cipher.decrypt(ciphertext)
        if len(plaintext) > MAX_STATE_BYTES:
            raise LabTensorBoardError(f"State file {target_path} exceeds size limit.", 4)
        parsed = json.loads(plaintext.decode("utf-8"))
    except InvalidToken:
        raise LabTensorBoardError(
            f"Cannot decrypt {target_path}: wrong Keychain key or damaged file. "
            "Ciphertext was preserved.",
            4,
        ) from None
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise LabTensorBoardError(f"Corrupted state JSON in {target_path}: {exc}", 4) from None
    return _parse_state(parsed, target_path)


def load_state(path: Path | None = None) -> State:
    """Load and decrypt local state, returning clean defaults when absent."""
    target_path = path or state_path()
    if not os.path.lexists(target_path):
        return State()
    try:
        with _locked_dir(target_path, create=False):
            raw = _read_regular_bytes(target_path)
    except OSError as exc:
        raise LabTensorBoardError(f"Could not read state at {target_path}: {exc}", 4) from None
    if raw is None:
        return State()
    cipher = _get_cipher(create_if_missing=False)
    if cipher is None:
        raise LabTensorBoardError(
            f"Encrypted state exists at {target_path}, but its encryption key is missing "
            "from macOS Keychain. Restore the key or move the state file aside.",
            4,
        )
    return _decrypt_state(raw, cipher, target_path)


def update_state(
    mutator: Callable[[State], State], *, path: Path | None = None
) -> State:
    """Atomically read-modify-write encrypted state with backup preservation."""
    target_path = path or state_path()
    try:
        with _locked_dir(target_path, create=True):
            previous = _read_regular_bytes(target_path)
            if previous is not None:
                cipher = _get_cipher(create_if_missing=False)
                if cipher is None:
                    raise LabTensorBoardError(
                        f"Encrypted state exists at {target_path}, but its encryption key is "
                        "missing from macOS Keychain. Ciphertext was preserved.",
                        4,
                    )
                current = _decrypt_state(previous, cipher, target_path)
            else:
                cipher = _get_cipher(create_if_missing=True)
                assert cipher is not None
                current = State()

            updated = mutator(current)
            encoded = json.dumps(
                updated.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode("utf-8")
            if len(encoded) > MAX_STATE_BYTES:
                raise LabTensorBoardError("Local state exceeds maximum size limit.", 4)
            ciphertext = cipher.encrypt(encoded)
            if previous is not None:
                _atomic_write_bytes(target_path.with_name(target_path.name + ".bak"), previous)
            _atomic_write_bytes(target_path, ciphertext)
            return updated
    except LabTensorBoardError:
        raise
    except OSError as exc:
        raise LabTensorBoardError(f"Could not write state at {target_path}: {exc}", 4) from None


def set_cluster(
    cluster: str,
    target: ClusterTarget,
    *,
    logdir: Path | None = None,
    path: Path | None = None,
) -> State:
    """Save one cluster target and record its field values in history."""
    cid = validate_cluster_id(cluster)
    resolved_logdir = logdir.expanduser().resolve() if logdir is not None else None

    def apply(current: State) -> State:
        clusters = dict(current.clusters)
        clusters[cid] = target
        next_state = State(
            logdir=resolved_logdir or current.logdir,
            clusters=clusters,
            history=current.history,
        )
        return next_state.with_history(
            cluster=cid,
            namespace=target.namespace,
            pod=target.pod,
            remote_dir=target.remote_dir,
        )

    return update_state(apply, path=path)


def set_logdir(logdir: Path, *, path: Path | None = None) -> State:
    """Update the default local TensorBoard cache directory."""
    resolved = logdir.expanduser().resolve()
    return update_state(
        lambda cur: State(logdir=resolved, clusters=cur.clusters, history=cur.history),
        path=path,
    )


def remove_cluster(cluster: str, *, path: Path | None = None) -> State:
    """Remove a configured cluster while retaining field history."""
    cid = validate_cluster_id(cluster)

    def apply(current: State) -> State:
        if cid not in current.clusters:
            raise LabTensorBoardError(f"Cluster '{cid}' is not configured.", 4)
        clusters = {k: v for k, v in current.clusters.items() if k != cid}
        return State(logdir=current.logdir, clusters=clusters, history=current.history)

    return update_state(apply, path=path)


def record_duration(duration: str, *, path: Path | None = None) -> State:
    """Record a validated session duration in encrypted field history."""
    valid = validate_duration(duration)
    return update_state(lambda cur: cur.with_history(duration=valid), path=path)
