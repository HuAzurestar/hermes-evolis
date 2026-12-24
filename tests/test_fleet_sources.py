"""Train picker with disposable committed Profile snapshots and host receipts."""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from pydantic import ValidationError

from evolis.contracts.train_sources import SourcePage
from evolis.core.run_events import record_delivery
from evolis.core.run_store import RunStore
from evolis.gateway.train_sources import resolve, search
from evolis.workflows.merge_train import dispatch, sources
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.release_promote import release_promotion

__all__: list[str] = []

_REPO = 'HuAzurestar/hermes-evolis'
_BRANCH = 'release-20261209000000-123'
_TAG = '0.3.66.20261209000000.123'
_HEAD = 'a' * 40
_CAR = Car(_BRANCH, _HEAD, fixed_tag=_TAG)


class SourceTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = str(uuid4())
        self.project = str(uuid4())

    def equal(self, actual, expected):
        if actual != expected:
            self.fail(f'{actual!r} != {expected!r}')

    def reject(self, reason, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except ValueError as exc:
            self.equal(str(exc), reason)
        else:
            self.fail(f'Missing refusal: {reason}')

    def save(self, run: dict):
        path = self.root / 'evolis' / 'runs' / run['run_id'] / 'run.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        run['revision'] = len(run['decisions'])
        path.write_text(json.dumps(run), encoding='utf-8')

    def seed(self, number=1, *, project=None) -> dict:
        issue = dict(project_id=project or self.project, issue_id=str(UUID(int=number)), identifier=f'POLA-{number}',
                     workspace_id=self.workspace, repository=_REPO, connection='private',
                     connection_fingerprint='private')
        binding = dict(kind='task_tool_finished', tool_name='evolis_multica_issue_bind', status='ok',
                       multica_binding=issue)
        policy = dict(repository=_REPO, base_branch=_BRANCH)
        facts = dict(head_sha='b' * 40, base_sha='c' * 40, pr_number=42, policy=policy)
        draft = dict(kind='task_tool_finished', tool_name='evolis_development_collaborate', status='ok',
                     result=dict(**facts, state='draft_published', planned_tag=_TAG))
        owner = dict(task_name='landing', claim_id=uuid4().hex, binding_id=uuid4().hex)
        landing = dict(kind='task_tool_finished', tool_name='evolis_development_confirm_landing', status='ok',
                       call_id=uuid4().hex, result=dict(**facts, ready=True, merge_sha=_HEAD), **owner)
        success = dict(kind='checkout', action='success', to='S', metadata=dict(call_id=landing['call_id']), **owner)
        definition = dict(schema='evolis.workflow/v1', id='evolis-development', tasks=[dict(id='landing', rely=[])])
        run = dict(schema='evolis.run/v1', definition=definition, run_id=f'{number:032x}', task_states={'landing': 'S'},
                   workspace=dict(repo_dir=str(self.root)), execution_scope=dict(issue=issue.copy(), repository=_REPO),
                   summary=f'Test delivery {number}', decisions=[binding, draft, landing, success],
                   control=dict(binding=dict(binding_id=owner['binding_id'], session_id='private-session')))
        self.save(run)
        return run

    def test_blank_and_filtered_pages_are_local_read_only(self):
        self.equal(search(self.root).items, [])
        self.equal(list(self.root.iterdir()), [])
        other = self.seed(2, project=str(uuid4()))
        second, first = self.seed(3), self.seed(1)
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob('*')}
        with (patch.object(dispatch, 'register_source', side_effect=AssertionError),
              patch('subprocess.Popen', side_effect=AssertionError),
              patch('socket.socket', side_effect=AssertionError)):
            page = search(self.root, project=self.project, limit=1)
            self.equal([r.run_id for r in page.items], [first['run_id']])
            end = search(self.root, project=self.project, limit=1, cursor=page.next_cursor or '')
            self.equal([r.run_id for r in end.items], [second['run_id']])
            self.equal(end.next_cursor, None)
            self.equal(end.source_version, page.source_version)
            self.equal(search(self.root, issue='pola-2').items[0].run_id, other['run_id'])
            self.equal(search(self.root, issue=str(UUID(int=3))).items, end.items)
            self.equal(search(self.root, keyword='DELIVERY 3', limit=1).items, end.items)
            self.equal(search(self.root, project=self.project, issue='POLA-2').items, [])
        self.equal({p: p.stat().st_mtime_ns for p in self.root.rglob('*')}, before)
        self.equal(page.capabilities.search_scope, 'profile')
        self.equal((page.items[0].fixed_tag, page.items[0].head), (_TAG, _HEAD))
        wire = page.model_dump_json()
        self.equal(SourcePage.model_validate_json(wire), page)
        for secret in ('private', str(self.root), 'connection', 'session_id', 'binding_id', 'claim_id'):
            self.equal(secret in wire, False)

    def test_strict_wire_validation(self):
        self.seed()
        page = search(self.root)
        for changes in ({'revision': True}, {'revision': '1'}, {'head': 'private'}, {'unexpected': 'private'}):
            data = page.model_dump(mode='json')
            data['items'][0].update(changes)
            try:
                SourcePage.model_validate_json(json.dumps(data))
            except ValidationError as exc:
                self.equal('private' in str(exc), False)
            else:
                self.fail('Accepted malformed source')

    def test_cursor_fences_filters_and_collection(self):
        for limit in (0, 101, True):
            self.reject('invalid_source_limit', search, self.root, limit=limit)
        self.seed(1)
        run = self.seed(2)
        token = search(self.root, limit=1).next_cursor
        self.reject('invalid_source_cursor', search, self.root, cursor=token, keyword='Test')
        self.reject('invalid_source_cursor', search, self.root, cursor='unknown')
        run['decisions'].append({'kind': 'run_takeover'})
        self.save(run)
        self.reject('invalid_source_cursor', search, self.root, cursor=token)

    def test_ineligible_and_mismatched_receipts_not_exposed(self):
        row = self.seed()
        row['task_states']['landing'] = 'R'
        self.save(row)
        row = self.seed(2)
        row['control']['cancelled'] = True
        self.save(row)
        row = self.seed(3)
        row['execution_scope']['review_only'] = True
        self.save(row)
        row = self.seed(4)
        row['decisions'][-2]['late_after_takeover'] = True
        self.save(row)
        row = self.seed(5)
        row['decisions'][-1]['binding_id'] = 'another'
        self.save(row)
        row = self.seed(6)
        row['decisions'][1]['result']['head_sha'] = '1' * 40
        self.save(row)
        row = self.seed(7)
        row['decisions'][1]['result']['planned_tag'] = '0.3.66.20261209000000.456'
        self.save(row)
        row = self.seed(8)
        row['execution_scope']['issue']['project_id'] = str(uuid4())
        self.save(row)
        row = self.seed(9)
        row['definition']['id'] = 'evolis-release-promote'
        self.save(row)
        row = self.seed(10)
        del row['decisions'][1]
        self.save(row)
        self.equal(search(self.root).items, [])

    def test_host_receipts_do_not_grant_resume_or_imply_execution(self):
        run = self.seed()
        candidate = dict(task_name='landing', binding_id=run['control']['binding']['binding_id'])
        offer = dict(kind='continuation_offer', delivery_id=uuid4().hex, candidate=candidate, origin_turn_id='first')
        run['decisions'].append(offer)
        self.save(run)
        store = RunStore(self.root)
        record_delivery(store, run, offer, 'delivery_accepted', 'first')
        page = search(self.root)
        self.equal((page.capabilities.observe, page.capabilities.wake, page.capabilities.resume), (True, False, False))
        self.equal(page.items[0].host.delivery, 'accepted')
        record_delivery(store, run, offer, 'delivery_consumed', 'next')
        self.equal(search(self.root).items[0].host.delivery, 'consumed')
        run['control']['binding']['binding_id'] = uuid4().hex
        run['control']['session_ended'] = True
        self.save(run)
        state = search(self.root).items[0].host
        self.equal((state.binding, state.delivery), ('ended', 'unknown'))

    def test_resolve_delegates_to_real_develop_admission(self):
        self.seed()
        item = search(self.root).items[0]
        with (patch.object(sources, 'github_origin', return_value=('origin', _REPO)),
              patch.object(sources, 'require_github_origin'), patch.object(sources, 'changed_ranges', return_value=[]),
              patch.object(release_promotion, 'pin_heat', return_value=(_HEAD, _TAG)) as pin,
              patch.object(dispatch, 'check_batch') as gate):
            node: RunNode = resolve(self.root, item.run_id, item.version, register_source=dispatch.register_source)
            self.equal(node.pinned_car(), _CAR)
            pin.assert_called_once_with(self.root, _BRANCH)
            gate.assert_called_once_with(self.root, (node,))
            gate.side_effect = ValueError('already_landed')
            self.reject('already_landed', resolve, self.root, item.run_id, item.version,
                        register_source=dispatch.register_source)

    def test_resolve_refuses_unpinned_other_or_stale_sources(self):
        run = self.seed()
        item = search(self.root).items[0]
        registrar = Mock()
        args = (self.root, item.run_id, item.version)
        self.reject('train_source_changed', resolve, self.root, item.run_id, 'stale', register_source=registrar)
        registrar.assert_not_called()
        for node in (RunNode(item.run_id, None), RunNode('d' * 32, _CAR, status='completed')):
            registrar.return_value = node
            self.reject('train_source_not_completed', resolve, *args, register_source=registrar)
        for car in (replace(_CAR, head='b' * 40), replace(_CAR, fixed_tag=None), replace(_CAR, branch='develop'),
                    replace(_CAR, fixed_tag='1.0.0.20261209000000.123')):
            registrar.return_value = RunNode(item.run_id, car, status='completed')
            self.reject('train_source_pin_changed', resolve, *args, register_source=registrar)

        def rebind(root, target, run_id):
            self.equal((root, target, run_id), (self.root, 'develop', item.run_id))
            run['control']['binding']['binding_id'] = uuid4().hex
            self.save(run)
            return RunNode(run_id, _CAR, status='completed')

        self.reject('train_source_changed', resolve, *args, register_source=rebind)
        registrar.reset_mock()
        self.reject('train_source_changed', resolve, *args, register_source=registrar)
        registrar.assert_not_called()

    def test_other_profile_and_ambiguous_call_are_not_authority(self):
        run = self.seed()
        item = search(self.root).items[0]
        self.root = self.root / 'another-profile'
        self.save(run)
        registrar = Mock()
        self.reject('train_source_changed', resolve, self.root, item.run_id, item.version, register_source=registrar)
        registrar.assert_not_called()
        run['decisions'].append(run['decisions'][-2].copy())
        self.save(run)
        self.equal(search(self.root).items, [])

    def test_consumption_needs_a_new_turn_on_the_same_binding(self):
        run = self.seed()
        candidate = dict(task_name='landing', binding_id=run['control']['binding']['binding_id'])
        offer = dict(kind='continuation_offer', delivery_id=uuid4().hex, candidate=candidate, origin_turn_id='same')
        run['decisions'].append(offer)
        self.save(run)
        record_delivery(RunStore(self.root), run, offer, 'delivery_consumed', 'same')
        self.equal(search(self.root).items[0].host.delivery, 'unknown')
