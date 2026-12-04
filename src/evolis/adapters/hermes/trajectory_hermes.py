"""Profile-local observer for the documented Hermes hook contract.

https://hermes-agent.nousresearch.com/docs/developer-guide/observer-hooks
https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks

Opt in with plugins.entries.evolis.settings.trajectory_enabled=true. Retains
selected prompt, response and tool content locally; recognition-based redaction
is not a guarantee. Provider request snapshots may include message history, but
the separate compatibility history and raw SDK objects are not retained. No
human-input answer fields, side-question leases, endpoint config or dashboard
relay. Observer gaps (missing host IDs/hooks or queue drops) are not backfilled.
"""

import atexit
from collections import OrderedDict
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import logging
import math
import re
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread

from ...core.trajectory.trajectory import TOKEN_FIELDS, TrajectoryStore, redact
from ...core.trajectory.trajectory_business import fingerprints, receipt_error, short_label, structured_error, version_label

LOG = logging.getLogger(__name__)

# Event kinds and the selected native payload fields (not the entire hook dict).
_API = 'api_call_count api_mode started_at message_count'
HOOKS = {
    'on_session_start': ('session.started', ''),
    'on_session_finalize': ('session.finished', 'reason'),
    'on_session_reset': ('session.reset', 'old_session_id new_session_id reason'),
    'pre_llm_call': ('turn.started', 'user_message is_first_turn parent_session_id'),
    'post_llm_call': ('turn.response', 'assistant_response'),
    # This is per run_conversation, not the end of a session identity.
    'on_session_end': ('turn.finished', 'completed failed interrupted turn_exit_reason'),
    'pre_api_request': ('llm.request', _API + ' tool_count request max_tokens'),
    'post_api_request': ('llm.usage', _API + ' ended_at finish_reason response_model response'),
    'api_request_error': ('llm.error', _API + ' ended_at status_code retry_count max_retries retryable reason error request'),
    'pre_tool_call': ('tool.started', 'args'),
    'post_tool_call': ('tool.finished', 'status result error_type error_message'),
    'post_compaction': ('context.compacted', 'old_session_id kind reason before_tokens after_tokens messages_removed'),
    'pre_approval_request': ('approval.requested', 'surface pattern_key'),
    'post_approval_response': ('approval.resolved', 'surface pattern_key choice decided_by'),
    'on_human_input_request': ('human_input.requested', 'kind request_id prompt'),
    'on_human_input_resolved': ('human_input.resolved', 'kind request_id outcome'),
    'subagent_start': ('subagent.started', 'child_goal'),
    'subagent_stop': ('subagent.finished', 'child_status child_summary tool_call_history'),
}
_SUBAGENT = 'parent_session_id parent_turn_id parent_subagent_id child_session_id child_subagent_id child_role'
_IDS = 'task_id tool_call_id api_request_id conversation_id telemetry_schema_version platform'.split()
_TOOL_OUTCOMES = {'ok': 'ok', 'error': 'error', 'blocked': 'blocked', 'cancelled': 'interrupted'}
_SUMMARIES = {
    'session.started': 'Session started', 'session.finished': 'Session ended', 'session.reset': 'Session reset',
    'turn.started': 'Turn started', 'turn.response': 'Assistant responded', 'turn.finished': 'Turn ended',
    'llm.request': 'Model request', 'llm.usage': 'Model responded', 'llm.error': 'Model request failed',
    'tool.started': 'Tool called', 'tool.finished': 'Tool returned', 'context.compacted': 'Context compacted',
    'approval.requested': 'Approval requested', 'approval.resolved': 'Approval resolved',
    'human_input.requested': 'Human input requested', 'human_input.resolved': 'Human input resolved',
    'subagent.started': 'Subagent started', 'subagent.finished': 'Subagent ended',
}
_PAIR_PHASE = {
    'llm.request': ('api_request_id', True), 'llm.usage': ('api_request_id', False),
    'llm.error': ('api_request_id', False), 'tool.started': ('tool_call_id', True),
    'tool.finished': ('tool_call_id', False),
    'approval.requested': ('approval', True), 'approval.resolved': ('approval', False),
    'human_input.requested': ('human_input', True), 'human_input.resolved': ('human_input', False),
}


