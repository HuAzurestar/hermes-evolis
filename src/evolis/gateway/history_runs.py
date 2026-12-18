"""Read retained Run operations, joining only original ownership and exact delivery receipts."""

import json
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from evolis.core.continuation_recovery import HOST_APPROVAL, HOST_APPROVAL_LABELS
from evolis.core.run_store import RunStore
from evolis.gateway.history_model import Call, code, digest, identifier, stamp
from evolis.gateway.history_sources import Sources

__all__ = ['project_runs']

_MAX_RUNS = 256
_MAX_BYTES = 33554432
_MAX_RECEIPT = 16384
_PROVIDERS = {
    'multica-review': ('multica', 'Multica', '独立评审委派'),
    'math-role': ('multica', 'Multica', '角色委派'),
    'multica-role': ('multica', 'Multica', '角色委派'),
    'development-ready-ci': ('github', 'GitHub Actions', 'Development Ready CI'),
    'promotion-release': ('github', 'GitHub Actions', 'Release CI/CD'),
}
_CI = {'release_ready_ci': 'Release Ready CI', 'release_fixed_cd': 'Release CD',
       'development-ready-ci': 'Development Ready CI', 'github_ci': 'GitHub CI'}
_RESULTS = {'passed': '检查通过', 'failed': '失败', 'degraded': '观察降级', 'completed': '执行完成',
            'ambiguous': '执行身份不唯一', 'cancelled': '已取消', 'timed_out': '超时', 'interrupted': '已中断',
            'done': '已返回', 'blocked': '受阻', 'abnormal_terminal': '异常结束', 'heartbeat': '心跳',
            'help_requested': '请求协助', 'authorization_requested': '请求授权'}
_DELIVERY = {'delivery_accepted': '宿主接纳', 'delivery_rejected': '投递被拒', 'delivery_consumed': '原 Run 消费'}
_OWNER = ('task_name', 'claim_id', 'binding_id')


def _result(call: Call, result: dict, at, source: str) -> None:
    outcome = result.get('outcome') or result.get('review_status') or result.get('status')
    call.status = _RESULTS.get(outcome or '', '已回读 · 结果未知')
    call.reason = code(result.get('cause'))
    call.reply(at, '观察结果' if source == 'AwaitEngine' else 'Run 记录回执', call.status,
             reason=call.reason, source=source)


def _observe(call: Call, wait: dict) -> None:
    call.status = '已观察到运行' if wait.get('started') is True else '已登记观察'
    call.local(wait.get('started_at'), '登记 CI 观察', source='AwaitEngine')
    identity = wait.get('identity') or {}
    number, attempt = (identity.get(k) for k in ('actions_run_id', 'actions_attempt'))
    if all(isinstance(x, str) and re.fullmatch('[1-9][0-9]{0,19}', x) for x in (number, attempt)):
        call.add(None, '定位检查', f'Actions #{number} · attempt {attempt}', source='AwaitEngine')
    if wait.get('started') is True:
        call.add(None, '已观察到运行', source='AwaitEngine')
    for error in wait.get('errors', []):
        call.reason = code(error.get('cause'))
        call.add(None, '观察重试记录', reason=call.reason, source='AwaitEngine')
    if wait.get('readback'):
        _result(call, wait['readback'], None, 'AwaitEngine')


