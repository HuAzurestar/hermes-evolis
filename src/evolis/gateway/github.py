"""Bounded public GitHub GET transport for the existing CI observer port."""

import json
import math
import re
from collections.abc import Callable
from http.client import HTTPException, HTTPSConnection
from time import monotonic
from urllib.parse import quote

__all__ = ['GitHubRead']

_LIMIT = 8 * 1024 * 1024
_PAGE_FLAGS = ['--paginate', '--slurp']
_PATH = re.compile(r'repos/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+/(?:pulls/[1-9][0-9]*|'
                   r'commits/[a-f0-9]{40}/check-runs\?filter=latest&per_page=100|'
                   r'actions/runs\?head_sha=[a-f0-9]{40}&event=pull_request&per_page=100|'
                   r'actions/workflows/release-ci\.yml/runs\?event=pull_request&head_sha=[a-f0-9]{40}&per_page=100|'
                   r'actions/runs/[0-9]+/attempts/[0-9]+/jobs\?per_page=100)')
_MAX_PAGE = 100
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

    def train_page(self, repository: str, resource: str, page: int, limit: int,
                   keyword: str = '') -> tuple[bytes, bool]:
        """One bounded public page; never follow a provider-supplied URL."""
        if (not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', repository)
                or repository.split('/')[1] in ('.', '..') or resource not in ('issues', 'pulls', 'tags')
                or type(page) is not int or page < 1 or type(limit) is not int or not 1 <= limit <= _MAX_PAGE):
            raise self.error('unsupported_read')
        state = '&state=all'
        path = f'/repos/{repository}/{resource}?page={page}&per_page={limit}{state}'
        try:
            if resource == 'tags':
                return self._page(f'/repos/{repository}/git/matching-refs/tags/', 15, allow_next=False)
            if resource == 'issues' or (resource == 'pulls' and keyword):
                kind = 'issue' if resource == 'issues' else 'pr'
                text = ' '.join(keyword.replace('"', ' ').replace(chr(92), ' ').split())
                term = f' "{text}"' if text else ''
                query = quote(f'repo:{repository} is:{kind}{term}')
                path = f'/search/issues?page={page}&per_page={limit}&sort=created&order=desc&q={query}'
                raw, more = self._page(path, 15, allow_next=True)
                result = json.loads(raw)
                if not isinstance(result, dict) or result.get('incomplete_results') is not False:
                    raise self.error('incomplete_response')
                for row in result['items']:
                    url = row.get('repository_url') if isinstance(row, dict) else None
                    if url and str(url).casefold() != f'https://api.github.com/repos/{repository}'.casefold():
                        raise self.error('invalid_repository_scope')
                return json.dumps(result['items']).encode(), more
            return self._page(path, 15, allow_next=True)
        except (HTTPException, OSError) as exc:
            raise self.error('network_error') from exc

    def _get(self, path: str, budget: float) -> bytes:
        return self._page(path, budget)[0]

    def _page(self, path: str, budget: float, *, allow_next: bool = False) -> tuple[bytes, bool]:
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
                more = 'rel="next"' in (response.getheader('Link') or '')
                if more and not allow_next:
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
                return bytes(raw), more
        finally:
            conn.close()
