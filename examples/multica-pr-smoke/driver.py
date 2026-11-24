"""Unregistered host-side PR smoke adapter; ports supply the fixture I/O."""

import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from evolis.checkout import Checkout
from evolis.session_binding import Caller, SessionBinding, require_execution
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError, bound_worktree


STAGES = ('issue', 'draft', 'review', 'merge', 'close')
FLOW = 'multica-pr-smoke'
ROUTE = 'local-deterministic-driver'
RECONCILED = 'smoke_review_reconciled'


def need(ok, message):
    if not ok:
        raise WorkspaceError(message)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def find_review(port, request, acknowledged=None):
    """Read only: the exact tagged trigger, unique reviewer Run and reply must agree."""
    matching = []
    for row in port.reviewer_runs(request['issue_id']):
        trigger = row.get('trigger_comment_id')
        if not text(trigger) or (row.get('workspace_id'), row.get('issue_id'), row.get('agent_id')) != (
                request['workspace'], request['issue_id'], request['agent']):
            continue
        thread = port.thread(request['issue_id'], trigger)
        roots = [c for c in thread if c.get('id') == trigger]
        if (len(roots) == 1 and not roots[0].get('parent_id')
                and roots[0].get('content') == request['message']):
            matching.append((row, trigger, thread))
    if len(matching) != 1:
        return None
    row, trigger, thread = matching[0]
    if ((acknowledged is not None and trigger != acknowledged)
            or row.get('status') != 'completed' or not text(row.get('id'))):
        return None
    replies = [c for c in thread if c.get('parent_id') == trigger and c.get('author_id') == request['agent']]
    if len(replies) != 1:
        return None
    reply = replies[0]
    content = reply.get('content')
    lines = [line.strip() for line in content.splitlines() if line.strip()] if text(content) else []
    if (reply.get('author_type') != 'agent' or not text(reply.get('id')) or len(lines) < 3
            or lines[:2] != ['REVIEW_PASS', request['head']]
            or {'REVIEW_FAIL', 'REVIEW_BLOCKED'}.intersection(lines)):
        return None
    return {'verdict': 'REVIEW_PASS', 'head': request['head'], 'review_run_id': row['id'],
            'trigger': trigger, 'reply': reply['id'], 'agent': request['agent']}


def make_profile(root):
    for name in ('workflow', 'task'):
        (root / name).mkdir(parents=True)
    nodes = []
    for index, stage in enumerate(STAGES):
        nodes.append({'id': stage, 'uses': stage, 'rely': list(STAGES[max(0, index - 1):index])})
        card = {'title': stage, 'guide': f'Run only the local {stage} adapter under the current claim.',
                'tools': [{'ref': f'smoke_{stage}'}], 'acceptance': [{'method': f'smoke.{stage}'}],
                'checkout': {'success': {'metadata': {'operation': 'string'}, 'evidence': {}}}}
        # JSON is valid YAML and avoids a dependency beyond Evolis itself.
        (root / 'task' / f'{stage}.yaml').write_text(json.dumps(card), encoding='utf-8')
    flow = {'schema': 'evolis.workflow/v1', 'id': FLOW, 'workspace': 'git', 'tasks': nodes}
    (root / 'workflow' / f'{FLOW}.yaml').write_text(json.dumps(flow), encoding='utf-8')
    (root / '.env').write_text('TEST_REPO_DIR=../fixture\nWORKSPACE_ROOT=../trees\n', encoding='utf-8')


def starts_for(snapshot, stage):
    return [d for d in snapshot['decisions'] if d['kind'] == 'task_tool_started' and d['task_name'] == stage]


def entry(snapshot, start, operation):
    """Resolve only this stage's same-claim receipt (ordinary or explicitly reconciled)."""
    call = start['call_id']
    matches = []
    for d in snapshot['decisions']:
        if (d.get('task_name'), d.get('claim_id'), d.get('binding_id'), d.get('tool_name')) != (
                start['task_name'], start['claim_id'], start['binding_id'], start['tool_name']):
            continue
        ordinary = d['kind'] == 'task_tool_finished' and d.get('call_id') == call == operation
        recovered = (start['task_name'] == 'review' and d['kind'] == RECONCILED and operation != call
                     and d.get('operation_id') == operation and d.get('original_call_id') == call)
        if ordinary or recovered:
            matches.append(d)
    if len(matches) == 1:
        d = matches[0]
        result = d.get('result')
        if (d.get('status') == 'ok' and isinstance(result, dict) and result and not result.get('error')
                and not d.get('late_after_stop') and not d.get('late_after_takeover')):
            if start['task_name'] != 'review' or (
                    (result.get('head'), result.get('verdict'), result.get('agent')) == (
                        start['request']['head'], 'REVIEW_PASS', start['request']['agent'])
                    and all(text(result.get(k)) for k in ('trigger', 'reply', 'review_run_id'))):
                return result
    return None


