"""Read-only hybrid incremental TensorBoard event sync over Labrys."""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import threading
import uuid
import zlib
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from lab_tensorboard import labrys
from lab_tensorboard.errors import LabTensorBoardError
from lab_tensorboard.store import ClusterTarget

MTIME_TOLERANCE_NS = 1_000_000  # 1 ms tolerance for cross-filesystem timestamp rounding.
MANIFEST_PAGE_LIMIT = 1500
APPEND_BATCH_MAX_BYTES = 192 * 1024  # Raw byte budget per exec batch (<270 KiB base64 NDJSON).
TAIL_VERIFY_BYTES = 4096
_MIN_COPY_TIMEOUT_S = 120.0
_WORST_CASE_BYTES_PER_SEC = 20_000.0

_MANIFEST_SCRIPT = """
import json, os, stat, sys
root = sys.argv[1]
after = sys.argv[2]
limit = int(sys.argv[3])
if not os.path.isdir(root):
    sys.stderr.write("Remote directory not found: " + root + "\\n")
    sys.exit(1)
items = []
for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
    dirnames.sort()
    for name in sorted(filenames):
        if "tfevents" not in name:
            continue
        full = os.path.join(dirpath, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        if after and rel <= after:
            continue
        items.append((rel, st.st_size, st.st_mtime_ns))
items.sort(key=lambda row: row[0])
page = items[:limit]
for rel, size, mtime_ns in page:
    sys.stdout.write(json.dumps([rel, size, mtime_ns], separators=(",", ":")) + "\\n")
if len(items) > limit:
    sys.stdout.write(json.dumps({"next": page[-1][0]}, separators=(",", ":")) + "\\n")
else:
    sys.stdout.write('{"eof":true}\\n')
""".strip()

_APPEND_SCRIPT = """
import base64, json, os, stat, sys, zlib
root = sys.argv[1]
budget = int(sys.argv[2])
reqs = json.loads(sys.stdin.read())
sent = 0
for rel, offset, tail_len, tail_crc in reqs:
    if sent >= budget:
        break
    full = os.path.join(root, rel)
    try:
        st = os.lstat(full)
    except OSError:
        continue
    if not stat.S_ISREG(st.st_mode) or st.st_size <= offset:
        continue
    take = min(st.st_size - offset, budget - sent)
    if take <= 0:
        break
    try:
        with open(full, "rb") as fh:
            if tail_len > 0:
                fh.seek(offset - tail_len)
                tail = fh.read(tail_len)
                if len(tail) != tail_len or (zlib.crc32(tail) & 0xFFFFFFFF) != tail_crc:
                    continue
            else:
                fh.seek(offset)
            chunk = fh.read(take)
    except OSError:
        continue
    if not chunk:
        continue
    sent += len(chunk)
    frame = {
        "rel": rel,
        "off": offset,
        "len": len(chunk),
        "crc": zlib.crc32(chunk) & 0xFFFFFFFF,
        "mtime": st.st_mtime_ns,
        "b64": base64.b64encode(chunk).decode("ascii"),
    }
    sys.stdout.write(json.dumps(frame, separators=(",", ":")) + "\\n")
sys.stdout.write('{"eof":true}\\n')
""".strip()


@dataclass(frozen=True)
class RemoteFile:
    """Metadata for one remote TensorBoard event file."""

    rel_path: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class AppendCandidate:
    """Growing local event file eligible for in-place verified byte-tail append."""

    item: RemoteFile
    offset: int
    tail_len: int
    tail_crc: int


@dataclass(frozen=True)
class ClusterSyncResult:
    """Summary of one incremental sync cycle for a single cluster."""

    cluster: str
    pod: str
    remote_dir: str
    total_files: int
    synced_files: int
    synced_bytes: int
    skipped_files: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "cluster": self.cluster,
            "pod": self.pod,
            "remote_dir": self.remote_dir,
            "total_files": self.total_files,
            "synced_files": self.synced_files,
            "synced_bytes": self.synced_bytes,
            "skipped_files": self.skipped_files,
            "error": self.error,
        }


