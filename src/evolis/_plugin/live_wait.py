"""Adapters for Hermes' session-local prompts. Never route by a question alone."""
import json
import sys
from importlib import import_module
from threading import Event, Thread
from uuid import uuid4


class Surface:
    def __init__(self, callback, route, *, events=None, sid=None, tui=None, peer=None):
        self.callback, self.route = callback, route
        self.events, self.sid, self.tui, self.peer = events, sid, tui, peer

    def secret(self, field, marker):
        # Never use a skill/setup secret callback: it can write .env. Pin the
        # masked RPC to a verified local client. No secure peer -> Dashboard.
        if self.peer is None:
            return None
        params = {'env_var': field['name'], 'prompt': f"{marker} Supply {field['name']} for this run."}
        result = self.tui.send('secret', self.sid, params, timeout=120, transport=self.peer)
        return (result or {}).get('value')

    def settle(self, marker, receipt):
        answers = [r['user_response'] for r in receipt.get('responses', ())]
        wire = [json.dumps(a, ensure_ascii=False) if isinstance(a, list) else a for a in answers]
        if self.events is not None:
            # Hermes owns the top-level module, not the sibling evolis.gateway.
            requests = import_module('gateway.session_server_requests')
            frames = requests.open_requests(self.events, self.sid)
        elif self.tui is not None:
            frames = self.tui.open_requests(self.sid)
        else:
            frames = []
        for frame in frames:
            params = frame['params']
            if frame['method'] == 'secret' and self.peer and params.get('prompt', '').startswith(marker):
                result = {'value': ''}
            elif frame['method'] == 'clarify':
                rows = params.get('questions', [])
                if not rows or len(rows) != len(wire) or not all(
                        q['question'].startswith(tag(marker, i)) for i, q in enumerate(rows)):
                    continue
                result = {'answers': {q['qid']: a for q, a in zip(rows, wire)}, 'outcome': 'submitted'}
            else:
                continue
            response = {'jsonrpc': '2.0', 'id': frame['id'], 'result': result}
            if self.events is not None:
                requests.resolve(response, session_ok=lambda sid, ev: sid == self.sid and ev is self.events)
            elif self.tui.resolve_response(response, transport=self.peer if frame['method'] == 'secret' else None):
                # Unlike the owner registry, this resolver assumes the renderer
                # that sent the frame closed its own modal. Here none did.
                self.tui._emit('request.cancel', self.sid, {'id': frame['id'], 'method': frame['method'], 'reason': 'resolved'})
        # Messaging surfaces present a batch one item at a time (new random ID each).
        im = sys.modules.get('tools.clarify_gateway')
        if im is not None and self.route:
            item = im.get_pending_for_session(self.route, include_choice_prompts=True)
            for i, answer in enumerate(wire):
                if item and item.question.startswith(tag(marker, i)):
                    im.resolve_gateway_clarify(item.clarify_id, answer or im.SKIPPED)
                    break


def foreground(caller):
    """Positive evidence only: the manager's injection capability is not a viewer."""
    try:
        from agent.subagent_lifecycle import get_active_subagent_parent
        from gateway.session_finite import finite_turn_required, unattended_turn
        from gateway.session_context import _bound_session_value
        agent = get_active_subagent_parent()
        if (finite_turn_required() or unattended_turn() or getattr(agent, 'session_id', None) != caller.session_id
                or not callable(callback := getattr(agent, 'clarify_callback', None))):
            return None
        runner = getattr(callback, '__self__', None)
        owner = getattr(runner, '_approval_owner', None)
        if owner:
            authority, sid, _ = owner
            live = authority.sessions.get(sid)
            if live and live.event_stream.fanout.transports():
                return Surface(callback, caller.session_key, events=live.event_stream, sid=sid)
        server = sys.modules.get('tui_gateway.server')
        sid = _bound_session_value('HERMES_UI_SESSION_ID')
        if server and sid:
            from tui_gateway import server_requests, session_transports
            with server._sessions_lock:
                session = server._sessions.get(sid, {})
                clients = session_transports._session_answering_clients(sid) if session.get('agent') is agent else []
            if clients:
                peer = next((p for p in clients if getattr(p, 'desktop_local', False) and
                             getattr(getattr(getattr(p, '_ws', None), 'client', None), 'host', None) in ('127.0.0.1', '::1')), None)
                return Surface(callback, caller.session_key, sid=sid, tui=server_requests, peer=peer)
        # Native messaging input only, not a wake/cron/internal admission.
        ctx = getattr(runner, '_ctx', None)
        if (getattr(ctx, 'inbound_message_id', None) and not ctx.persist_user_display_kind
                and ctx.session_key == caller.session_key and ctx._status_adapter
                and getattr(ctx.source.platform, 'value', None) not in (None, 'local', 'api_server', 'cli')):
            return Surface(callback, caller.session_key)
    except (ImportError, AttributeError, TypeError):
        pass
    return None


def tag(marker, index):
    return f'{marker}:{index + 1} '


class LiveWaitBridge:
    def __init__(self, surface, read, marker=None):
        self.surface, self.read = surface, read
        self.marker = marker or uuid4().hex
        self.stop = Event()
        self.worker = None

    def start(self):
        if self.surface is None:
            return
        def watch():
            while not self.stop.wait(.15):
                try:
                    if (row := self.read()) and row['source'] == 'evolis_dashboard':
                        self.surface.settle(self.marker, row['interaction_result'])
                except (OSError, ValueError, KeyError, AttributeError, RuntimeError):
                    continue  # The tool-return path independently reconciles the durable result.
        self.worker = Thread(target=watch, daemon=True, name='evolis-live-wait')
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=1)
