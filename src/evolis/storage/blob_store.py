"""Profile-scoped metadata and bounded reads of existing content-addressed objects.

Only trajectory references attached to the Run are visible. The digest alone
is not an authorization grant. Local URIs are labels, not file paths.
"""

import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Protocol

from evolis.contracts.dashboard_disclosure import MAX_PREVIEW_BYTES, MAX_STREAM_BYTES, BlobRef

__all__ = ['BlobStore', 'ProfileBlobStore', 'SignedBlobRedirect', 'StreamBlob']

_DIGEST = re.compile(r'[0-9a-f]{64}')
_RUN_ID = re.compile(r'[0-9a-f]{32}')
_DIRECTORY = getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
_REGULAR = getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
_ANCHORED_FILES = bool(_DIRECTORY and _REGULAR and os.open in os.supports_dir_fd and hasattr(os, 'pread'))
_SIZE_MAX = 2**63 - 1
_CHUNK_BYTES = 64 * 1024
_MAX_REFS = 16


class StreamBlob(Protocol):
    def chunks(self, offset: int, length: int) -> Iterator[bytes]: ...

    def close(self) -> None: ...


class SignedBlobRedirect(Protocol):
    """Future S3 adapter: return a short-lived HTTPS URL signed for the exact byte window.

    Enable only when the signature and client enforce the same range and
    attachment semantics (including offset/limit).
    """

    def sign(self, ref: BlobRef, *, offset: int, length: int) -> str: ...


class BlobStore(Protocol):
    def refs(self, run_id: str) -> tuple[list[BlobRef], bool]: ...

    def ref(self, run_id: str, blob_id: str) -> BlobRef | None: ...

    def open_original(self, ref: BlobRef) -> StreamBlob: ...


class _LocalStream:
    def __init__(self, fd: int, size: int):
        self._fd = fd
        self._size = size

    def chunks(self, offset: int, length: int) -> Iterator[bytes]:
        if not 0 <= offset <= self._size or not 0 <= length <= min(MAX_STREAM_BYTES, self._size - offset):
            raise ValueError('Invalid blob byte window.')
        while length:
            data = os.pread(self._fd, min(length, _CHUNK_BYTES), offset)
            if not data:
                raise OSError('Blob changed during transfer.')
            yield data
            length -= len(data)
            offset += len(data)

    def close(self) -> None:
        os.close(self._fd)


@contextmanager
def _directory(root: Path, *parts: str) -> Iterator[int]:
    # Walk from an anchored descriptor rather than resolving then opening a path.
    if not _ANCHORED_FILES:
        raise FileNotFoundError('Secure local blob access is unavailable on this host.')
    with ExitStack() as stack:
        fd = os.open(root, _DIRECTORY)
        stack.callback(os.close, fd)
        for part in parts:
            fd = os.open(part, _DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _open_object(root: Path, directory: str, digest: str) -> tuple[int, int]:
    if not _DIGEST.fullmatch(digest):
        raise ValueError('Invalid blob identifier.')
    with _directory(root, 'evolis', directory, digest[:2]) as parent:
        fd = os.open(digest, _REGULAR, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 <= info.st_size <= _SIZE_MAX:
            raise FileNotFoundError('Blob is not a regular, isolated object.')
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size


@contextmanager
def _connection(root: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        with _directory(root, 'evolis') as directory:
            info = os.stat('storage.sqlite3', dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError('Invalid Profile database.')
            for name in ('storage.sqlite3-wal', 'storage.sqlite3-shm', 'storage.sqlite3-journal'):
                try:
                    sidecar = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(sidecar.st_mode) or sidecar.st_nlink != 1:
                    raise OSError('Invalid Profile database auxiliary file.')
    except FileNotFoundError:
        yield None  # Never initialize or migrate a database on a read.
        return
    db = root / 'evolis' / 'storage.sqlite3'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=0.015)) as conn:
        # Bound expensive plans for old databases and Runs with many events.
        budget = iter(range(99))
        conn.set_progress_handler(lambda: int(next(budget, None) is None), 1000)
        yield conn


class ProfileBlobStore:
    """Metadata from the existing SQLite trajectory index, bytes from the object store.

    Optional UTF-8 preview sidecars are separate files under
    ``evolis/blob-previews/{prefix}/{digest}``. A trusted producer may publish
    already-sanitized heads there; readers never generate one from an original.
    """

    def __init__(self, profile_root: Path):
        self._root = profile_root

    def _preview(self, digest: str) -> str | None:
        try:
            fd, size = _open_object(self._root, 'blob-previews', digest)
        except OSError:
            return None
        try:
            if 0 < size <= MAX_PREVIEW_BYTES:
                data = os.read(fd, size)
                # Never disclose a partial head after a short read or a concurrent rewrite.
                if len(data) == size and os.fstat(fd).st_size == size:
                    return data.decode('utf-8')
        except (OSError, UnicodeError):
            return None
        finally:
            os.close(fd)
        return None

    def _ref(self, row: tuple[str, int]) -> BlobRef:
        digest, size = row
        preview = self._preview(digest) if size else None
        if preview is not None and len(preview.encode('utf-8')) > size:
            preview = None
        return BlobRef(blob_id=digest, uri=f'local://{digest}', byte_size=size, mime='application/octet-stream',
                       preview_head=preview, truncated=size > len((preview or '').encode('utf-8')))

    def refs(self, run_id: str) -> tuple[list[BlobRef], bool]:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError('Invalid Run identifier.')
        with _connection(self._root) as conn:
            if conn is None:
                return [], False
            header = conn.execute('''
                SELECT o.sha, o.byte_count FROM trajectory_run_headers h
                JOIN blob_objects o ON o.sha = h.requirement_snapshot_sha WHERE h.run_id = ?
                ''', (run_id,)).fetchall()
            events = conn.execute('''
                SELECT o.sha, o.byte_count FROM trajectory_events e
                JOIN blob_objects o ON o.sha = e.payload_sha
                WHERE e.run_id = ? AND e.payload_sha IS NOT NULL ORDER BY e.event_id DESC LIMIT ?
                ''', (run_id, _MAX_REFS + 1)).fetchall()
        rows = list(dict.fromkeys(header + events))
        return [self._ref(row) for row in rows[:_MAX_REFS]], len(rows) > _MAX_REFS or len(events) > _MAX_REFS

    def ref(self, run_id: str, blob_id: str) -> BlobRef | None:
        if not _RUN_ID.fullmatch(run_id) or not _DIGEST.fullmatch(blob_id):
            raise ValueError('Invalid Run or blob identifier.')
        with _connection(self._root) as conn:
            if conn is None:
                return None
            row = conn.execute('''
                SELECT sha, byte_count FROM blob_objects o WHERE sha = ? AND (
                    EXISTS (SELECT 1 FROM trajectory_run_headers h
                            WHERE h.run_id = ? AND h.requirement_snapshot_sha = o.sha)
                    OR EXISTS (SELECT 1 FROM trajectory_events e WHERE e.run_id = ? AND e.payload_sha = o.sha)
                )
                ''', (blob_id, run_id, run_id)).fetchone()
        return self._ref(row) if row is not None else None

    def open_original(self, ref: BlobRef) -> StreamBlob:
        if ref.uri != f'local://{ref.blob_id}':
            raise FileNotFoundError('Blob is not in the local store.')
        fd, size = _open_object(self._root, 'blobs', ref.blob_id)
        if size != ref.byte_size:
            os.close(fd)
            raise OSError('Stored blob size does not match metadata.')
        return _LocalStream(fd, size)