def _text(value):
    return value if type(value) is str and value.strip() and value != 'unknown' else None


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _api_ms(value):
    if type(value) in (float, int) and 0 <= value < 2**63 / 1000 and math.isfinite(value):
        return _count(round(value * 1000))
    return None


def _outcome(hook, facts):
    if hook == 'on_session_end':
        if facts.get('interrupted') is True:
            return 'interrupted'
        if facts.get('turn_exit_reason') == 'blocked_by_plugin_pre_llm_call':
            return 'blocked'
        if facts.get('failed') is True:
            return 'error'
        if facts.get('completed') is True:
            return 'ok'
    if hook == 'post_tool_call':
        return _TOOL_OUTCOMES.get(_text(facts.get('status')) or '')
    if hook == 'api_request_error':
        return 'error'
    if hook == 'post_api_request':
        return 'ok'  # Provider response, not turn/task success.
    if hook == 'post_approval_response':
        return {'deny': 'denied', 'smart_deny': 'denied', 'once': 'ok', 'session': 'ok', 'always': 'ok',
                'smart_approve': 'ok', 'cancelled': 'interrupted'}.get(_text(facts.get('choice')) or '')
    if hook == 'on_human_input_resolved':
        return {'answered': 'ok', 'denied': 'denied', 'cancelled': 'interrupted',
                'interrupted': 'interrupted', 'timeout': 'error', 'error': 'error'}.get(
                    _text(facts.get('outcome')) or '')
    if hook == 'subagent_stop':
        return {'completed': 'ok', 'failed': 'error', 'interrupted': 'interrupted'}.get(
            _text(facts.get('child_status')) or '')
    return None


def _result_object(result):
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return {}
    return result if isinstance(result, dict) else {}


def _served_skill(tool, facts, result):
    """Fingerprint the content the host actually returned, not a later disk read."""
    if tool != 'skill_view' or facts.get('status') != 'ok':
        return None
    if result.get('success') is not True:
        return None
    name, content = _text(result.get('name')), result.get('content')
    args = facts.get('args')
    if not name or not isinstance(content, str) or not content or result.get('file_path') or (
            isinstance(args, dict) and args.get('file_path')):
        return None
    return f'{name}@sha256:{sha256(content.encode("utf-8", errors="surrogatepass")).hexdigest()}'


def _redact_result_text(raw, parsed):
    """Results often embed a JSON object in a string; redact both layers."""
    if not isinstance(raw, str) or not parsed:
        return raw
    textual = redact(raw)
    structured = redact(parsed)
    if _result_object(textual) == structured:
        return textual  # Preserve original formatting when text redaction suffices.
    return json.dumps(structured, ensure_ascii=False)


def _error_kind(hook, facts, result, outcome):
    if hook == 'post_tool_call':
        kind = receipt_error({'error': facts.get('error_message')}, result)
        if not kind:
            kind = next((mapped for source in (facts.get('error_type'), result.get('status'), facts.get('status'))
                         if (mapped := structured_error(source=source))), None)
        return kind or ('tool_exec_error' if outcome == 'error' else None)
    if hook == 'api_request_error':
        error = _result_object(facts.get('error'))
        kind = structured_error(source=error.get('type'), detail=error.get('message'))
        status = facts.get('status_code')
        if not kind and type(status) is int:
            if status in (408, 504):
                return 'timeout_or_hang'
            if status == 429 or 500 <= status <= 599:
                return 'env_or_network'
        return kind
    if hook == 'on_session_end' and outcome == 'blocked':
        return 'control_denied'
    if hook in ('post_approval_response', 'on_human_input_resolved'):
        if outcome == 'denied':
            return 'human_rejected'
        return structured_error(source=facts.get('outcome'))
    return None


def _summary_excerpt(value):
    if isinstance(value, list):
        value = next((part.get('text') for part in value if isinstance(part, dict)
                      and part.get('type') == 'text' and isinstance(part.get('text'), str)), None)
    if not isinstance(value, str):
        return None
    # Redact the whole value before truncating so token boundaries are preserved.
    safe = redact(value).strip()
    if not safe:
        return None
    first = re.split(r'\r?\n|(?<=[.!?。！？])\s+', safe, maxsplit=1)[0]
    return ''.join(ch for ch in first if ch.isprintable())[:140] or None


