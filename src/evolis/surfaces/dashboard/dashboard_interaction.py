"""HTML adapter for Interaction Spec v1. The interaction kernel owns adjudication."""
from html import escape
from urllib.parse import urlsplit


LIMIT = 4096


def secure_origin(origin):
    """Validate configured operator origin, not attacker-controlled forwarding headers."""
    try:
        parsed = urlsplit(origin)
        _ = parsed.port  # Reject malformed and out-of-range ports.
        return bool(parsed.hostname and parsed.username is None and parsed.password is None
                    and origin == f'{parsed.scheme}://{parsed.netloc}'
                    and (parsed.scheme == 'https' or parsed.scheme == 'http'
                         and parsed.hostname in ('127.0.0.1', '::1')))
    except ValueError:
        return False


def env_controls(variables):
    controls = []
    for n, var in enumerate(variables):
        name = escape(var['name'])
        label = escape(var.get('label') or var['name'])
        desc = escape(var.get('description') or '')
        required = ' required' if var.get('required', True) else ''
        controls.append(f'<fieldset><legend>{label} ({name})</legend><p>{desc}</p>'
                        f'<input aria-label="{name}" type="password" autocomplete="off" name="env_{n}"{required}>')
        if var.get('scope') == 'profile':
            controls.append(f'<label><input type="checkbox" name="profile_{n}" value="yes"> 保存至 Profile</label>')
        controls.append('</fieldset>')
    return ''.join(controls)


def env_values(variables, fields):
    remaining = dict(fields)
    values = {}
    for n, var in enumerate(variables):
        entry = remaining.pop(f'env_{n}', [''])
        if len(entry) != 1 or chr(0) in entry[0] or (not entry[0] and var.get('required', True)):
            raise ValueError('Missing or invalid environment entry.')
        if var.get('scope') == 'profile':
            consent = remaining.pop(f'profile_{n}', [])
            if entry[0] and consent != ['yes']:
                raise ValueError('Profile storage requires explicit confirmation.')
        if entry[0]:
            values[var['name']] = entry[0]
    if remaining:
        raise ValueError('Unexpected fields.')
    return values


def question_controls(questions):
    parts = []
    for n, q in enumerate(questions):
        parts.append(f'<fieldset><legend>{escape(q["question"])}</legend>')
        required = ' required' if q.get('required', True) else ''
        if q['kind'] == 'text_input':
            attrs = (f'name="answer_{n}" maxlength="{LIMIT}" '
                     f'placeholder="{escape(q.get("placeholder") or "")}"{required}')
            parts.append(f'<textarea {attrs}></textarea>' if q.get('multiline') else f'<input type="text" {attrs}>')
        else:
            kind = 'radio' if q['kind'] == 'single_select' else 'checkbox'
            other = q.get('allow_other', True)
            for choice in q['choices']:
                text = escape(choice)
                req = required if kind == 'radio' and not other else ''
                parts.append(f'<label><input type="{kind}" name="answer_{n}" value="{text}"{req}> {text}</label> ')
            if other:
                if kind == 'radio':
                    parts.append(f'<label><input type="radio" name="answer_{n}" value="{_other_marker(q)}"> 其他</label>')
                parts.append(f'<label>其他 <input type="text" name="other_{n}" maxlength="{LIMIT}"></label>')
        parts.append('</fieldset>')
    return ''.join(parts)


def _other_marker(question):
    marker = '__other__'
    while marker in question['choices']:
        marker += '_'
    return marker


def question_answers(questions, fields):
    remaining = dict(fields)
    answers = []
    for n, q in enumerate(questions):
        values = list(remaining.pop(f'answer_{n}', []))
        multi = q['kind'] == 'multi_select'
        if q['kind'] != 'text_input':
            if not multi and q.get('allow_other', True) and values == [_other_marker(q)]:
                values = []
                if not any(remaining.get(f'other_{n}', [])):
                    raise ValueError('Missing other answer.')
            if any(v not in q['choices'] for v in values):
                raise ValueError('Unknown option.')
            if q.get('allow_other', True):
                other = remaining.pop(f'other_{n}', [''])
                if len(other) != 1:
                    raise ValueError('Ambiguous other option.')
                if other[0]:
                    values.extend(other)
        elif values == ['']:
            values = []
        if ((not values and q.get('required', True)) or (not multi and len(values) > 1)
                or len(set(values)) != len(values)
                or any(not v.strip() or chr(0) in v or len(v) > LIMIT for v in values)):
            raise ValueError('Invalid or missing answer.')
        answers.append(values if multi else next(iter(values), ''))
    if remaining:
        raise ValueError('Unexpected fields.')
    return answers


