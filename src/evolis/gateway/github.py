"""Bounded public GitHub GET transport for the existing CI observer port."""

import math
import re
from collections.abc import Callable
from http.client import HTTPException, HTTPSConnection
from time import monotonic

__all__ = ['GitHubRead']

_LIMIT = 8 * 1024 * 1024
_PAGE_FLAGS = ['--paginate', '--slurp']
_PATH = re.compile(r'repos/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+/(?:pulls/[1-9][0-9]*|'
                   r'commits/[a-f0-9]{40}/check-runs\?filter=latest&per_page=100|'
                   r'actions/runs\?head_sha=[a-f0-9]{40}&event=pull_request&per_page=100|'
                   r'actions/workflows/release-ci\.yml/runs\?event=pull_request&head_sha=[a-f0-9]{40}&per_page=100|'
                   r'actions/runs/[0-9]+/attempts/[0-9]+/jobs\?per_page=100)')
_RATE_LIMIT = 429
_OK = 200


class GitHubRead:
    """No CLI execution, auth, redirects, fallback, arbitrary host or mutating options."""

    def __init__(self, error: Callable[[str], Exception]):
        self.error = error

    def __call__(self, args: list[str], budget: float) -> bytes:
        if (args[:3] != ['api', '--hostname', 'github.com'] or args[3:-1] not in ([], _PAGE_FLAGS)
                or not _PATH.fullmatch(args[-1]) or any(s in ('.', '..') for s in args[-1].split('/'))):
            raise self.error('unsupported_read')
        if not math.isfinite(budget) or budget <= 0:
            raise self.error('timeout')
        try:
            data = self._get('/' + args[-1], min(budget, 15))
        except TimeoutError as exc:
            raise self.error('timeout') from exc
        except (HTTPException, OSError) as exc:
            raise self.error('network_error') from exc
        # The existing observer expects gh's array of pages. Never truncate a
        # list and let a partial check set be interpreted as success.
        return b'[' + data + b']' if args[3:-1] == _PAGE_FLAGS else data

    def _get(self, path: str, budget: float) -> bytes:
        deadline = monotonic() + budget
        conn = HTTPSConnection('api.github.com', timeout=budget)
        try:
            headers = {'User-Agent': 'evolis-ci-observer', 'Accept': 'application/vnd.github+json'}
            conn.request('GET', path, headers=headers)
            with conn.getresponse() as response:
                exhausted = response.getheader('X-RateLimit-Remaining') == '0'
                if response.status == _RATE_LIMIT or (response.status != _OK and exhausted):
                    raise self.error('rate_limited')
                if response.status != _OK:
                    raise self.error('http_error')
                if 'rel="next"' in (response.getheader('Link') or ''):
                    raise self.error('incomplete_workflow_history')
                raw = bytearray()
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    if conn.sock:
                        conn.sock.settimeout(remaining)
                    block = response.read1(65536)
                    if not block:
                        break
                    raw.extend(block)
                    if len(raw) > _LIMIT:
                        raise self.error('output_limit')
                if response.length or monotonic() > deadline:
                    raise self.error('incomplete_response')
                return bytes(raw)
        finally:
            conn.close()