def validate_rel_path(rel_path: str) -> PurePosixPath:
    """Verify a remote relative event path cannot traverse outside the cache root."""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path:
        raise LabTensorBoardError(f"Rejected unsafe remote path: {rel_path!r}.", 4)
    if any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in rel_path):
        raise LabTensorBoardError(f"Rejected remote path containing control characters: {rel_path!r}.", 4)
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
        raise LabTensorBoardError(f"Rejected unsafe remote path traversal: {rel_path!r}.", 4)
    if "tfevents" not in posix.name:
        raise LabTensorBoardError(f"Rejected non-TensorBoard file in manifest: {rel_path!r}.", 4)
    return posix


def safe_local_path(local_root: Path, rel_path: str) -> Path:
    """Resolve a validated remote relative path strictly beneath local_root."""
    posix = validate_rel_path(rel_path)
    root_resolved = local_root.resolve()
    candidate = (root_resolved / Path(*posix.parts)).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise LabTensorBoardError(f"Path escapes local cache root: {rel_path!r}.", 4)
    return candidate


def _parse_manifest_page(
    raw: str, cluster: str
) -> tuple[list[RemoteFile], int, str | None, bool]:
    files: list[RemoteFile] = []
    skipped = 0
    last_rel: str | None = None
    next_cursor: str | None = None
    eof = False

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            break

        if isinstance(parsed, dict):
            if parsed.get("eof") is True:
                eof = True
                break
            if isinstance(parsed.get("next"), str) and parsed["next"]:
                next_cursor = parsed["next"]
                break
            raise LabTensorBoardError(f"Malformed manifest control frame from cluster '{cluster}'.", 4)

        if not isinstance(parsed, list) or len(parsed) != 3:
            skipped += 1
            continue
        rel_path, size, mtime_ns = parsed
        if not isinstance(rel_path, str):
            skipped += 1
            continue
        last_rel = rel_path
        if not isinstance(size, int) or size < 0 or not isinstance(mtime_ns, int) or mtime_ns < 0:
            skipped += 1
            continue
        try:
            validate_rel_path(rel_path)
        except LabTensorBoardError:
            skipped += 1
            continue
        files.append(RemoteFile(rel_path=rel_path, size=size, mtime_ns=mtime_ns))

    if not eof and next_cursor is None:
        if last_rel is None:
            raise LabTensorBoardError(f"Invalid or empty manifest output from cluster '{cluster}'.", 4)
        next_cursor = last_rel
    return files, skipped, next_cursor, eof