def _identity(snapshot, wait):
    return dict(run_id=snapshot['run_id'], revision=str(snapshot['revision']),
                interaction_id=wait['interaction_id'], claim_id=wait['claim_id'])


def _questions(spec, candidate):
    return ([dict(q, allow_other=False) for q in spec['questions']] if candidate else spec['questions'])


def _hidden(snapshot, token, wait):
    hidden = {'csrf': token, **_identity(snapshot, wait)}
    return ''.join(f'<input type="hidden" name="{key}" value="{escape(value)}">' for key, value in hidden.items())


def recovery_form(snapshot, token, wait):
    from ...core.interaction import expired_approval_recoverable

    if not token or not expired_approval_recoverable(snapshot, wait):
        return ''
    return ('<section aria-label="审批已过期"><h2>审批已过期</h2>'
            '<p>恢复当前任务不会批准或拒绝此操作。请返回原会话，通过受保护的任务工具重新请求审批。</p>'
            f'<form method="post" action="{escape(snapshot["run_id"])}/interaction-recover">'
            f'{_hidden(snapshot, token, wait)}<button type="submit">恢复任务（不审批）</button></form></section>')


def submit_recovery(store, run_id, fields):
    from .dashboard_clarify import StaleClarify, pending_clarify
    from ...core.interaction import recover_expired_approval

    snapshot = store.read(run_id)
    pending = pending_clarify(snapshot)
    if not pending or pending[0]['kind'] != 'interaction_wait':
        raise StaleClarify('No active interaction to recover.')
    wait, _ = pending
    if fields != {key: [value] for key, value in _identity(snapshot, wait).items()}:
        raise StaleClarify('Recovery must match the exact wait and contain no answer.')
    return recover_expired_approval(store, run_id, expected_revision=snapshot['revision'],
                                    claim_id=wait['claim_id'], interaction_id=wait['interaction_id'])


def interaction_form(snapshot, token, wait, candidate):
    spec = wait['interaction_spec']
    controls = _hidden(snapshot, token, wait)
    if spec['mode'] == 'env_secret':
        controls += env_controls(spec['env_vars'])
    else:
        if candidate:
            controls += f'<p>候选 head：<code>{escape(candidate["head_sha"])}</code></p>'
        controls += question_controls(_questions(spec, candidate))
    detached = '<p>原会话已结束，仍可在网页提交确认并尝试自动唤醒。</p>' if snapshot['control'].get('session_ended') else ''
    return (f'<section aria-label="待确认"><h2>待确认 / 待审批</h2><p>{escape(spec.get("reason", ""))}</p>{detached}'
            f'<form method="post" autocomplete="off" action="{escape(snapshot["run_id"])}/interaction">'
            f'{controls}<button type="submit">提交确认</button></form></section>')


def submit_interaction(store, run_id, fields):
    from .dashboard_clarify import StaleClarify, approval_expired, pending_clarify

    snapshot = store.read(run_id)
    pending = pending_clarify(snapshot)
    if not pending or pending[0]['kind'] != 'interaction_wait' or approval_expired(pending[1]):
        raise StaleClarify('Interaction is not open.')
    wait, candidate = pending
    data = dict(fields)
    for key, value in _identity(snapshot, wait).items():
        if data.pop(key, None) != [value]:
            raise StaleClarify('Interaction changed.')
    spec = wait['interaction_spec']
    payload = (env_values(spec['env_vars'], data) if spec['mode'] == 'env_secret'
               else question_answers(_questions(spec, candidate), data))
    from ...core.interaction import resolve_interaction
    return resolve_interaction(store, run_id, expected_revision=snapshot['revision'], claim_id=wait['claim_id'],
                               interaction_id=wait['interaction_id'], source='evolis_dashboard', answers=payload)