def _normalize(hook, facts):
    kind, fields = HOOKS[hook]
    if hook.startswith('subagent_'):
        # The delegation event belongs to the spawning turn. The child's own
        # hooks keep their own identity; never assign them the parent's Run.
        session_id = _text(facts.get('parent_session_id'))
        turn_id = _text(facts.get('parent_turn_id'))
        fields += ' ' + _SUBAGENT
    else:
        session_id = _text(facts.get('session_id'))
        turn_id = _text(facts.get('turn_id'))
    if not session_id:
        return None  # No safe trajectory key. Never use task_id or session_key as session_id.
    tool = _text(facts.get('tool_name')) if hook in ('pre_tool_call', 'post_tool_call') else None
    result = (_result_object(facts.get('result')) if hook == 'post_tool_call' and
              tool not in ('clarify', 'browser_vault') else {})
    outcome = _outcome(hook, facts)
    error_kind = _error_kind(hook, facts, result, outcome)
    error = facts.get('error')
    if hook == 'api_request_error' and isinstance(error, dict):
        # Keep the canonical type/message; do not retain additive fields here.
        facts = {**facts, 'error': {key: error[key] for key in ('type', 'message') if key in error}}
    raw_usage = facts.get('usage')
    # Hermes's post_api_request uses CanonicalUsage: input_tokens already
    # excludes the cache buckets. Do not subtract cache or include prompt_tokens.
    usage = ({name: _count(raw_usage.get(name)) for name in TOKEN_FIELDS}
             if hook == 'post_api_request' and isinstance(raw_usage, dict) else None)
    payload = {'hook': hook, **{key: facts[key] for key in (*_IDS, *fields.split()) if key in facts}}
    if hook == 'pre_tool_call' and tool == 'browser_vault':
        payload.pop('args', None)
    if hook == 'post_tool_call' and tool in ('clarify', 'browser_vault'):
        # These tool results can contain free-form user answers or secrets.
        payload.pop('result', None)
        payload.pop('error_message', None)
    elif hook == 'post_tool_call' and 'result' in payload:
        payload['result'] = _redact_result_text(payload['result'], result)
    skill = _served_skill(tool, facts, result) if hook == 'post_tool_call' else None
    for key in ('api_request_id', 'tool_call_id'):
        if _text(payload.get(key)) is None:
            payload.pop(key, None)
    label = short_label(tool) or (short_label(facts.get('model')) if kind.startswith('llm.') else None)
    summary = _SUMMARIES[kind] + (f': {label}' if label else '') + (f' ({outcome})' if outcome else '')
    if error_kind:
        summary += f' [{error_kind}]'
    excerpt = None
    if kind == 'turn.started':
        excerpt = _summary_excerpt(payload.get('user_message'))
    elif kind == 'turn.response':
        excerpt = _summary_excerpt(payload.get('assistant_response'))
    elif kind == 'tool.started' and isinstance(args := payload.get('args'), dict):
        excerpt = _summary_excerpt(next((args.get(key) for key in ('command', 'path', 'file_path')
                                         if isinstance(args.get(key), str)), None))
    elif kind == 'tool.finished' and type(result.get('exit_code')) is int:
        excerpt = f"exit={result['exit_code']}"
    if excerpt is None and error_kind:
        error = payload.get('error')
        excerpt = _summary_excerpt(payload.get('error_message') or
                                   (error.get('message') if isinstance(error, dict) else None))
    if excerpt:
        summary += f' — {excerpt}'
    return dict(track='agent', kind=kind, trajectory_id=session_id, session_id=session_id,
                turn_id=turn_id, tool=tool, provider=_text(facts.get('provider')),
                model=_text(facts.get('model')), agent_runtime='hermes', skill=skill,
                error_kind=error_kind, outcome=outcome, usage=usage, summary=summary,
                duration_ms=_api_ms(facts.get('api_duration')) if hook in ('post_api_request', 'api_request_error')
                else _count(facts.get('duration_ms')),
                observed_at=datetime.now(timezone.utc).isoformat(), payload=redact(payload))