def fetch_manifest(
    session_id: str,
    cluster: str,
    namespace: str,
    pod: str,
    remote_dir: str,
    *,
    container: str | None = None,
    page_limit: int = MANIFEST_PAGE_LIMIT,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[list[RemoteFile], int]:
    """List TensorBoard event files under remote_dir using bounded NDJSON pages."""
    all_files: list[RemoteFile] = []
    total_skipped = 0
    cursor = ""

    while True:
        if stop_requested is not None and stop_requested():
            raise LabTensorBoardError("Cancelled.", 130)
        raw = labrys.kubectl_exec(
            session_id,
            cluster,
            namespace,
            pod,
            ["python3", "-c", _MANIFEST_SCRIPT, remote_dir, cursor, str(page_limit)],
            container=container,
            timeout=60.0,
            stop_requested=stop_requested,
        )
        page_files, skipped, next_cursor, eof = _parse_manifest_page(raw, cluster)
        all_files.extend(page_files)
        total_skipped += skipped
        if eof:
            break
        if next_cursor is None or next_cursor == cursor:
            raise LabTensorBoardError(f"Manifest pagination stalled on cluster '{cluster}'.", 4)
        cursor = next_cursor

    return all_files, total_skipped


def _tail_crc(path: Path, size: int) -> tuple[int, int]:
    tail_len = min(size, TAIL_VERIFY_BYTES)
    if tail_len <= 0:
        return 0, 0
    with open(path, "rb") as handle:
        handle.seek(size - tail_len)
        tail = handle.read(tail_len)
    return len(tail), zlib.crc32(tail) & 0xFFFFFFFF


def plan_sync(
    remote_files: Sequence[RemoteFile], local_root: Path
) -> tuple[list[AppendCandidate], list[RemoteFile]]:
    """Split changed files into small append-only tail updates and full copies."""
    appends: list[AppendCandidate] = []
    copies: list[RemoteFile] = []

    for item in remote_files:
        dest = safe_local_path(local_root, item.rel_path)
        try:
            st = dest.stat()
        except FileNotFoundError:
            copies.append(item)
            continue

        if st.st_size == item.size and abs(st.st_mtime_ns - item.mtime_ns) <= MTIME_TOLERANCE_NS:
            continue

        growth = item.size - st.st_size
        if 0 < st.st_size < item.size and growth <= APPEND_BATCH_MAX_BYTES:
            try:
                tail_len, tail_crc = _tail_crc(dest, st.st_size)
                appends.append(
                    AppendCandidate(
                        item=item,
                        offset=st.st_size,
                        tail_len=tail_len,
                        tail_crc=tail_crc,
                    )
                )
                continue
            except OSError:
                pass
        copies.append(item)

    return appends, copies


def _apply_append_batches(
    session_id: str,
    cluster: str,
    target: ClusterTarget,
    candidates: Sequence[AppendCandidate],
    local_root: Path,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[int, int, list[RemoteFile]]:
    """Fetch and apply verified append-only byte tails in bounded exec batches."""
    if not candidates:
        return 0, 0, []

    synced_files = 0
    synced_bytes = 0
    fallbacks: list[RemoteFile] = []

    # Group candidates into batches whose expected raw growth fits under APPEND_BATCH_MAX_BYTES.
    batches: list[list[AppendCandidate]] = []
    current_batch: list[AppendCandidate] = []
    current_bytes = 0
    for cand in candidates:
        growth = cand.item.size - cand.offset
        if current_batch and current_bytes + growth > APPEND_BATCH_MAX_BYTES:
            batches.append(current_batch)
            current_batch = []
            current_bytes = 0
        current_batch.append(cand)
        current_bytes += growth
    if current_batch:
        batches.append(current_batch)

    for batch in batches:
        if stop_requested is not None and stop_requested():
            raise LabTensorBoardError("Cancelled.", 130)
        by_rel = {cand.item.rel_path: cand for cand in batch}
        payload = json.dumps(
            [[c.item.rel_path, c.offset, c.tail_len, c.tail_crc] for c in batch],
            separators=(",", ":"),
        )
        try:
            raw = labrys.kubectl_exec(
                session_id,
                cluster,
                target.namespace,
                target.pod,
                ["python3", "-c", _APPEND_SCRIPT, target.remote_dir, str(APPEND_BATCH_MAX_BYTES)],
                container=target.container,
                stdin_data=payload,
                timeout=60.0,
                stop_requested=stop_requested,
            )
        except LabTensorBoardError as exc:
            if exc.code in {2, 3, 130}:
                raise
            fallbacks.extend(c.item for c in batch)
            continue

        completed: set[str] = set()
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                frame = json.loads(stripped)
            except json.JSONDecodeError:
                break
            if not isinstance(frame, dict) or frame.get("eof") is True:
                continue
            rel = frame.get("rel")
            cand = by_rel.get(rel) if isinstance(rel, str) else None
            if cand is None or rel in completed:
                continue
            try:
                off = int(frame["off"])
                expected_len = int(frame["len"])
                expected_crc = int(frame["crc"])
                mtime_ns = int(frame["mtime"])
                chunk = base64.b64decode(str(frame["b64"]), validate=True)
            except (KeyError, TypeError, ValueError):
                continue
            if off != cand.offset or len(chunk) != expected_len:
                continue
            if (zlib.crc32(chunk) & 0xFFFFFFFF) != expected_crc:
                continue

            dest = safe_local_path(local_root, cand.item.rel_path)
            try:
                if dest.stat().st_size != off:
                    continue
                with open(dest, "r+b") as handle:
                    handle.seek(off)
                    handle.write(chunk)
                    handle.flush()
                os.utime(dest, ns=(mtime_ns, mtime_ns))
            except OSError:
                continue

            completed.add(cand.item.rel_path)
            synced_files += 1
            synced_bytes += len(chunk)

        for cand in batch:
            if cand.item.rel_path not in completed:
                fallbacks.append(cand.item)

    return synced_files, synced_bytes, fallbacks


def _staging_path(local_logdir: Path) -> tuple[Path, bool]:
    """Return a temp staging path containing neither 'tfevents' nor ':'."""
    staging_dir = local_logdir / ".staging"
    if ":" not in str(staging_dir):
        staging_dir.mkdir(parents=True, exist_ok=True)
        return staging_dir / f"lab-tensorboard-{uuid.uuid4().hex}.part", True
    fallback = Path(tempfile.gettempdir()) / f"lab-tensorboard-{uuid.uuid4().hex}.part"
    return fallback, False


def _copy_timeout(size: int) -> float:
    return max(_MIN_COPY_TIMEOUT_S, (size / _WORST_CASE_BYTES_PER_SEC) + _MIN_COPY_TIMEOUT_S)


def _copy_one(
    session_id: str,
    cluster: str,
    target: ClusterTarget,
    item: RemoteFile,
    local_logdir: Path,
    local_root: Path,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> int:
    if stop_requested is not None and stop_requested():
        raise LabTensorBoardError("Cancelled.", 130)
    dest = safe_local_path(local_root, item.rel_path)
    remote_full = str(PurePosixPath(target.remote_dir) / item.rel_path)
    tmp_path: Path | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path, same_fs = _staging_path(local_logdir)
        labrys.kubectl_cp(
            session_id,
            cluster,
            target.namespace,
            target.pod,
            remote_full,
            tmp_path,
            container=target.container,
            timeout=_copy_timeout(item.size),
            stop_requested=stop_requested,
        )
        size = tmp_path.stat().st_size
        os.utime(tmp_path, ns=(item.mtime_ns, item.mtime_ns))
        if same_fs:
            os.replace(tmp_path, dest)
        else:
            shutil.move(str(tmp_path), str(dest))
        return size
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise LabTensorBoardError(f"Local write failed for {item.rel_path}: {exc}", 4) from None
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


class _FatalTracker:
    """Coordinate sibling cancellation while preserving originating code 2/3 errors."""

    def __init__(self, outer_stop: Callable[[], bool] | None) -> None:
        self._outer_stop = outer_stop
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._origin: LabTensorBoardError | None = None

    def should_stop(self) -> bool:
        return self._cancel.is_set() or (self._outer_stop is not None and self._outer_stop())

    def record(self, exc: LabTensorBoardError) -> None:
        if exc.code in {2, 3}:
            with self._lock:
                if self._origin is None:
                    self._origin = exc
        self._cancel.set()

    def cancel(self) -> None:
        self._cancel.set()

    def resolve(self, exc: LabTensorBoardError) -> LabTensorBoardError:
        self.record(exc)
        if exc.code == 130 and not (self._outer_stop is not None and self._outer_stop()):
            with self._lock:
                if self._origin is not None:
                    return self._origin
        return exc


def sync_cluster(
    session_id: str,
    cluster: str,
    target: ClusterTarget,
    local_logdir: Path,
    *,
    max_workers: int = 4,
    stop_requested: Callable[[], bool] | None = None,
) -> ClusterSyncResult:
    """Incrementally sync TensorBoard event files for one configured cluster."""
    try:
        remote_files, skipped_files = fetch_manifest(
            session_id,
            cluster,
            target.namespace,
            target.pod,
            target.remote_dir,
            container=target.container,
            stop_requested=stop_requested,
        )
        cluster_root = local_logdir / cluster
        cluster_root.mkdir(parents=True, exist_ok=True)
        append_items, copy_items = plan_sync(remote_files, cluster_root)

        synced_files, synced_bytes, fallbacks = _apply_append_batches(
            session_id,
            cluster,
            target,
            append_items,
            cluster_root,
            stop_requested=stop_requested,
        )
        copy_items.extend(fallbacks)

        first_error: str | None = None
        if copy_items:
            workers = max(1, min(max_workers, len(copy_items)))
            pool = ThreadPoolExecutor(max_workers=workers)
            tracker = _FatalTracker(stop_requested)

            def run_copy(item: RemoteFile) -> int:
                try:
                    return _copy_one(
                        session_id,
                        cluster,
                        target,
                        item,
                        local_logdir,
                        cluster_root,
                        stop_requested=tracker.should_stop,
                    )
                except LabTensorBoardError as exc:
                    if exc.code in {2, 3, 130}:
                        tracker.record(exc)
                    raise

            cancelled = False
            try:
                futures = [pool.submit(run_copy, item) for item in copy_items]
                for future in as_completed(futures):
                    try:
                        synced_bytes += future.result()
                        synced_files += 1
                    except LabTensorBoardError as exc:
                        if exc.code in {2, 3, 130}:
                            cancelled = True
                            resolved = tracker.resolve(exc)
                            for pending in futures:
                                pending.cancel()
                            raise resolved from None
                        if first_error is None:
                            first_error = str(exc)
            except BaseException:
                cancelled = True
                tracker.cancel()
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=cancelled)

        return ClusterSyncResult(
            cluster=cluster,
            pod=target.pod,
            remote_dir=target.remote_dir,
            total_files=len(remote_files),
            synced_files=synced_files,
            synced_bytes=synced_bytes,
            skipped_files=skipped_files,
            error=first_error,
        )
    except LabTensorBoardError as exc:
        if exc.code in {2, 3, 130}:
            raise
        return ClusterSyncResult(
            cluster=cluster,
            pod=target.pod,
            remote_dir=target.remote_dir,
            total_files=0,
            synced_files=0,
            synced_bytes=0,
            error=str(exc),
        )
    except OSError as exc:
        return ClusterSyncResult(
            cluster=cluster,
            pod=target.pod,
            remote_dir=target.remote_dir,
            total_files=0,
            synced_files=0,
            synced_bytes=0,
            error=f"Local cache error: {exc}",
        )


def sync_all_clusters(
    session_id: str,
    selected: Sequence[tuple[str, ClusterTarget]],
    local_logdir: Path,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> list[ClusterSyncResult]:
    """Sync multiple clusters concurrently while preserving input order."""
    if len(selected) <= 1:
        return [
            sync_cluster(
                session_id, cid, target, local_logdir, stop_requested=stop_requested
            )
            for cid, target in selected
        ]

    results: dict[str, ClusterSyncResult] = {}
    pool = ThreadPoolExecutor(max_workers=min(4, len(selected)))
    tracker = _FatalTracker(stop_requested)

    def run_cluster(cid: str, target: ClusterTarget) -> ClusterSyncResult:
        try:
            return sync_cluster(
                session_id, cid, target, local_logdir, stop_requested=tracker.should_stop
            )
        except LabTensorBoardError as exc:
            if exc.code in {2, 3, 130}:
                tracker.record(exc)
            raise

    cancelled = False
    try:
        future_to_cid = {
            pool.submit(run_cluster, cid, target): cid for cid, target in selected
        }
        for future in as_completed(future_to_cid):
            try:
                res = future.result()
                results[res.cluster] = res
            except LabTensorBoardError as exc:
                if exc.code in {2, 3, 130}:
                    cancelled = True
                    resolved = tracker.resolve(exc)
                    for pending in future_to_cid:
                        pending.cancel()
                    raise resolved from None
                raise
    except BaseException:
        cancelled = True
        tracker.cancel()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=cancelled)

    return [results[cid] for cid, _ in selected if cid in results]