def _matches(wait: dict, run: str, start: dict) -> bool:
    spec = wait['spec']
    expected = {k: str(start[k]) for k in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    return (spec.get('scope') == dict(expected, run_id=run) and spec['target'] == start['target']
            and spec['kind'] == start['target']['kind'] and wait['started_at'] == start['started_at'])


def _attempt(call: Call, facts: dict, source='wake_attempts') -> None:
    state = {'scheduled': '已调度', 'refused': '唤醒未获确认'}.get(facts.get('status', ''), '未知')
    channel = {'cli_resume': 'CLI resume', 'native': 'Native'}.get(facts.get('channel', ''))
    call.status, call.reason = state, code(facts.get('reason'))
    prior = any(step.action.startswith('尝试唤醒') for step in call.steps)
    call.transport = channel if not prior or channel == call.transport else None
    call.add(facts.get('at'), '尝试唤醒 · ' + (channel or '未知'), state, reason=call.reason, source=source)


def _receipt(src: Sources, run: dict, delivery: str, kind: str) -> dict:
    name = sha256(f'{delivery}:{kind}'.encode()).hexdigest()[:32] + '.json'
    path = src.root / 'evolis' / 'runs' / run['run_id'] / 'events' / name
    if not src.safe(path):
        return {}
    if path.stat().st_size > _MAX_RECEIPT:
        raise ValueError('oversized receipt')
    event = json.loads(path.read_bytes())
    rev = event.get('revision')
    if (event.get('kind') != kind or event.get('source') != 'hermes' or event.get('delivery_id') != delivery
            or type(rev) is not int or not 0 <= rev <= run['revision']):
        raise ValueError('unconfirmed receipt')
    turn = event.get('turn_id')
    if kind == 'delivery_consumed' and not (isinstance(turn, str) and turn.strip() and turn != 'unknown'):
        raise ValueError('unconfirmed turn')
    return event


def _wake(src: Sources, run: dict, row: dict, revision: int) -> Call | None:
    delivery = identifier(row.get('delivery_id'))
    owner = row.get('candidate') or row
    if not delivery or not all(owner.get(k) and owner[k] != 'unknown' for k in _OWNER):
        return None
    rid = run['run_id']
    call = Call(digest(src.profile, 'wake', rid, delivery), 'hermes', 'Run', '唤醒原会话', 'Evolis', 'Hermes',
                rid, owner['task_name'], status='已登记 · 结果未知')
    at = src.times.get((rid, 'run.' + row['kind'], revision))
    call.local(at, '登记唤醒', 'delivery_id')
    if owner.get('action') == 'clarify_wake':
        _clarify(call, run['decisions'][revision:], delivery)
    for facts in sorted(src.wakes.pop((rid, delivery), []), key=lambda item: stamp(item.get('at')) or ''):
        if _owns_attempt(row, owner, facts, run['revision']):
            _attempt(call, facts)
        else:
            src.partial = True
    for kind, title in _DELIVERY.items():
        with src.isolate():
            event = _receipt(src, run, delivery, kind)
            if event and _confirmed(event, owner, revision, row.get('origin_turn_id')):
                call.status, call.reason = title, None
                call.reply(event.get('observed_at'), title, kind, source='Run events')
    return call


def _clarify(call: Call, rows: list, delivery: str) -> None:
    reservations = set()
    for row in rows:
        if row.get('delivery_id') != delivery or row.get('task_name') != call.task:
            continue
        key = identifier(row.get('attempt_id'))
        if not key:
            continue
        if row['kind'] == 'clarify_wake_reserved':
            reservations.add(key)
            call.local(row.get('at'), '登记答复唤醒尝试', 'clarify_wake_reserved')
        elif row['kind'] == 'clarify_wake_attempt' and key in reservations:
            reservations.remove(key)
            _attempt(call, row, 'Run')


def _owns_attempt(row: dict, owner: dict, facts: dict, revision: int) -> bool:
    if facts.get('task_name') != owner['task_name']:
        return False
    if facts['kind'] == 'external_wake_attempt':
        return (bool(row.get('operation_id')) and facts.get('operation_id') == row['operation_id']
                and facts.get('session_id') == row.get('session_id') and facts.get('provider') == row.get('provider'))
    return (owner.get('action') == 'clarify_wake' and 0 < facts['revision'] <= revision
            and all(facts.get(k) == owner[k] for k in _OWNER))


def _confirmed(event, owner, revision, origin):
    if event['kind'] == 'delivery_consumed' and (not origin or origin == event['turn_id']):
        return False
    return (event['revision'] >= revision and event.get('binding_id') == owner['binding_id']
            and event.get('task_name') == owner['task_name'])


def _same_owner(row, start):
    return all(start.get(key) and row.get(key) == start[key] for key in _OWNER)


def _external(src: Sources, run: dict, start: dict, revision: int, rows: list) -> Call:
    key, rid = start['operation_id'], run['run_id']
    endpoint, executor, purpose = _PROVIDERS[start['provider']]
    if endpoint == 'github':
        purpose = _CI.get(start['target'].get('kind'), purpose)
    call = Call(digest(src.profile, 'external', rid, key), endpoint, 'Run', purpose, 'Evolis', executor,
                rid, start.get('task_name'), status='已登记等待')
    at = stamp(start.get('started_at')) or src.times.get((rid, 'run.external_operation_started', revision))
    call.local(at, '登记等待', 'external_operation_started')
    if endpoint == 'github' and (wait := src.waits.get(key)):
        with src.isolate():
            if _matches(wait, rid, start):
                _observe(call, wait)
                del src.waits[key]
            else:
                src.partial = True
    _follow(src, run, call, start, rows)
    return call


def _follow(src: Sources, run: dict, call: Call, start: dict, rows: list) -> None:
    for revision, row in rows:
        kind = row['kind']
        if kind == 'external_role_progress' and row.get('task_name') == call.task:
            call.add(row.get('at'), '委派进度更新')
        elif kind == 'run_abort_wait' and _same_owner(row, start):
            call.status = '本地等待终止 · 远端未知'
            at = row.get('observed_at') or src.times.get((call.run_id, 'run.run_abort_wait', revision))
            call.local(at, '终止等待', call.status)
            return
        elif kind == 'external_operation_finished':
            if not _valid_finish(row, start):
                src.partial = True
                continue
            at = src.times.get((call.run_id, 'run.external_operation_finished', revision))
            _result(call, row.get('result') or {}, at, 'Run')
            if wake := _wake(src, run, row, revision):
                call.steps.extend(wake.steps)
                src.calls.append(wake)
            return


def _valid_finish(row, start):
    return (row.get('status') == 'finished' and _same_owner(row, start) and bool(start.get('session_id'))
            and bool(start.get('origin_turn_id')) and all(
        row.get(k) == start.get(k) for k in ('provider', 'target', 'origin_turn_id', 'session_id', 'started_at')))


def _alert(src: Sources, run: dict, row: dict, revision: int) -> Call | None:
    alert = row.get('stalled_alert') or {}
    if alert.get('reason') != HOST_APPROVAL:
        return None
    rid = run['run_id']
    reason = code(alert.get('outcome'))
    call = Call(digest(src.profile, 'alert', rid, revision), 'hermes', 'Run', '宿主审批阻塞', 'Hermes', 'Evolis',
                rid, row.get('task_name'), status=HOST_APPROVAL_LABELS.get(reason or '', '审批阻塞'), reason=reason)
    at = stamp(alert.get('timestamp')) or src.times.get((rid, 'run.stalled_alert', revision))
    call.add(at, '宿主审批回执', call.status, reason=reason)
    return call


def _run(src: Sources, run: dict) -> None:
    decisions = list(enumerate(run['decisions'], 1))
    starts = Counter(row.get('operation_id') for _, row in decisions if row['kind'] == 'external_operation_started')
    issue = ((run.get('execution_scope') or {}).get('issue') or {}).get('identifier')
    for rev, row in decisions:
        with src.isolate():
            call = _decision(src, run, rev, row, starts)
            if call:
                call.issue = issue
                src.calls.append(call)


def _dispatch(src, run, row, rev):
    if (row.get('status') != 'ok' or not row.get('call_id')
            or row.get('late_after_stop') or row.get('late_after_takeover')):
        return None
    result = row.get('result')
    if not isinstance(result, dict):
        return None
    if (row.get('tool_name') in ('evolis_multica_review_request', 'evolis_development_collaborate',
                                 'evolis_review_promote') and result.get('trigger_comment_id')
            and result.get('state') in ('review_in_progress', 'review_run_unconfirmed')):
        purpose = '发起独立评审'
        status = '评审执行未确认' if not result.get('review_run_id') else '已登记评审执行'
    elif result.get('child_issue_id') and result.get('agent_id') and result.get('state') == 'dispatched':
        purpose, status = '派发角色任务', '已派发'
    else:
        return None
    rid = run['run_id']
    call = Call(digest(src.profile, 'dispatch', rid, row['call_id']), 'multica', 'Run', purpose,
                'Evolis', 'Multica', rid, row.get('task_name'), status=status)
    at = src.times.get((rid, 'task_tool.finished', rev)) or row.get('observed_at')
    call.reply(at, '委派回执', status)
    return call


def _decision(src, run, rev, row, starts):
    kind = row['kind']
    if kind == 'task_tool_finished':
        return _dispatch(src, run, row, rev)
    if kind == 'stalled_alert':
        return _alert(src, run, row, rev)
    if kind in ('continuation_offer', 'await_operation'):
        return _wake(src, run, row, rev)
    if kind != 'external_operation_started' or row.get('provider') not in _PROVIDERS:
        return None
    key = identifier(row.get('operation_id'))
    if not key or starts[key] != 1:
        src.partial = True
        return None
    related = [(i, item) for i, item in enumerate(run['decisions'][rev:], rev + 1) if item.get('operation_id') == key]
    return _external(src, run, row, rev, related)


def _paths(src: Sources) -> list[tuple[float, Path]]:
    paths = []
    since = datetime.fromisoformat(src.since).timestamp()
    known = {key[0] for key in (*src.times, *src.wakes)}
    for path in (src.root / 'evolis/runs').glob('*/run.json'):
        with src.isolate():
            if not identifier(path.parent.name) or not src.safe(path):
                continue
            events = path.parent / 'events'
            changed = path.stat().st_mtime
            if events.is_dir() and not events.is_symlink():
                changed = max(changed, events.stat().st_mtime)
            # File times are a discovery hint only, never evidence for an operation or a receipt.
            if changed >= since or path.parent.name in known:
                paths.append((changed, path))
    return sorted(paths, reverse=True)


def project_runs(src: Sources) -> None:
    store = RunStore(src.root)
    budget = _MAX_BYTES
    for i, (_, path) in enumerate(_paths(src)):
        with src.isolate():
            if i >= _MAX_RUNS:
                src.truncated = True
                break
            size = path.stat().st_size
            if size > budget:
                src.truncated = True
                continue
            budget -= size
            _run(src, store.read(path.parent.name))
    _unlinked(src)


def _unlinked(src: Sources) -> None:
    # Evidence without a matching Run stays separate. No session, owner or completion is inferred.
    for key, wait in src.waits.items():
        with src.isolate():
            spec = wait['spec']
            if spec['kind'] in _CI:
                call = Call(digest(src.profile, 'await', key), 'github', 'AwaitEngine', _CI[spec['kind']],
                            'AwaitEngine', 'GitHub Actions', (spec.get('scope') or {}).get('run_id'))
                _observe(call, wait)
                src.calls.append(call)
    for (run, delivery), attempts in src.wakes.items():
        with src.isolate():
            call = Call(digest(src.profile, 'attempt', run, delivery), 'hermes', 'wake_attempts',
                        '唤醒尝试', 'Evolis', 'Hermes', run)
            for facts in sorted(attempts, key=lambda item: stamp(item.get('at')) or ''):
                _attempt(call, facts)
            src.calls.append(call)
