"""Translate opt-in Claude Code command Hooks without collecting tool bodies."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, TextIO
from uuid import uuid4

from evolis.contracts.rpc import (
    HookDecision,
    HookEventRequest,
    InterceptDecision,
    PassDecision,
    ProtocolError,
    ToolHook,
    TurnHook,
)

from .adapter import session_uuid
from .rpc_client import PeerUID, send_event
from .spool import ObservationSpool

__all__ = ['run_hook']

Event = Literal['UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop']
Sender = Callable[[HookEventRequest], HookDecision]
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
    if event in {'PreToolUse', 'PostToolUse'}:
        # Correlation only. These IDs never establish an authorized Run binding.
        observe = event == 'PostToolUse'
        call = payload.get('tool_use_id')
        params = ToolHook.model_validate({
            'hook': 'post_tool_call' if observe else 'pre_tool_call', 'observe_only': observe,
            'session_id': session, 'turn_id': call, 'call_id': call, 'tool_name': payload.get('tool_name'),
        })
    else:
        params = TurnHook(hook='post_llm_call' if event == 'Stop' else 'pre_llm_call',
                          session_id=session, turn_id=event_id)
    return HookEventRequest(jsonrpc='2.0', id=event_id, method='hook.event', params=params)


def _observe(send: Sender, spool: ObservationSpool, request: HookEventRequest) -> int:
    with suppress(OSError, ProtocolError, sqlite3.Error):
        try:
            send(request)
        except OSError:
            spool.save(request)
        else:
            spool.replay_one(send)
    return 0


def _apply(send: Sender, request: HookEventRequest, output: TextIO, error: TextIO) -> int:
    decision = send(request)
    if isinstance(decision, PassDecision):
        return 0
    if isinstance(decision, InterceptDecision):
        if request.params.hook == 'pre_tool_call':
            response = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                               'permissionDecisionReason': decision.reason}}
        else:
            response = {'decision': 'block', 'reason': decision.reason}
        output.write(json.dumps(response) + '\n')
        return 0
    # A bare continuation ID is not an authorized resume or prompt lookup.
    error.write(_UNAVAILABLE)
    return 1


def run_hook(event: Event, socket_path: Path | Callable[[], Path], spool_path: Path, *,
             streams: tuple[BinaryIO, TextIO, TextIO], peer_uid: PeerUID | None = None) -> int:
    source, output, error = streams
    try:
        payload = _payload(source, event)
        if event == 'Stop' and payload.get('stop_hook_active') is True:
            return 0  # Never recursively block the turn we just continued.
        request = _request(event, payload)
    except (OSError, ValueError, RecursionError):
        if event != 'PostToolUse':
            error.write(f'Evolis Hook: invalid {event} event.\n')
        return int(event != 'PostToolUse')
    try:
        endpoint = socket_path() if callable(socket_path) else socket_path
        send = partial(send_event, endpoint, peer_uid=peer_uid)
        if request.params.observe_only:
            return _observe(send, ObservationSpool(spool_path), request)
        return _apply(send, request, output, error)
    except (OSError, ProtocolError):
        if request.params.observe_only:
            return 0
        error.write(_UNAVAILABLE)
        return 1