class HermesTrajectory:
    def __init__(self, profile_home, *, binding_tags, queue_size=256, system_guide=None):
        self.store = TrajectoryStore(profile_home)
        self.binding_tags = binding_tags
        # Record the version registered by this plugin instance, not a whole
        # provider system prompt or a claim that every request contained it.
        self._system_guide_version = (f'evolis.system-guide@sha256:{sha256(system_guide.encode("utf-8")).hexdigest()}'
                                      if system_guide else None)
        self._queue = Queue(maxsize=queue_size)
        self._closed = Event()
        self._lock = Lock()
        self._warned = set()
        # State is strictly process-local evidence. Never scan files/history or
        # keep an unbounded map of abandoned IDs after gaps in host observation.
        self._pairs = OrderedDict()
        self._skills = OrderedDict()
        self._worker = Thread(target=self._write, name='evolis-trajectory', daemon=True)
        self._worker.start()
        atexit.register(self.close)

    def register(self, ctx):
        for hook in HOOKS:
            ctx.register_hook(hook, partial(self.observe, hook))
        if callable(getattr(ctx, 'on_unload', None)):
            ctx.on_unload(self.close)

    def _warn(self, reason):
        with self._lock:
            if reason in self._warned:
                return
            self._warned.add(reason)
        LOG.warning('Hermes trajectory: %s.', reason)  # Never log payloads or exceptions.

    def observe(self, hook, **facts):
        try:
            event = _normalize(hook, facts)
            if event is None:
                return
            # Read the binding at the fire site, not on the writer thread: a
            # later tool/checkout can advance the Run or change task ownership.
            try:
                tags = self.binding_tags(event['session_id']) or {}
            except Exception:
                tags = {}
                self._warn('Run attribution unavailable')
            with self._lock:
                if not self._closed.is_set():
                    self._attribute(event, facts, tags)
                    self._queue.put_nowait(event)
        except Full:
            self._warn('queue full; dropping observations')
        except Exception:
            self._warn('could not normalize an observation')
        # Do not return directives, including on pre_llm_call / pre_tool_call.

    @staticmethod
    def _remember(cache, key, value, limit):
        cache[key] = value
        cache.move_to_end(key)
        if len(cache) > limit:
            cache.popitem(last=False)

    def _attribute(self, event, facts, tags):
        session, turn, kind = (event[k] for k in ('session_id', 'turn_id', 'kind'))
        if kind in ('context.compacted', 'session.reset', 'session.finished'):
            for sid in (session, _text(facts.get('old_session_id'))):
                self._skills.pop(sid, None)
        if kind in ('session.reset', 'session.finished', 'turn.finished'):
            for key in tuple(self._pairs):
                if key[0] in (session, _text(facts.get('old_session_id'))) and (
                        kind != 'turn.finished' or key[1] == turn):
                    del self._pairs[key]

        if pair := _PAIR_PHASE.get(kind):
            field, starts = pair
            identity = _text(facts.get({'approval': 'tool_call_id', 'human_input': 'request_id'}.get(field, field)))
            if identity and (turn or field == 'human_input'):
                key = (session, turn, field, identity, event['tool'] if field == 'tool_call_id' else None)
                if starts:
                    self._remember(self._pairs, key, tags, 1024)
                elif key in self._pairs:
                    # Preserve empty authorization too: e.g. a Run created by
                    # this tool must not retroactively own its admission event.
                    tags = self._pairs.pop(key)

        skills = self._skills.get(session)
        if skill := event['skill']:
            if skills is None:
                skills = OrderedDict()
            self._remember(skills, skill.rsplit('@sha256:', 1)[0], skill, 64)
            self._remember(self._skills, session, skills, 128)
        if skills:
            self._skills.move_to_end(session)
            event['active_skills'] = sorted(skills.values())

        event.update(tags)
        if event.get('run_id'):
            event['trajectory_id'] = event['run_id']
        labels = [label for key in ('workflow', 'task', 'skill') if (label := version_label(event.get(key)))]
        if labels:
            event['summary'] += ' — ' + ' / '.join(labels)
        # response_model is what the host actually observed; a requested alias
        # alone is not an observed model revision. Do not infer one by pattern.
        event['fingerprints'] = fingerprints(event, **{
            **event.get('fingerprints', {}),
            'system_guide': self._system_guide_version,
            'model': _text(facts.get('response_model')) if kind == 'llm.usage' else None,
        })

    def _write(self):
        while not self._closed.is_set() or not self._queue.empty():
            try:
                event = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                self.store.append(**event)
            except Exception:
                self._warn('could not write an observation')

    def close(self):
        with self._lock:
            self._closed.set()
        self._worker.join(timeout=2)
        atexit.unregister(self.close)
        if self._worker.is_alive():
            self._warn('writer did not drain before shutdown deadline')
