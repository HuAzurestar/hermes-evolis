"""Opt-in Hermes-side RPC v1 shim. No business state or plugin discovery."""

from __future__ import annotations

import fcntl
import json
import re
import socket
import stat
from os import getuid
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

__all__ = ['HermesShim', 'ShimError']

_LIMIT = 1_048_576
_SPOOL_LIMIT = 32
_DESCRIPTION_LIMIT = 4096
_NAME = re.compile(r'[a-zA-Z0-9_-]{1,128}')
_ID = re.compile(r'[^\s\x00-\x1f\x7f]{1,512}')
_TURN = {'pre_llm_call', 'post_llm_call'}
_TOOL = {'pre_tool_call', 'post_tool_call'}
_INVALID = 'Invalid Evolis daemon response.'


class ShimError(RuntimeError):
    """A public diagnostic that never includes wire payloads."""


class _Offline(ShimError):
    """Connection failed before any request could be sent."""


def _frame(body: dict[str, Any]) -> bytes:
    try:
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode() + b'\n'
    except (ValueError, TypeError, RecursionError):
        raise ShimError('Invalid Evolis RPC input.') from None
    if len(data) > _LIMIT:
        raise ShimError('Evolis RPC input is too large.')
    return data


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _decode(data: bytes) -> dict[str, Any]:
    if not data.endswith(b'\n') or len(data) > _LIMIT or b'\r' in data:
        raise ShimError(_INVALID)
    try:
        body = json.loads(data.decode(), object_pairs_hook=_object)
        if not isinstance(body, dict):
            raise ValueError
        # Reject non-finite values and unpaired surrogates at every depth.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise ShimError(_INVALID) from None
    return body


def _exchange(sock: socket.socket, reader: Any, request_id: int,
              method: str, params: dict[str, Any]) -> dict[str, Any]:
    sock.sendall(_frame(dict(jsonrpc='2.0', id=request_id, method=method, params=params)))
    data = reader.readline(_LIMIT + 1)
    if not data:
        raise ConnectionError
    body = _decode(data)
    if body.get('jsonrpc') != '2.0' or type(body.get('id')) is not int or body['id'] != request_id:
        raise ShimError(_INVALID)
    if body.keys() == {'jsonrpc', 'id', 'error'} and isinstance(body['error'], dict):
        # Never surface daemon-supplied diagnostic text to the model or user.
        raise ShimError('Evolis daemon rejected the RPC request.')
    if body.keys() != {'jsonrpc', 'id', 'result'} or not isinstance(body['result'], dict):
        raise ShimError(_INVALID)
    return body['result']


def _context(session_id: str, turn_id: str, **extra: str) -> dict[str, str]:
    context = dict(session_id=session_id, turn_id=turn_id, **extra)
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in context.values()):
        raise ShimError('Evolis RPC requires original Hermes call identifiers.')
    return context


def _catalog(body: dict[str, Any]) -> list[dict[str, Any]]:
    tools = body.get('tools')
    if body.keys() != {'tools'} or not isinstance(tools, list):
        raise ShimError(_INVALID)
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.keys() != {'name', 'description', 'input_schema'}:
            raise ShimError(_INVALID)
        name, description = tool['name'], tool['description']
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or name in names
                or not isinstance(description, str) or len(description) > _DESCRIPTION_LIMIT
                or not isinstance(tool['input_schema'], dict)):
            raise ShimError(_INVALID)
        names.add(name)
    return tools