class Driver:
    """Reuse the Run's frozen task definitions and Checkout; never replay a started stage.

    The port supplies issue/draft/merge/close handlers and review_message,
    check_review_target, send_review, reviewer_runs and thread. Only send_review
    may post the review. Resume performs a single read pass for pending review.
    """

    def __init__(self, root, port, *, review_timeout=0):
        self.root, self.port = Path(root).resolve(), port
        self.review_timeout = review_timeout
        self.service = SessionBinding(self.root / 'profile')
        self.acceptance = {f'smoke.{stage}': self._verifier(stage) for stage in STAGES}
        self.checkout = Checkout(self.service, self.acceptance)

    def _snapshot(self):
        snapshot = self.service.bound_run(self.caller)
        need(snapshot['run_id'] == self.rid and snapshot['definition']['id'] == FLOW
             and snapshot['control']['binding']['binding_id'] == self.binding_id, 'Wrong Run or binding')
        return snapshot

    def _active(self, snapshot, stage, start):
        claim = snapshot['control']['claims'].get(stage, {}).get('claim_id')
        require_execution(snapshot, self.caller, task_id=stage, claim_id=claim)
        need(claim == start['claim_id'] and self.binding_id == start['binding_id']
             and snapshot['control'].get('stop_revision') == start['stop_revision'],
             'Original review/stage claim was superseded or stopped')

    def _verifier(self, stage):
        def verify(metadata, _):
            snapshot = self._snapshot()
            starts = starts_for(snapshot, stage)
            if len(starts) == 1:
                self._active(snapshot, stage, starts[0])
                if entry(snapshot, starts[0], metadata['operation']):
                    return []
            return ['No successful same-claim receipt']
        return verify

    def _commit(self, snapshot, decision):
        return self.service.store.commit(self.rid, expected_revision=snapshot['revision'],
                                         task_states={}, decision=decision)

    def _request(self, call, issue, p):
        need(all(text(x) for x in (issue['issue_id'], self.port.workspace, self.port.reviewer))
             and re.fullmatch('[0-9a-f]{40}', p['head']), 'Invalid review target')
        marker = f'Evolis review request: run={self.rid} call={call}'
        return {'issue_id': issue['issue_id'], 'workspace': self.port.workspace,
                'agent': self.port.reviewer, 'head': p['head'], 'marker': marker,
                'message': f'{self.port.review_message(p)}\n\n{marker}'}

    def _dispatch(self, snapshot, stage, prior):
        node = next(n for n in snapshot['definition']['tasks'] if n['id'] == stage)
        tool = f'smoke_{stage}'
        need(not starts_for(snapshot, stage) and tool in node['task']['tools'], 'Stage cannot be dispatched')
        start = {'kind': 'task_tool_started', 'task_name': stage, 'tool_name': tool,
                 'call_id': uuid4().hex, 'binding_id': self.binding_id,
                 'claim_id': snapshot['control']['claims'][stage]['claim_id'],
                 'stop_revision': snapshot['control'].get('stop_revision')}
        self._active(snapshot, stage, start)
        cwd = bound_worktree(snapshot.get('workspace'), None)
        identity = {key: start[key] for key in ('task_name', 'tool_name', 'binding_id', 'claim_id')}
        if stage == 'review':
            start['request'] = self._request(start['call_id'], prior['issue'], prior['p'])
            self.port.check_review_target(prior['issue'], prior['p'])
        admitted = self._commit(snapshot, start)  # Durable before invoking a side effect.
        if stage == 'review':
            request = start['request']
            trigger = self.port.send_review(request)
            need(text(trigger), 'Review trigger response missing; use read-only recovery')
            deadline = time.monotonic() + self.review_timeout
            while True:
                result = find_review(self.port, request, acknowledged=trigger)
                if result or time.monotonic() >= deadline:
                    break
                time.sleep(min(6, max(0, deadline - time.monotonic())))
            need(result, 'Original review is not confirmed; use read-only recovery')
        else:
            result = getattr(self.port, stage)(self.rid, cwd, **prior)
        need(isinstance(result, dict) and result and not result.get('error'), 'Stage result not confirmed')
        self._commit(admitted, {**identity, 'kind': 'task_tool_finished', 'call_id': start['call_id'],
                                'status': 'ok', 'result': result})
        return start['call_id']

    def _resume_stage(self, snapshot, stage, prior):
        starts = starts_for(snapshot, stage)
        need(len(starts) == 1, f'{stage}: no unique original operation; refusing replay')
        start = starts[0]
        self._active(snapshot, stage, start)
        call = start['call_id']
        receipt = self.service.operation(self.caller, call)
        need((receipt['run_id'], receipt.get('task_name'), receipt['operation_id'], receipt['revision']) == (
            self.rid, stage, call, snapshot['revision']), 'Original operation changed; inspect and resume again')
        if receipt['outcome'] == 'recorded':
            need(entry(snapshot, start, call), f'{stage}: original receipt is not a confirmed success')
            return call
        need(stage == 'review' and receipt['outcome'] == 'unknown', f'{stage}: unknown; refusing replay')
        seen = [d for d in snapshot['decisions'] if d['kind'] == RECONCILED and d.get('original_call_id') == call]
        if seen:
            need(len(seen) == 1 and entry(snapshot, start, seen[0]['operation_id']), 'Invalid reconciliation receipt')
            return seen[0]['operation_id']
        request = start.get('request')
        need(request and (request['issue_id'], request['head'], request['workspace'], request['agent']) == (
            prior['issue']['issue_id'], prior['p']['head'], self.port.workspace, self.port.reviewer),
            'Original review request does not match the persisted target')
        self.port.check_review_target(prior['issue'], prior['p'])
        result = find_review(self.port, request)
        need(result, f'review: original call {call} remains unknown; merge and close are locked')
        operation = uuid4().hex
        identity = {key: start[key] for key in ('task_name', 'tool_name', 'binding_id', 'claim_id')}
        # CAS refuses a concurrent stop, takeover, finish or other state change.
        # Record a new local fact, not a fabricated finish for the original call.
        self._commit(snapshot, {**identity, 'kind': RECONCILED, 'operation_id': operation,
                                'original_call_id': call, 'status': 'ok', 'result': result})
        return operation

    def _completed(self, snapshot, stage):
        accepts = [d for d in snapshot['decisions'] if d['kind'] == 'checkout'
                   and (d['task_name'], d['action'], d['to']) == (stage, 'success', 'S')]
        starts = starts_for(snapshot, stage)
        need(len(accepts) == len(starts) == 1, f'{stage}: no unique committed Checkout')
        start, accepted = starts[0], accepts[0]
        need((accepted['claim_id'], accepted['binding_id']) == (start['claim_id'], start['binding_id']),
             f'{stage}: Checkout belongs to a different claim')
        result = entry(snapshot, start, accepted['metadata']['operation'])
        need(result, f'{stage}: committed Checkout has no successful same-claim receipt')
        return result

    def run(self, *, resume=False):
        path = self.root / 'identity.json'
        if resume:
            identity = json.loads(path.read_text(encoding='utf-8'))
            self.rid, self.binding_id = identity['run_id'], identity['binding_id']
            self.caller = Caller(identity['controller'], ROUTE)
        else:
            make_profile(self.service.profile_root)
            self.caller = Caller(f'local-smoke-{uuid4().hex}', ROUTE)
            # Declared tools are private to this driver, never registered in the plugin.
            tools = {f'smoke_{stage}': self._dispatch for stage in STAGES}
            self.rid = self.service.run(self.caller, {'workflow_name': FLOW},
                                        CapabilityRegistry(tools, self.acceptance))['run_id']
            self.binding_id = self.service.bound_run(self.caller)['control']['binding']['binding_id']
            with path.open('x', encoding='utf-8') as stream:
                json.dump({'run_id': self.rid, 'controller': self.caller.session_id,
                           'binding_id': self.binding_id}, stream)
                stream.flush()
                os.fsync(stream.fileno())

        results, prior = {}, {}
        for i, stage in enumerate(STAGES):
            snapshot = self._snapshot()
            state = snapshot['task_states'][stage]
            if state != 'S':
                if state == 'P':
                    need(not starts_for(snapshot, stage), f'{stage}: previous operation exists; refusing replay')
                    claim = self.checkout.submit(self.caller, stage, 'claim')
                    need(claim.get('accepted'), f'{stage}: claim refused')
                    operation = self._dispatch(self._snapshot(), stage, prior)
                else:
                    need(resume and state == 'R', f'{stage}: cannot continue from {state}')
                    operation = self._resume_stage(snapshot, stage, prior)
                checked = self.checkout.submit(self.caller, stage, 'success', metadata={'operation': operation})
                need(checked.get('accepted'), f'{stage}: Checkout did not confirm success')
                snapshot = self._snapshot()
                expected = {s: ('S' if j <= i else 'P' if j == i + 1 else 'C') for j, s in enumerate(STAGES)}
                need(snapshot['task_states'] == expected, 'Unexpected committed progression')
            results[stage] = self._completed(snapshot, stage)
            prior['p' if stage == 'draft' else stage] = results[stage]
        return {'status': 'PASS', 'run_id': self.rid, 'results': results}
