"""Content-addressed payloads; SQL stores only SHA and metadata."""

import hashlib
import os
import re
from datetime import timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

# Future GC may remove only unreferenced objects older than this grace period.
DEFAULT_ORPHAN_RETENTION = timedelta(days=30)
_SHA = re.compile(r'[0-9a-f]{64}')


class BlobStore:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    def _path(self, sha):
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise ValueError('Expected a lowercase SHA-256 digest')
        return self.root / sha[:2] / sha

    def put(self, conn, payload: bytes) -> str:
        if not isinstance(payload, bytes):
            raise TypeError('Blob payload must be bytes')
        sha = hashlib.sha256(payload).hexdigest()
        path = self._path(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            staging = None
            try:
                with NamedTemporaryFile(dir=path.parent, prefix='.blob-', delete=False) as stream:
                    staging = Path(stream.name)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                # A concurrent writer for this digest publishes identical bytes.
                os.replace(staging, path)
            finally:
                if staging is not None:
                    staging.unlink(missing_ok=True)
        else:
            self.get(sha)  # Never register a corrupt file as a valid object.
        conn.execute('INSERT INTO blob_objects (sha, byte_count) VALUES (?, ?) ON CONFLICT(sha) DO NOTHING',
                     (sha, len(payload)))
        return sha

    def get(self, sha) -> bytes:
        payload = self._path(sha).read_bytes()
        if hashlib.sha256(payload).hexdigest() != sha:
            raise OSError(f'Blob integrity check failed: {sha}')
        return payload