def _replace(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _event(hook: str, context: dict[str, str], observe_only: bool,
           tool: tuple[str, str] | None) -> dict[str, Any]:
    if hook in _TOOL and tool is not None and isinstance(tool[1], str) and _NAME.fullmatch(tool[1]):
        context = _context(**context, call_id=tool[0], tool_name=tool[1])
    elif hook not in _TURN or tool is not None:
        raise ShimError('Unsupported Evolis v1 hook metadata.')
    return dict(context, hook=hook, observe_only=observe_only)


def _checked_decision(result: dict[str, Any], observe_only: bool) -> dict[str, Any]:
    decision = result.get('decision')
    if result == {'decision': 'pass'}:
        return result
    if not observe_only and isinstance(decision, str):
        fields = {'intercept': ('reason', 2048), 'prompt': ('prompt', 65536), 'resume': ('continuation_id', 512)}
        if decision in fields:
            key, limit = fields[decision]
            value = result.get(key)
            if (result.keys() == {'decision', key} and isinstance(value, str) and 0 < len(value) <= limit
                    and (decision != 'resume' or _ID.fullmatch(value))):
                return result
    raise ShimError(_INVALID)


class HermesShim:
    """Explicit host boundary; the caller owns registration and decision application.

    Use a trusted, private directory dedicated to this Profile and endpoint for
    the catalog and observation spool. Never pass raw hook kwargs to the wire.
    """

    def __init__(self, endpoint: Path, local_dir: Path, *, timeout: float = 1.0):
        info = local_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != getuid() or info.st_mode & 0o077:
            raise ValueError('The Evolis shim needs an owner-only cache directory.')
        if timeout <= 0:
            raise ValueError('The Evolis shim needs a positive socket timeout.')
        self.endpoint = endpoint
        self.local_dir = local_dir
        self.timeout = timeout

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            try:
                sock.connect(str(self.endpoint))
            except OSError:
                raise _Offline('Evolis daemon is unavailable.') from None
            try:
                with sock.makefile('rb') as reader:
                    version = _exchange(sock, reader, 1, 'handshake', {'versions': [1]})
                    if version.keys() != {'version'} or type(version['version']) is not int or version['version'] != 1:
                        raise ShimError(_INVALID)
                    return _exchange(sock, reader, 2, method, params)
            except OSError:
                raise ShimError('Evolis daemon connection interrupted; request was not retried.') from None

    def forward(self, params: dict[str, Any]) -> Any:
        """One native host call. Never cache a capability or retry an uncertain write."""
        if params.get('kind') == 'tool':
            context = {key: params[key] for key in ('session_id', 'route', 'turn_id', 'call_id', 'capability')}
            body = self._request('tool.proxy', dict(context=context, name=params['name'], arguments=params['facts']))
        else:
            body = self._request('host.forward', params)
        if body.keys() != {'output'}:
            raise ShimError(_INVALID)
        return body['output']

    def tools(self, *, session_id: str, turn_id: str) -> list[dict[str, Any]]:
        """Load a catalog for a new host tool snapshot; offline uses last good data."""
        path = self.local_dir / 'catalog.json'
        context = _context(session_id, turn_id)
        try:
            body = self._request('tool.list', context)
        except _Offline:
            try:
                with path.open('rb') as stream:
                    return _catalog(_decode(stream.read(_LIMIT + 1)))
            except (OSError, ShimError):
                raise ShimError('Evolis daemon is unavailable and no valid tool catalog is cached.') from None
        tools = _catalog(body)
        _replace(path, _frame(body))
        return tools

    def proxy(self, name: str, arguments: dict[str, Any], *, session_id: str,
              turn_id: str, tool_call_id: str) -> Any:
        """Forward once; tool authorization and argument validation belong to the daemon."""
        if not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(arguments, dict):
            raise ShimError('Invalid Evolis tool invocation.')
        context = _context(session_id, turn_id, call_id=tool_call_id)
        result = self._request('tool.proxy', dict(context=context, name=name, arguments=arguments))
        if result.keys() != {'output'}:
            raise ShimError(_INVALID)
        return result['output']

    def hook(self, hook: str, *, session_id: str, turn_id: str, observe_only: bool = False,
             tool: tuple[str, str] | None = None) -> dict[str, Any]:
        """Forward only v1 metadata. Never fail open for an authoritative hook."""
        params = _event(hook, _context(session_id, turn_id), observe_only, tool)
        try:
            return _checked_decision(self._request('hook.event', params), observe_only)
        except _Offline:
            if not observe_only:
                raise
            self._spool(params)
            return {'decision': 'pass'}

    def _spool(self, params: dict[str, Any]) -> None:
        try:
            with (self.local_dir / 'observations.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path = self.local_dir / 'observations.jsonl'
                lines = self._observations(path)
                _replace(path, b''.join([*lines, _frame(params)][-_SPOOL_LIMIT:]))
        except OSError:
            # Observation is best effort even if disk or another process holds the spool.
            return

    @staticmethod
    def _observations(path: Path) -> list[bytes]:
        try:
            # Both v1 IDs can contain multibyte UTF-8; cap the entire local read.
            with path.open('rb') as stream:
                return stream.read(_SPOOL_LIMIT * 8192).splitlines(keepends=True)[-_SPOOL_LIMIT:]
        except FileNotFoundError:
            return []

    def flush_observations(self) -> int:
        """Best-effort replay after reconnect. Never apply replayed decisions."""
        path = self.local_dir / 'observations.jsonl'
        with (self.local_dir / 'observations.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lines = self._observations(path)
            sent = 0
            for index, line in enumerate(lines):
                try:
                    params = _decode(line)
                    # Reconstruct the allowlisted event; a spool entry cannot become authoritative.
                    context = _context(params['session_id'], params['turn_id'])
                    tool = (params['call_id'], params['tool_name']) if params['hook'] in _TOOL else None
                    event = _event(params['hook'], context, True, tool)
                except (KeyError, TypeError, ShimError):
                    continue
                try:
                    _checked_decision(self._request('hook.event', event), True)
                except ShimError:
                    _replace(path, b''.join(lines[index:]))
                    return sent
                sent += 1
            path.unlink(missing_ok=True)
            return sent
