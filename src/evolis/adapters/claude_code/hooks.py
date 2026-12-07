"""Translate opt-in Claude Code command Hooks without collecting tool bodies."""

import json
import sqlite3
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, TextIO
from uuid import uuid4

from evolis.contracts.rpc import HookEventRequest, InterceptDecision, PassDecision, ProtocolError, ToolHook, TurnHook

from .adapter import session_uuid
from .rpc_client import DAEMON_UNAVAILABLE, send_event
from .spool import ObservationSpool

__all__ = ['run_hook']

Event = Literal['Stop', 'PostToolUse']
_INPUT_LIMIT = 1024 * 1024
_UNAVAILABLE = 'Evolis Hook: no usable daemon decision; no continuation applied.\n'


def _payload(source: BinaryIO, event: Event) -> dict:
    raw = source.read(_INPUT_LIMIT + 1)
    if len(raw) > _INPUT_LIMIT:
        raise ValueError
    body = json.loads(raw)
    if not isinstance(body, dict) or body.get('hook_event_name') != event:
        raise ValueError
    return body


def _request(event: Event, payload: dict) -> HookEventRequest:
    session = session_uuid(payload.get('session_id'))
    event_id = uuid4().hex
    if event == 'PostToolUse':
        # Claude does not expose a turn ID here. This is observation correlation only.
        call = payload.get('tool_use_id')
        params = ToolHook.model_validate({'hook': 'post_tool_call', 'observe_only': True, 'session_id': session,
                                         'turn_id': call, 'call_id': call, 'tool_name': payload.get('tool_name')})
    else:
        params = TurnHook(hook='post_llm_call', session_id=session, turn_id=event_id)
    return HookEventRequest(jsonrpc='2.0', id=event_id, method='hook.event', params=params)


def _observe(socket_path: Path, spool: ObservationSpool, request: HookEventRequest) -> int:
    send = partial(send_event, socket_path)
    with suppress(OSError, ProtocolError, sqlite3.Error):
        try:
            send(request)
        except OSError:
            spool.save(request)
        except ProtocolError as exc:
            if exc.code == DAEMON_UNAVAILABLE:
                spool.save(request)
        else:
            spool.replay_one(send)
    return 0


def _stop(socket_path: Path, request: HookEventRequest, output: TextIO, error: TextIO) -> int:
    try:
        decision = send_event(socket_path, request)
    except (OSError, ProtocolError):
        error.write(_UNAVAILABLE)
        return 1
    if isinstance(decision, PassDecision):
        return 0
    if isinstance(decision, InterceptDecision):
        output.write(json.dumps({'decision': 'block', 'reason': decision.reason}) + '\n')
        return 0
    # A bare continuation ID is not an authorized resume or prompt lookup.
    error.write(_UNAVAILABLE)
    return 1


def run_hook(event: Event, socket_path: Path, spool_path: Path, *, streams: tuple[BinaryIO, TextIO, TextIO]) -> int:
    source, output, error = streams
    try:
        payload = _payload(source, event)
        if event == 'Stop' and payload.get('stop_hook_active') is True:
            return 0  # Never recursively block the turn we just continued.
        request = _request(event, payload)
    except (OSError, ValueError, RecursionError):
        if event == 'PostToolUse':
            return 0
        error.write('Evolis Hook: invalid Stop event.\n')
        return 1
    if event == 'PostToolUse':
        return _observe(socket_path, ObservationSpool(spool_path), request)
    return _stop(socket_path, request, output, error)
