"""Regression tests for immutable native review briefs using real Git objects."""
import json
import subprocess
import tempfile
import unittest
import test_await_tool
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from evolis.adapters.hermes import await_tool as await_impl, review_reader
from evolis.adapters.hermes.await_tool import AwaitTool
from evolis.connectors.git.workspace import WorkspaceError
from evolis.core.run_store import RunConflictError
from evolis.workflows.development import review_materials


def read_manifest(pages):
    bootstrap = json.loads(pages[0])
    assert bootstrap['protocol'] == 'evolis-review-materials/v2'
    assert bootstrap['page_count'] == len(pages)
    ref = bootstrap['manifest']
    assert 0 < ref['first'] <= ref['last'] == len(pages) - 1
    raw = ''.join(pages[i] for i in range(ref['first'], ref['last'] + 1))
    assert len(raw.encode()) == ref['utf8_bytes']
    assert sha256(raw.encode()).hexdigest() == ref['sha256']
    manifest = json.loads(raw)
    first = 1
    for section in manifest['sections']:
        assert section['first'] == first <= section['last'] < ref['first']
        data = ''.join(pages[i] for i in range(first, section['last'] + 1))
        assert sha256(data.encode()).hexdigest() == section['sha256']
        first = section['last'] + 1
    assert first == ref['first']
    return ref, manifest


class ReviewCapacityTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_await_tool.AwaitTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.reader = review_reader.ReviewReader(fixture.binding.store, AwaitTool._authorized, fixture.root,
                                                 SimpleNamespace(register_tool=lambda **_: None))
        fixture.await_tool.reader = self.reader
        self.brief = SimpleNamespace(pin={'sha256': 'a' * 64}, goal='Pinned goal')

    def test_capacity_denial_never_commits_a_wait_and_can_retry(self):
        fixture = self.fixture
        other = {'correlation_id': 'already-in-use'}
        self.reader.reserve(self.brief, other, 0, parent_id='other')
        before = fixture.read()
        with (patch.object(review_reader, '_MAX_ACTIVE', 1),
              patch.object(await_impl, 'native_review_brief', return_value=self.brief)):
            with self.assertRaisesRegex(ValueError, 'at capacity'):
                fixture.launch()
            self.assertEqual(fixture.read(), before)
            self.assertEqual(fixture.host.launches, 0)
            self.reader.discard(other)
            self.assertEqual(fixture.launch()['status'], 'waiting')
            self.assertEqual(fixture.host.launches, 1)

    def test_reservation_is_released_when_run_commit_loses_cas(self):
        fixture = self.fixture
        with patch.object(await_impl, 'native_review_brief', return_value=self.brief):
            with patch.object(fixture.binding.store, 'commit', side_effect=RunConflictError('changed')):
                with self.assertRaises(RunConflictError):
                    fixture.launch()
            self.assertEqual(self.reader.deliveries, {})
            self.assertEqual(fixture.host.launches, 0)
            self.assertEqual(fixture.launch()['status'], 'waiting')


class NativeReviewMaterialsTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.repo = Path(root.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'candidate.py').write_text('answer = 41\n')
        (self.repo / 'helper[1].py').write_text('def helper():\n    return 7\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        base = self.git('rev-parse', 'HEAD')
        (self.repo / 'candidate.py').write_text('answer = 42\n')
        self.git('commit', '-qam', 'candidate')
        head = self.git('rev-parse', 'HEAD')
        self.facts = {'policy': {'repository': 'example/fixture'}, 'pr_number': 7, 'head_sha': head, 'base_sha': base}
        self.tested = {'head_sha': head, 'checkout': 'accepted', 'exit_code': 0}

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True).strip()

    def brief(self, *sources):
        return review_materials.build(self.repo, self.facts, list(sources), self.tested)

    def test_real_fixed_diff_and_literal_source_are_delivered_by_value(self):
        (self.repo / 'candidate.py').write_text('DIRTY_WORKTREE_SENTINEL\n')
        brief = self.brief('helper[1].py')
        ref, payload = read_manifest(brief.pages)
        self.assertEqual(payload['candidate'], {k: v for k, v in brief.pin.items() if k != 'sha256'})
        self.assertEqual(payload['self_test'], self.tested)
        contents = {s['name']: ''.join(brief.pages[s['first']:s['last'] + 1]) for s in payload['sections']}
        self.assertIn('-answer = 41\n+answer = 42\n', contents.pop('diff'))
        self.assertEqual(contents, {'candidate.py': 'answer = 42\n', 'helper[1].py': 'def helper():\n    return 7\n'})
        self.assertNotIn('DIRTY_WORKTREE_SENTINEL', str(brief.pages))
        self.assertEqual(brief.pin['sha256'], ref['sha256'])
        self.assertIn(brief.pin['sha256'], brief.goal)

    def test_bad_source_and_candidate_fail_closed(self):
        for name in ('../outside', '/etc/hosts', 'absent.py', 'helper*.py'):
            with self.subTest(name=name), self.assertRaisesRegex(WorkspaceError, 'Review materials:'):
                self.brief(name)
        for field, value in [('head_sha', self.facts['base_sha']), ('base_sha', '1' * 40), ('base_sha', 'HEAD')]:
            wrong = {**self.facts, field: value}
            with self.subTest(wrong=wrong), self.assertRaisesRegex(WorkspaceError, 'Review materials:'):
                review_materials.build(self.repo, wrong, [], self.tested)

    def test_serialized_brief_never_truncates(self):
        content = ''.join(f'line_{i:05d} = {i}\n' for i in range(6000))
        (self.repo / 'candidate.py').write_text(content)
        self.git('commit', '-qam', 'large candidate')
        self.facts['head_sha'] = self.tested['head_sha'] = self.git('rev-parse', 'HEAD')
        brief = self.brief()
        _, header = read_manifest(brief.pages)
        self.assertGreater(sum(map(len, brief.pages)), 203_212)
        self.assertEqual({s['name'] for s in header['sections']}, {'diff', 'candidate.py'})
        for row in header['sections']:
            data = ''.join(brief.pages[row['first']:row['last'] + 1])
            self.assertEqual(sha256(data.encode()).hexdigest(), row['sha256'])
            if row['name'] == 'candidate.py':
                self.assertEqual(data, content)

    def test_manifest_can_exceed_one_page_and_missing_or_corrupt_pages_fail(self):
        related = [f'paper/long-nested-directory/tex/source-unit-{"a" * 100}-{i}.tex' for i in range(29)]
        for name in related:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'TeX source {name}\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'many long names')
        self.facts['head_sha'] = self.tested['head_sha'] = self.git('rev-parse', 'HEAD')
        brief = self.brief(*related)
        ref, manifest = read_manifest(brief.pages)
        self.assertGreater(ref['last'], ref['first'])
        self.assertEqual({s['name'] for s in manifest['sections']}, {'diff', 'candidate.py', *related})
        for index in (ref['last'], manifest['sections'][-1]['last']):
            pages = dict(enumerate(brief.pages))
            pages[index] = pages[index][:-1]
            with self.assertRaises(AssertionError):
                read_manifest(pages)
            pages = dict(enumerate(brief.pages))
            pages[index] = '!' + pages[index][1:]
            with self.assertRaises(AssertionError):
                read_manifest(pages)

    def _pending_reader(self):
        scope = {'task_name': 'review', 'operation_id': 'review-op', 'run_id': 'fixture-run',
                 'correlation_id': 'fixture-correlation', 'claim_id': 'claim', 'binding_id': 'binding'}
        control = {'binding': {'binding_id': scope['binding_id']}, 'claims': {'review': dict(scope)},
                   'await': {'operation_id': scope['operation_id']}, 'execution_allowed': True, 'stop_revision': 19}
        snapshot = {'run_id': scope['run_id'], 'task_states': {'review': 'Q'}, 'control': control}
        states = {scope['run_id']: snapshot}
        host = SimpleNamespace(register_tool=lambda **_: None)
        reader = review_reader.ReviewReader(SimpleNamespace(read=states.get, states=states), AwaitTool._authorized, self.repo, host)
        reader.reserve(self.brief(), scope, 19, parent_id='parent')
        return reader, scope, control

    def test_reader_rejects_other_child_claim_binding_run_and_stop(self):
        reader, scope, control = self._pending_reader()
        reader.attach(scope, {'parent_session_id': 'parent', 'subagent_id': 'fixed-child'})
        with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'foreign-child')):
            self.assertIn('error', json.loads(reader.handle({'page': 0}, session_id='foreign')))
        with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'fixed-child')):
            read = lambda: json.loads(reader.handle({'page': 0}, session_id='child'))
            self.assertIn('untrusted_data', read())
            self.assertFalse(reader.complete(scope))
            for target, key, value in [(control['claims']['review'], 'claim_id', 'wrong'),
                                       (control['binding'], 'binding_id', 'wrong'),
                                       (control['await'], 'operation_id', 'another-wait'),
                                       (control, 'execution_allowed', False), (control, 'stop_revision', 20)]:
                original, target[key] = target[key], value
                self.assertIn('error', read())
                target[key] = original
        reader.discard(scope)
        self.assertFalse(reader.complete(scope))

    @staticmethod
    def _exchange(reader, *outputs, session='child', response='req', codex=False):
        messages = [({'type': 'function_call_output', 'output': data} if codex else
                     {'role': 'tool', 'content': data}) for data in outputs]
        reader._observe(False, session_id=session, api_request_id='req', request_messages=messages)
        reader._observe(True, session_id=session, api_request_id=response)

    def test_only_successful_provider_requests_can_supply_delivery_evidence(self):
        reader, scope, _ = self._pending_reader()
        reader.attach(scope, {'parent_session_id': 'parent', 'subagent_id': 'child'})
        delivery = reader.deliveries[scope['correlation_id']]
        scope = {**scope, 'review_materials': delivery.brief.pin}
        with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'child')):
            def verify():
                return reader.handle({'verify': True}, session_id='child')

            raw = [reader.handle({'page': i}, session_id='child') for i in range(len(delivery.brief.pages))]
            self.assertFalse(json.loads(verify())['verified'])
            self._exchange(reader, *raw, session='foreign')
            self._exchange(reader, *raw, response='unrelated')
            self.assertFalse(reader.complete(scope))
            self._exchange(reader, raw[0], raw[1][:-1], raw[0], *raw[2:])
            self.assertFalse(json.loads(verify())['verified'])
            self._exchange(reader, raw[1], codex=True)
            result = verify()
            self.assertTrue(json.loads(result)['verified'])
            self._exchange(reader, result[:-1])
            self.assertFalse(reader.verified(scope))
            self._exchange(reader, result, codex=True)
            self.assertTrue(reader.verified(scope))
            latest = verify()
            self._exchange(reader, result, latest[:-1])
            self.assertFalse(reader.verified(scope))
            self._exchange(reader, latest, response='unrelated')
            self.assertFalse(reader.verified(scope))
            self._exchange(reader, latest)
            self.assertTrue(reader.verified(scope))
            forged = {**json.loads(raw[1]), 'untrusted_data': 'altered after serialization'}
            self._exchange(reader, json.dumps(forged))
            self.assertFalse(reader.verified(scope))
            self.assertFalse(json.loads(verify())['verified'])

    def test_verify_only_reads_this_childs_delivered_pages(self):
        reader, scope, control = self._pending_reader()
        reader.attach(scope, {'parent_session_id': 'parent', 'subagent_id': 'child'})
        delivery = reader.deliveries[scope['correlation_id']]
        scope = {**scope, 'review_materials': delivery.brief.pin}
        ref, manifest = read_manifest(delivery.brief.pages)

        def verify(**extra):
            output = reader.handle({'verify': True, **extra}, session_id='child')
            self._exchange(reader, output)
            return json.loads(output)

        with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'child')):
            self.assertIn('error', verify(page=1))
            self.assertIn('error', verify(sha256=ref['sha256']))
            for i in reversed(range(len(delivery.brief.pages))):
                self.assertFalse(verify()['verified'])
                data = reader.handle({'page': i}, session_id='child')
                self.assertIn('untrusted_data', json.loads(data))
                self._exchange(reader, data)
            self.assertTrue(reader.complete(scope))
            self.assertFalse(reader.verified(scope))
            result = verify()
            self.assertTrue(reader.verified(scope))
            self.assertEqual(result['manifest']['sha256'], ref['sha256'])
            self.assertEqual([x['sha256'] for x in result['sections']], [x['sha256'] for x in manifest['sections']])
            for key, value in [(1, b'forged diff'), (ref['last'], b'{}'), (0, b'{}')]:
                with patch.dict(delivery.delivered, {key: value}):
                    failed = verify()
                    self.assertFalse(failed['verified'])
                    self.assertFalse(reader.verified(scope))
                    if key == 1:
                        self.assertEqual(failed['sections'][0]['sha256'], sha256(value).hexdigest())
            with patch.dict(delivery.operation['review_materials'], sha256='0' * 64):
                self.assertFalse(verify()['verified'])
            with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'foreign')):
                self.assertIn('error', verify())
            for target, key, value in [(control['claims']['review'], 'claim_id', 'other'),
                                       (control['binding'], 'binding_id', 'other'),
                                       (control['await'], 'operation_id', 'other'), (control, 'stop_revision', 20)]:
                with patch.dict(target, {key: value}):
                    self.assertIn('error', verify())
            reader.discard(scope)
            self.assertIn('error', verify())

    def test_verify_rejects_section_overlap_even_with_matching_digest(self):
        reader, scope, _ = self._pending_reader()
        reader.attach(scope, {'parent_session_id': 'parent', 'subagent_id': 'child'})
        delivery = reader.deliveries[scope['correlation_id']]
        ref, manifest = read_manifest(delivery.brief.pages)
        boot = json.loads(delivery.brief.pages[0])
        manifest['sections'][1]['first'] = 1
        raw = json.dumps(manifest).encode()
        digest = sha256(raw).hexdigest()
        boot['manifest'].update(sha256=digest, utf8_bytes=len(raw))
        delivery.operation['review_materials']['sha256'] = digest
        delivery.delivered = {i: page.encode() for i, page in enumerate(delivery.brief.pages)}
        delivery.delivered.update({0: json.dumps(boot).encode(), ref['first']: raw})
        with patch.object(review_reader, '_confirmed_child', return_value=('parent', 'child')):
            self.assertFalse(json.loads(reader.handle({'verify': True}, session_id='child'))['verified'])

    def test_revoked_slots_reclaimed_without_terminal_callback(self):
        reader, scope, control = self._pending_reader()
        brief = reader.deliveries[scope['correlation_id']].brief
        reader.discard(scope)
        for i in range(16):
            op = dict(scope, correlation_id=str(i), run_id=str(i), operation_id=f'op-{i}')
            snapshot = {'run_id': str(i), 'task_states': {'review': 'Q'},
                        'control': {**control, 'await': {'operation_id': op['operation_id']}}}
            reader.store.states[str(i)] = snapshot
            reader.reserve(brief, op, 19, parent_id='parent')
            reader.attach(op, {'parent_session_id': 'parent', 'subagent_id': f'child-{i}'})
        with self.assertRaisesRegex(ValueError, 'at capacity'):
            reader.reserve(brief, scope, 19, parent_id='parent')
        reader.store.read('0')['task_states']['review'] = 'R'
        reader.reserve(brief, scope, 19, parent_id='parent')
        self.assertNotIn('0', reader.deliveries)
        self.assertEqual(len(reader.deliveries), 16)
        self.assertIn('1', reader.deliveries)

    def test_pre_attach_read_waits_but_never_adopts_the_first_caller(self):
        for case in ('fixed', 'foreign', 'stop', 'claim', 'binding', 'discard'):
            with self.subTest(case=case), ThreadPoolExecutor(max_workers=1) as executor:
                reader, scope, control = self._pending_reader()
                entered = Event()
                original_wait = reader.ready.wait

                def wait(timeout):
                    entered.set()
                    return original_wait(timeout)

                child_id = 'foreign-child' if case == 'foreign' else 'fixed-child'
                with (patch.object(reader.ready, 'wait', side_effect=wait),
                      patch.object(review_reader, '_confirmed_child', return_value=('parent', child_id))):
                    future = executor.submit(reader.handle, {'page': 0}, session_id='reader')
                    self.assertTrue(entered.wait(2), 'page 0 never entered the pre-attach handoff')
                    self.assertFalse(future.done())
                    if case == 'stop':
                        control['stop_revision'] += 1
                    elif case == 'claim':
                        control['claims']['review']['claim_id'] = 'replacement'
                    elif case == 'binding':
                        control['binding']['binding_id'] = 'replacement'
                    if case == 'discard':
                        reader.discard(scope)
                    else:
                        reader.attach(scope, {'parent_session_id': 'parent', 'subagent_id': 'fixed-child'})
                    result = json.loads(future.result(timeout=2))
                    self.assertIn('untrusted_data' if case == 'fixed' else 'error', result)

    def test_unattached_or_wrong_parent_reader_gets_no_page(self):
        reader, _, _ = self._pending_reader()
        for parent_id in ('parent', 'unrelated-parent'):
            with (self.subTest(parent=parent_id), patch.object(review_reader, '_ATTACH_TIMEOUT', 0.01),
                  patch.object(review_reader, '_confirmed_child', return_value=(parent_id, 'child'))):
                self.assertIn('error', json.loads(reader.handle({'page': 0}, session_id='reader')))

    def test_verdict_rejects_incomplete_material_and_old_or_wrong_candidate(self):
        pin = review_materials.build(self.repo, self.facts, [], self.tested, preflight_id='check').pin
        scope = {'task_name': 'review', 'claim_id': 'claim', 'binding_id': 'binding'}
        result = {**scope, 'kind': 'await_operation', 'status': 'finished', 'operation_id': 'review-op',
                  'child_state': 'SUCCEEDED', 'review_materials': pin, 'review_materials_complete': True,
                  'review_materials_verified': True,
                  'summary': f'PASS {pin["head_sha"]}\nEvidence: fixture\nMaterials: {pin["sha256"]}'}
        pre = {**scope, 'kind': 'task_tool_finished', 'status': 'ok', 'call_id': 'check',
               'tool_name': 'evolis_development_collaborate',
               'result': {**self.facts, 'state': 'hermes_review_required', 'source_paths': []}}
        snapshot = {'decisions': [pre, result], 'control': {'claims': {'review': scope}, 'binding': scope}}
        approved = review_materials.verdict(snapshot, self.facts, 'review-op')
        self.assertTrue(approved['ready'])
        receipt = {**pre, 'call_id': 'accepted', 'result': approved}
        snapshot['decisions'].append(receipt)
        args = (self.repo, snapshot, 'review', 'claim', {'call_id': 'accepted'})
        self.assertEqual(review_materials.check_review_receipt(*args), [])
        for ignored in ({'late_after_takeover': True}, {'late_after_stop': True}, {'claim_id': 'old'},
                        {'binding_id': 'foreign'}, {'status': 'error'}):
            snapshot['decisions'] = [pre, result, receipt, {**pre, 'call_id': 'other', **ignored}]
            self.assertTrue(review_materials.verdict(snapshot, self.facts, 'review-op')['ready'])
        for later in ({'call_id': 'other'}, {'result': {**pre['result'], 'source_paths': ['helper[1].py']}}):
            snapshot['decisions'] = [pre, result, receipt, {**pre, **later}]
            self.assertFalse(review_materials.verdict(snapshot, self.facts, 'review-op')['ready'])
            self.assertTrue(review_materials.check_review_receipt(*args))
        snapshot['decisions'] = [result]
        self.assertFalse(review_materials.verdict(snapshot, self.facts, 'review-op')['ready'])
        for change in ({'review_materials_verified': False}, {'review_materials_complete': False}, {'review_materials': {}}, {'claim_id': 'old'},
                       {'binding_id': 'other'}, {'review_materials': {**pin, 'base_sha': 'a' * 40}},
                       {'summary': result['summary'] + '\nBLOCKED: lost page'},
                       {'summary': result['summary'] + f'\nPASS {pin["base_sha"]}'},
                       {'summary': f'Materials: {"0" * 64}\n' + result['summary']},
                       {'summary': result['summary'] + f'\nMaterials: {pin["sha256"]}'}):
            snapshot['decisions'] = [pre, {**result, **change}]
            self.assertFalse(review_materials.verdict(snapshot, self.facts, 'review-op')['ready'], change)
