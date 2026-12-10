"""L3 explicit, authorized, bounded binary downloads."""

import re
import sqlite3
from dataclasses import dataclass
from errno import ELOOP, ENOTDIR

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from evolis.contracts.dashboard_disclosure import BLOB_CONTENT_PATH, MAX_STREAM_BYTES
from evolis.core.query import QueryNotFound
from evolis.storage.blob_store import ProfileBlobStore, StreamBlob

from .access import APIError, authorize, error_response, profile_views
from .read_common import is_preview
from .validation import read_parameters

__all__ = ['download']

_RANGE = re.compile(r'bytes=([0-9]{1,19})-([0-9]{1,19})?')
_MAX_OFFSET = 2**63 - 1


class _Unsatisfiable(ValueError):
    pass


@dataclass(frozen=True)
class _Window:
    offset: int
    limit: int
    ranged: bool

    def length(self, size: int) -> int:
        if self.offset >= size and (size or self.offset or self.ranged):
            raise _Unsatisfiable
        return min(self.limit, size - self.offset)


def _range_window(ranges: list[str]) -> _Window:
    if len(ranges) != 1 or not (m := _RANGE.fullmatch(ranges[0])):
        raise APIError(400)
    start = int(m[1])
    end = int(m[2]) if m[2] is not None else None
    limit = MAX_STREAM_BYTES if end is None else end - start + 1
    if start > _MAX_OFFSET or (end is not None and end > _MAX_OFFSET) or not 1 <= limit <= MAX_STREAM_BYTES:
        raise APIError(400)
    return _Window(start, limit, True)


def _window(request: Request, params: dict) -> _Window:
    if 'if-range' in request.headers:
        raise APIError(400)
    if ranges := request.headers.getlist('range'):
        if 'offset' in params or 'limit' in params:
            raise APIError(400)
        return _range_window(ranges)
    return _Window(params.get('offset', 0), params.get('limit', MAX_STREAM_BYTES), False)


class _BlobResponse(StreamingResponse):
    def __init__(self, stream: StreamBlob, *, window: _Window, length: int, size: int):
        self._stream = stream
        partial = window.ranged or window.offset != 0 or length != size
        headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(length), 'Content-Disposition': 'attachment',
                   'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if partial:
            headers['Content-Range'] = f'bytes {window.offset}-{window.offset + length - 1}/{size}'
        super().__init__(stream.chunks(window.offset, length), headers=headers, media_type='application/octet-stream',
                         status_code=206 if partial else 200)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stream.close()


def _range_error(size: int) -> Response:
    response = error_response(400)
    response.status_code = 416
    response.headers['Content-Range'] = f'bytes */{size}'
    response.headers['Accept-Ranges'] = 'bytes'
    return response


def _download(dashboard, profile: str, run_id: str, blob_id: str, window: _Window) -> Response:
    views = profile_views(dashboard, profile, write=False)
    if is_preview(views):
        raise APIError(403)
    views.queries.run_snapshot(run_id)
    store = ProfileBlobStore(views.queries.root)
    ref = store.ref(run_id, blob_id)
    if ref is None:
        raise QueryNotFound('Blob not found.')
    try:
        length = window.length(ref.byte_size)
    except _Unsatisfiable:
        return _range_error(ref.byte_size)
    stream = store.open_original(ref)
    try:
        return _BlobResponse(stream, window=window, length=length, size=ref.byte_size)
    except BaseException:
        stream.close()
        raise


async def download(request: Request) -> Response:
    """The downloadable object is never a normal navigable/prefetchable link."""
    dashboard = request.app.state.dashboard
    try:
        authorize(request, dashboard, write=False)
        if request.headers.getlist('x-evolis-blob-action') != ['download']:
            raise APIError(403)
        params = read_parameters(request, BLOB_CONTENT_PATH, 'get')
        window = _window(request, params)
        return await run_in_threadpool(_download, dashboard, params['profile'], params['run_id'], params['blob_id'],
                                       window)
    except APIError as exc:
        return error_response(exc.status)
    except (QueryNotFound, FileNotFoundError):
        return error_response(404)
    except OSError as exc:
        return error_response(404 if exc.errno in (ELOOP, ENOTDIR) else 503)
    except (sqlite3.Error, ValueError):
        return error_response(503)
