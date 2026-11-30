from hashlib import sha256
from legacy_block_fixture import seed_historical
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from legacy_block_fixture import legacy_block
from unittest.mock import patch

from evolis import _plugin as plugin
from evolis.query import Queries
from evolis.run_events import read_observations
from evolis.run_store import RunStore
from test_await_tool import Lifecycle


class Host:
    def __init__(self):
        self.sections, self.hooks, self.tools = {}, {}, {}
        self.sent = []
        self.accept_delivery = True
        self.middleware = {}
        self.subagent_lifecycle: Lifecycle | None = None

    def inject_message(self, text, *, session_key):
        self.sent.append((text, session_key))
        return self.accept_delivery

    def get_config(self, key):
        return None

    def register_system_prompt_section(self, id, content):
        self.sections[id] = content

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def register_middleware(self, name, callback):
        self.middleware[name] = callback

    def register_tool(self, *, name, handler, **kwargs):
        self.tools[name] = handler


class GuideTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name).resolve()
        self.root = repo / 'profile'
        source = repo / 'source'
        source.mkdir()
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        subprocess.run(['git', '-C', str(source), '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
                        'commit', '-qm', 'fixture', '--allow-empty'], check=True)
        for name in ('workflow', 'task'):
            (self.root / name).mkdir(parents=True)
        (self.root / '.env').write_text(f'TEST_REPO_DIR="{source.as_posix()}"\nWORKSPACE_ROOT="../work"\n')
        (self.root / 'workflow/demo.yaml').write_text('''\
schema: evolis.workflow/v1
id: demo
workspace: git
tasks:
  - {id: A, uses: a, rely: [], hint: advisory-A}
  - {id: B, uses: b, rely: [A], prompt: objective-B, hint: advisory-B}
''', encoding='utf-8')
        for name, tools in [('a', '[{ref: evolis_git_status}]'), ('b', '[]')]:
            (self.root / f'task/{name}.yaml').write_text(
                f'title: {name}\nguide: frozen-{name}\ntools: {tools}\nacceptance: []\n', encoding='utf-8')
        self.host = Host()
        modules = {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root),
            'tools.registry': SimpleNamespace(registry=SimpleNamespace(get_all_tool_names=lambda: [])),
            'agent.delegation_context': SimpleNamespace(is_delegated_child_process_context=lambda: self.child),
            'gateway.session_context': SimpleNamespace(_bound_session_value=lambda _: self.session,
                                                       bound_session_key=lambda: 'route'),
            'tools.approval_context': None,
        }
        env = patch.dict(sys.modules, modules)
        env.start()
        self.addCleanup(env.stop)
        self.session, self.child = 'main', False
        plugin.register(self.host)

    def call(self, name, **arguments):
        return json.loads(self.host.tools[name](arguments, session_id=self.session))

    def checkout(self, name, action):
        return self.call('evolis_checkout', task_name=name, action=action)

    def hook(self, session='main', **facts):
        results = [callback(session_id=session, **facts) for callback in self.host.hooks['pre_llm_call']]
        return next((result['context'] for result in results if result is not None), None)

    def current_context(self):
        return json.loads(self.hook().split('\n', 1)[1])

    def viewer_reply(self, turn_id, content, *, viewer=True, submission_id=None, finite: bool | None = False,
                     unattended=False, role='user', send=True, **row):
        meta = {'submission_id': turn_id if submission_id is None else submission_id}
        history = [dict(role=role, content=content, display_metadata=meta, **row)]
        ingress = SimpleNamespace(viewer_turn=SimpleNamespace(get=lambda: object() if viewer else None))
        modes = SimpleNamespace(finite_turn_required=lambda: finite, unattended_turn=lambda: unattended)
        with patch.dict(sys.modules, {'gateway.session_ingress': ingress, 'gateway.session_finite': modes}):
            guide = self.hook(turn_id=turn_id, user_message=content, conversation_history=history)
            if send and (result := self.wire({'messages': []}, turn_id=turn_id)):
                guide = result['request']['messages'][0]['content']
            return json.loads(guide.split(plugin.GUIDE_PREFIX, 1)[1]) if guide and plugin.GUIDE_PREFIX in guide else None

    def test_manual_text_and_image_resume_same_claim_without_clarify(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        claim = store.read(run)['control']['claims']['A']
        cases = [('blocked', {'reason': 'Need a test Profile'}, 'use the test Profile'),
                 ('attempt', {'external_question': 'Can you send a screenshot?'},
                  [{'type': 'image_url', 'image_url': {'url': 'private-image'}}])]
        for index, (action, metadata, content) in enumerate(cases):
            with self.subTest(action=action):
                self.assertTrue(legacy_block(RunStore(self.root), run, 'A', action, metadata)['accepted'])
                self.assertEqual(self.current_context()['next'], 'wait_for_human_reply')
                self.assertNotIn('arguments', self.current_context()['blocker'])
                turn = f'reply-{index}'
                guidance = self.viewer_reply(turn, content)
                assert guidance is not None
                snapshot = store.read(run)
                self.assertEqual(guidance['state'], 'R')
                self.assertEqual(snapshot['task_states'], {'A': 'R', 'B': 'C'})
                self.assertEqual(snapshot['control']['claims']['A'], claim)
                decision = snapshot['decisions'][-1]
                self.assertEqual((decision['kind'], decision['from'], decision['to'], decision['turn_id']),
                                 ('human_reply_resumed', 'B', 'R', turn))
                timeline = Queries(self.root).events(run, 'A')['events']
                resumed = next(e for e in timeline if e['kind'] == 'human_reply_resumed'
                               and e['decision']['turn_id'] == turn)
                self.assertTrue(resumed['observed_at'])
                from evolis.dashboard_runs import event_row
                self.assertIn('B → R', event_row(resumed))
                self.assertNotIn('clarify_wait', [d['kind'] for d in snapshot['decisions']])
                self.assertNotIn('private-image', json.dumps(snapshot))
        self.assertNotIn('error', self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status', tool_args={}))

    def test_unproven_machinery_and_replayed_admission_cannot_resume(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        def block():
            legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'Need fixture'})
            return store.read(run)

        blocked = block()
        self.hook(turn_id='no-provenance', user_message='yes', input_source='human')
        self.viewer_reply('automation', 'yes', viewer=False)
        self.viewer_reply('hidden', 'yes', display_kind='hidden')
        self.viewer_reply('tool', 'yes', role='tool')
        self.viewer_reply('assistant', 'yes', role='assistant')
        self.viewer_reply('blank', 'yes', submission_id=' ')
        self.assertIn('error', self.checkout('A', 'claim'))
        self.assertEqual(store.read(run), blocked)
        guidance = self.viewer_reply('human', 'the fixture is ready')
        assert guidance is not None
        self.assertEqual(guidance['state'], 'R')
        blocked_again = block()
        self.viewer_reply('replay', 'the fixture is ready', submission_id='human')
        self.assertEqual(store.read(run), blocked_again)

    def test_headless_and_unknown_admissions_do_not_resume(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'Need a fixture'})
        store = RunStore(self.root)
        blocked = store.read(run)
        for index, (finite, unattended) in enumerate(((True, False), (True, True), (False, True), (None, False))):
            with self.subTest(finite=finite, unattended=unattended):
                self.viewer_reply(f'noninteractive-{index}', 'Ready', finite=finite, unattended=unattended)
                self.assertEqual(store.read(run), blocked)

    def test_human_reply_only_commits_when_main_request_is_prepared(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'Need a fixture'})
        store = RunStore(self.root)
        blocked = store.read(run)
        self.viewer_reply('vetoed', 'fixture', send=False)  # Hermes does not build a request after a veto.
        self.assertEqual(store.read(run), blocked)
        self.assertIsNone(self.wire({'messages': []}, turn_id='vetoed:side_question'))
        self.assertEqual(store.read(run), blocked)
        self.finish('vetoed')
        self.assertIsNone(self.wire({'messages': []}, turn_id='vetoed'))
        self.assertEqual(store.read(run), blocked)

        self.compact()
        self.viewer_reply('real', 'fixture', send=False)
        with self.assertLogs(plugin.__name__, level='WARNING'):
            self.assertIsNone(self.wire({'input': None}, 'codex_responses', turn_id='real'))
        self.assertEqual(store.read(run), blocked)
        self.assertEqual(self.checkout('A', 'success')['error'], plugin.GUIDE_PAUSED)
        restored = self.wire({'messages': []}, turn_id='real')['request']
        self.assertIn('"state": "R"', restored['messages'][0]['content'])
        resumed = store.read(run)
        self.assertEqual(resumed['task_states']['A'], 'R')
        self.assertEqual(self.wire({'messages': []}, turn_id='real')['request'], restored)
        self.assertEqual(store.read(run), resumed)

    def test_legacy_question_offers_explicit_revision_bound_operator_recovery(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        legacy_block(RunStore(self.root), run, 'A', 'attempt', {'external_question': 'Which fixture?'})
        store = RunStore(self.root)
        before = store.read(run)
        guide = self.hook(turn_id='legacy', user_message='fixture')
        assert guide is not None
        self.assertIn('"next": "operator_unblock"', guide)
        self.assertNotIn('"questions"', guide)
        self.assertEqual(store.read(run), before)
        result = store.unblock(run, 'A', expected_revision=before['revision'])
        self.assertEqual(result['state'], 'R')
        self.assertEqual(store.read(run)['control']['claims'], before['control']['claims'])

    def test_staged_reply_does_not_resume_a_replacement_blocker(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'first'})
        initial = store.read(run)
        self.viewer_reply('stale-reply', 'first answer', send=False)
        self.assertEqual(store.read(run), initial)
        store.unblock(run, 'A', expected_revision=initial['revision'])
        legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'different issue'})
        replaced = store.read(run)
        result = self.wire({'messages': []}, turn_id='stale-reply')
        self.assertIn('different issue', result['request']['messages'][0]['content'])
        self.assertEqual(store.read(run), replaced)

    def test_multica_entry_only_uses_exact_current_host_input(self):
        from evolis.session_binding import SessionBinding

        card = 'https://multica.example.test/multica/team/issues/TEST-4'
        with (patch.object(SessionBinding, 'run', return_value={'accepted': True}) as run,
              patch.object(plugin, '_host_call_ids', return_value={'turn_id': 'current'}) as dispatch):
            self.assertIn('explicitly supplied', self.call('evolis_run', issue_url=card)['error'])
            self.hook(turn_id='current', user_message='检查一下 ' + card)
            self.assertIn('explicitly supplied', self.call('evolis_run', issue_url=card)['error'])
            self.hook(turn_id='current', user_message=card, parent_session_id='parent')
            self.assertIn('explicitly supplied', self.call('evolis_run', issue_url=card)['error'])
            self.viewer_reply('current', '开始修复 ' + card + '。使用 Owner/Repo', send=False)
            self.assertIn('explicitly selected', self.call('evolis_run', issue_url=card, repository='Other/Repo')['error'])
            self.assertIn('explicitly supplied', self.call('evolis_run', issue_url='TEST-5')['error'])
            dispatch.return_value = {'turn_id': 'other'}
            self.assertIn('explicitly supplied', self.call('evolis_run', issue_url=card, repository='Owner/Repo')['error'])
            run.assert_not_called()
            dispatch.return_value = {'turn_id': 'current'}
            self.assertEqual(self.call('evolis_run', issue_url=card), {'accepted': True})
            run.assert_called_once()
            self.assertEqual(run.call_args.args[1], {'issue_url': card, 'repository': 'owner/repo'})

    def test_legacy_native_clarify_matches_call_and_required_answers(self):
        from contextvars import ContextVar, copy_context

        turn = ContextVar('turn', default='turn')
        call = ContextVar('call', default='first')
        args = {'questions': [{'question': 'Required?'}, {'question': 'Also required?'}]}

        def normalize(questions):
            return ([dict(q, qid=f'q{i}', choices_offered=None, multi_select=False)
                     for i, q in enumerate(questions)], None)

        def fire(hook, **facts):
            for callback in self.host.hooks[hook]:
                self.assertIsNone(callback(session_id=self.session, **facts))

        def pre(args):
            fire('pre_tool_call', tool_name='clarify', args=args, turn_id=turn.get(), tool_call_id=call.get())

        def human(stage, outcome=None, request=None, kind='clarify'):
            fire(f'on_human_input_{stage}', kind=kind, request_id=request or call.get(), outcome=outcome)

        def execute(form_args, interaction):
            def dispatch():
                before = store.read(run)
                copy_context().run(pre, form_args)
                self.assertEqual(store.read(run), before)  # preflight must be read-only
                interaction()

            self.host.middleware['tool_execution'](
                tool_name='clarify', session_id=self.session, turn_id=turn.get(), tool_call_id=call.get(),
                next_call=dispatch)

        def post(outcome, rows, use_args=args):
            fire('post_tool_call', tool_name='clarify', args=use_args, turn_id=turn.get(), tool_call_id=call.get(),
                 status='ok', result=json.dumps({'outcome': outcome, 'responses': rows}))

        def row(text, status='answered', answer: str | None = 'private answer sentinel'):
            return {'question': text, 'choices_offered': None, 'status': status, 'user_response': answer}

        modules = {'tools.clarify_tool': SimpleNamespace(_normalize_questions=normalize)}
        with patch.dict(sys.modules, modules):
            run = self.call('evolis_run', workflow_name='demo')['run_id']
            self.checkout('A', 'claim')
            store = RunStore(self.root)
            # Historical clarify_wait retains its retry contract. New R claims
            # use the unified interaction suite in test_plugin_interactions.py.
            from evolis.clarify import question_contract
            old = store.read(run)
            claim = old['control']['claims']['A']
            contract = question_contract(normalize(args['questions'])[0])
            seed_historical(store, run, expected_revision=old['revision'], task_states={'A': 'B'}, decision={
                'kind': 'clarify_wait', 'task_name': 'A', 'from': 'R', 'to': 'B', **claim,
                'request_id': 'historical', 'call_id': 'historical', 'turn_id': 'old', 'stop_revision': None,
                'questions': contract, 'required_question_ids': ['q0', 'q1'], 'retry_form': args['questions']})
            state = lambda: store.read(run)['task_states']['A']
            before = store.read(run)
            call.set('blocked-before-form')
            self.host.middleware['tool_execution'](
                tool_name='clarify', session_id=self.session, turn_id=turn.get(), tool_call_id=call.get(),
                next_call=lambda: pre(args))
            fire('post_tool_call', tool_name='clarify', args=args, turn_id=turn.get(), tool_call_id=call.get(),
                 status='blocked', result=json.dumps({'error': 'Host blocked the call before dispatch'}))
            self.assertEqual(store.read(run), before)

            good = [row('Required?'), row('Also required?')]
            scenarios = [
                ('cancelled', good, 'form_not_submitted'),
                ('timed_out', good, 'form_not_submitted'),
                ('submitted', [good[0], row('Also required?', 'skipped', None)], 'required_answer_missing'),
                ('submitted', [good[0]], 'result_mismatch'),
                ('submitted', list(reversed(good)), 'result_mismatch'),
            ]
            for i, (outcome, rows, reason) in enumerate(scenarios):
                with self.subTest(reason=reason, outcome=outcome):
                    call.set(f'form-{i}')
                    def interaction():
                        human('request')
                        waiting = store.read(run)
                        self.assertEqual(waiting['task_states']['A'], 'B')
                        self.assertEqual(waiting['decisions'][-1]['request_id'], call.get())
                        human('resolved', outcome)
                        self.assertEqual(state(), 'B')  # notification is not an answer

                    execute(args, interaction)
                    post(outcome, rows)
                    self.assertEqual(state(), 'B')
                    self.assertEqual(store.read(run)['decisions'][-1]['reason'], reason)

            call.set('unrelated')
            other = {'questions': [{'question': 'Unrelated?'}]}
            execute(other, lambda: (human('request'), human('resolved', 'submitted')))
            post('submitted', [row('Unrelated?')], other)
            self.assertEqual(state(), 'B')

            call.set('valid')
            def valid_interaction():
                before = store.read(run)
                human('request', kind='approval')
                human('resolved', 'submitted')
                self.assertEqual(store.read(run), before)
                human('request')
                waiting = store.read(run)
                human('resolved', 'submitted', request='wrong-request')
                self.assertEqual(store.read(run), waiting)
                human('resolved', 'submitted')

            execute(args, valid_interaction)
            store.set_execution(run, allowed=False)
            store.set_execution(run, allowed=True)
            post('submitted', good)
            self.assertEqual(state(), 'B')

            # A fresh, exact retry works after reload and supersedes all stale calls.
            self.host = Host()
            plugin.register(self.host)
            call.set('fresh')
            execute(args, lambda: (human('request'), human('resolved', 'submitted')))
            call.set('valid')
            post('submitted', good)
            self.assertEqual(state(), 'B')
            guidance = self.current_context()
            self.assertEqual(guidance['next'], 'clarify_blocker')
            self.assertEqual(guidance['blocker']['arguments'], args)
            call.set('fresh')
            post('submitted', good)
            committed = store.read(run)
            self.assertEqual(committed['task_states'], {'A': 'R', 'B': 'C'})
            self.assertEqual(committed['decisions'][-1]['reason'], 'sufficient')
            self.assertEqual(committed['decisions'][-1]['claim_id'], committed['control']['claims']['A']['claim_id'])
            post('submitted', good)
            self.assertEqual(store.read(run), committed)
            self.assertNotIn('private answer sentinel', json.dumps(committed))

    def finish(self, turn_id, *, user_message=None):
        for hook in self.host.hooks['post_llm_call']:
            self.assertIsNone(hook(session_id=self.session, turn_id=turn_id, user_message=user_message,
                                   assistant_response='DONE!'))

    def record(self, ref='https://example.test/read-only', **metadata):
        return self.call('evolis_record_evidence', task_name='A', metadata=metadata,
                         evidence={'input': {'kind': 'url', 'ref': ref}})

    def test_run_preflight_rejects_native_tool_even_if_hermes_registers_it(self):
        registry = sys.modules['tools.registry'].registry
        native = SimpleNamespace(handler=lambda *_: self.fail('native tool must not be called'))
        registry.get_all_tool_names = lambda: ['read_file']
        registry.get_entry = lambda name: native if name == 'read_file' else None
        self.assert_rejected_tool_ref('read_file', '未注册')

    def test_run_preflight_requires_git_workspace_for_git_tool(self):
        workflow = self.root / 'workflow/demo.yaml'
        original = workflow.read_text(encoding='utf-8')
        workflow.write_text(original.replace('workspace: git\n', ''), encoding='utf-8')
        self.assert_rejected_tool_ref('evolis_git_status', 'workspace: git')

        workflow.write_text(original, encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.assertTrue(self.checkout('A', 'claim')['accepted'])
        result = self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status', tool_args={})
        self.assertEqual(result['status'], '')
        self.assertTrue(self.checkout('A', 'success')['accepted'])
        self.assertEqual(RunStore(self.root).read(run)['task_states'], {'A': 'S', 'B': 'P'})

    def test_run_preflight_rejects_experiment_tool_outside_its_workflow(self):
        self.assert_rejected_tool_ref('evolis_experiment_publish', 'github-experiment')

    def test_run_preflight_validates_await_without_requiring_git(self):
        workflow = self.root / 'workflow/demo.yaml'
        workflow.write_text(workflow.read_text(encoding='utf-8').replace('workspace: git\n', ''), encoding='utf-8')
        self.assert_rejected_tool_ref('evolis_await_tool', 'subagent lifecycle API')
        lifecycle = self.host.subagent_lifecycle = Lifecycle()
        lifecycle.mode = 'ready'
        plugin.register(self.host)
        created = self.call('evolis_run', workflow_name='demo')
        self.assertEqual(created['task_tools'], ['evolis_await_tool'])
        self.assertNotIn('workspace', created)
        self.assertTrue(self.checkout('A', 'claim')['accepted'])
        self.assertEqual(self.call('evolis_await_tool', task_name='A', operation_id='op', goal='Review')['status'],
                         'finished')
        self.assertEqual(lifecycle.launches, 1)

    def assert_rejected_tool_ref(self, ref, reason):
        card = self.root / 'task/a.yaml'
        card.write_text(card.read_text(encoding='utf-8').replace('evolis_git_status', ref), encoding='utf-8')
        result = self.call('evolis_run', workflow_name='demo')
        self.assertNotIn('run_id', result)
        self.assertRegex(result['error'], f'demo.*节点 A.*task/a.yaml.*tools\\[0\\].ref.*{ref}.*{reason}')
        self.assertEqual(list(RunStore(self.root).list_runs()), [])
        self.assertFalse(any(path.is_dir() for path in (self.root / 'evolis/runs').glob('*')))
        self.assertFalse((self.root.parent / 'work').exists())

    def test_run_preflight_reports_yaml_date_location_and_accepts_quoted_text(self):
        workflow = self.root / 'workflow/demo.yaml'
        invalid = workflow.read_text(encoding='utf-8').replace('hint: advisory-A}', 'hint: advisory-A, prompt: 2026-02-30}')
        workflow.write_text(invalid, encoding='utf-8')
        result = self.call('evolis_run', workflow_name='demo')
        self.assertNotIn('run_id', result)
        self.assertRegex(result['error'], r'demo.*workflow/demo\.yaml → YAML：.*day.*\n.*line 5, column \d+')
        self.assertEqual(list(RunStore(self.root).list_runs()), [])
        self.assertFalse((self.root.parent / 'work').exists())

        workflow.write_text(invalid.replace('2026-02-30', '"2026-02-30"'), encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.assertEqual(RunStore(self.root).read(run)['definition']['tasks'][0]['prompt'], '2026-02-30')

    def test_registered_await_rejects_child_at_tool_entry(self):
        lifecycle = self.host.subagent_lifecycle = Lifecycle()
        lifecycle.mode = 'ready'
        plugin.register(self.host)
        (self.root / 'task/a.yaml').write_text(
            'title: a\nguide: frozen-a\ntools: [{ref: evolis_await_tool}]\nacceptance: []\n', encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        before = store.read(run)
        self.child = True  # Even if dispatch carries the main Session ID.
        self.assertIn('error', self.call('evolis_await_tool', task_name='A', operation_id='op', goal='Review'))
        self.assertIn('error', self.checkout('A', 'success'))
        self.assertEqual(store.read(run), before)
        self.assertEqual(lifecycle.launches, 0)
        self.child = False
        self.assertIn('error', self.call('evolis_await_tool', task_name='A', operation_id='op', goal='Review',
                                         allowed_toolsets={'force': 'terminal'}))
        self.assertEqual(self.call('evolis_await_tool', task_name='A', operation_id='op', goal='Review')['status'],
                         'finished')
        self.assertEqual(store.read(run)['task_states'], {'A': 'R', 'B': 'C'})

    def test_takeover_through_registered_tool_boundary(self):
        from evolis.session_binding import SessionBinding

        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.assertTrue(self.checkout('A', 'claim')['accepted'])
        tool_result = self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status', tool_args={})
        self.finish('old-turn')
        self.assertTrue(self.host.sent)
        service = SessionBinding(self.root)
        before = service.store.read(run)
        self.assertNotIn('evolis_takeover', self.host.tools)
        service.takeover(run, 'replacement', expected_revision=before['revision'])
        self.assertIn('error', self.checkout('A', 'success'))
        self.session = 'replacement'
        self.child = True
        self.assertIn('error', self.call('evolis_run', run_id=run))
        self.child = False
        self.assertIn('error', self.checkout('A', 'success'))
        self.assertEqual(self.call('evolis_run', run_id=run)['guide'], 'frozen-a')
        lookup = self.call('evolis_list', instance='workflow_run', operation_id=tool_result['call_id'])
        self.assertEqual(lookup['receipt']['result'], {'status': ''})
        token = self.host.sent[-1][0]
        self.assertTrue(any(reply and reply.get('action') == 'block' for reply in (
            hook(session_id=self.session, turn_id='later', user_message=token)
            for hook in self.host.hooks['pre_llm_call'])))
        self.assertTrue(self.checkout('A', 'success')['accepted'])

    def test_repair_checkout_queues_successor_claim_without_claiming_for_the_agent(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        payload = self.record(value='read marker')
        self.assertTrue(payload['recorded'])
        store = RunStore(self.root)
        self.assertEqual(store.read(run)['task_states'], {'A': 'R', 'B': 'C'})
        self.finish('original')
        self.finish('original')
        self.assertEqual(len(self.host.sent), 1)
        message, route = self.host.sent[0]
        self.assertEqual(route, 'route')
        context = self.hook(turn_id='repair', user_message=message)
        arguments = json.loads(context.split('Arguments: ', 1)[1])
        self.assertEqual(arguments['metadata'], {'value': 'read marker'})
        result = self.call('evolis_checkout', **arguments)
        self.assertTrue(result['accepted'])
        self.finish('repair')
        self.assertEqual(len(self.host.sent), 2)
        snapshot = store.read(run)
        self.assertEqual(snapshot['task_states'], {'A': 'S', 'B': 'P'})
        events = {e['kind']: e for e in read_observations(store, snapshot)
                  if e.get('task_name') == 'A' and 'delivery_id' in e}
        self.assertEqual(events['delivery_accepted']['delivery_id'], events['delivery_consumed']['delivery_id'])
        self.assertEqual((events['delivery_accepted']['turn_id'], events['delivery_consumed']['turn_id']),
                         ('original', 'repair'))
        self.finish('manual')
        message = self.host.sent[-1][0]
        self.assertIn('Claim the current Task "B"', self.hook(turn_id='claim-B', user_message=message))

    def run_command(self, verb, run):
        launcher = Path(__file__).resolve().parents[1] / 'evolis.py'
        result = subprocess.run([sys.executable, str(launcher), 'run', verb, run,
                                 '--profile-root', str(self.root), '--json'],
                                check=True, capture_output=True, encoding='utf-8')
        return json.loads(result.stdout)

    def test_stop_persists_and_queued_hint_stays_revoked_after_resume(self):
        from evolis.query import Queries

        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.record()
        self.finish('origin')
        stale = self.host.sent[0][0]
        before = RunStore(self.root).read(run)
        self.assertEqual(self.run_command('stop', run)['host_interrupt'], 'unknown')
        self.assertFalse(self.run_command('stop', run)['changed'])
        self.host = Host()
        plugin.register(self.host)  # No in-memory permission or queued token state survives.
        self.assertEqual(self.call('evolis_run', run_id=run)['state'], 'R')
        self.finish('stopped')
        self.assertEqual(self.host.sent, [])
        self.assertIn('not permitted', self.checkout('A', 'success')['error'])
        tool = {'task_name': 'A', 'tool_name': 'evolis_git_status', 'tool_args': {}}
        self.assertIn('not permitted', self.call('evolis_task_tool', **tool)['error'])
        self.assertIn('not permitted', self.record()['error'])
        pre = self.host.hooks['pre_llm_call'][0]
        for turn in ('stale-stopped', 'stale-resumed'):
            self.assertEqual(pre(session_id='main', turn_id=turn, user_message=stale)['action'], 'block')
            if turn == 'stale-stopped':
                self.assertEqual(self.run_command('resume', run)['session_connection'], 'unverified')
        self.assertFalse(self.run_command('resume', run)['changed'])
        current = RunStore(self.root).read(run)
        self.assertEqual(current['task_states'], before['task_states'])
        self.assertEqual(current['control']['claims'], before['control']['claims'])
        self.assertEqual(current['decisions'][:-2], before['decisions'])
        self.assertEqual([d['kind'] for d in current['decisions'][-2:]], ['run_stop', 'run_resume'])
        events = [e for e in Queries(self.root).events(run)['events'] if e['kind'].startswith('run_')]
        self.assertEqual([e['kind'] for e in events], ['run_stop', 'run_resume'])
        self.assertEqual(events[-2]['decision']['host_interrupt'], 'unknown')
        self.assertEqual(self.host.sent, [])  # resume does not send a Turn.
        self.finish('fresh')
        self.assertNotEqual(self.host.sent[0][0], stale)
        self.assertIn('accepted continuation', self.hook(turn_id='new', user_message=self.host.sent[0][0]) or '')
        self.assertIn('status', self.call('evolis_task_tool', **tool))
        self.assertTrue(self.checkout('A', 'success')['accepted'])

    def test_consumed_turn_cannot_act_after_stop_and_resume(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.record()
        self.finish('origin')
        self.assertIn('accepted continuation', self.hook(turn_id='old-turn', user_message=self.host.sent[0][0]) or '')
        self.run_command('stop', run)
        self.run_command('resume', run)
        with patch.object(plugin, '_host_call_ids', return_value={'turn_id': 'old-turn'}):
            self.assertIn('revoked', self.checkout('A', 'success')['error'])
            self.assertIn('revoked', self.record()['error'])
            self.assertIn('revoked', self.call('evolis_task_tool', task_name='A',
                                              tool_name='evolis_git_status', tool_args={})['error'])
        self.finish('old-turn')
        self.assertEqual(len(self.host.sent), 1)
        self.assertEqual(RunStore(self.root).read(run)['task_states']['A'], 'R')

    def test_rejected_hint_cannot_start_fresh_continuation_after_resume(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.record()
        self.finish('origin')
        stale = self.host.sent[0][0]
        self.run_command('stop', run)
        self.run_command('resume', run)
        pre = self.host.hooks['pre_llm_call'][0]
        self.assertEqual(pre(session_id='main', turn_id='replay', user_message=stale)['action'], 'block')
        snapshot = RunStore(self.root).read(run)
        for hook in self.host.hooks['post_llm_call']:
            hook(session_id='main', turn_id='replay', user_message=stale)
        self.assertEqual(RunStore(self.root).read(run), snapshot)
        self.assertEqual(len(self.host.sent), 1)
        self.finish('new-manual-turn')
        self.assertEqual(len(self.host.sent), 2)

    def test_stop_resume_preserves_wait_error_and_dependencies(self):
        store = RunStore(self.root)
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        for state in ('Q', 'B', 'E'):
            with self.subTest(state=state):
                before = store.read(run)
                if state == 'B':
                    seed_historical(store, run, expected_revision=before['revision'], task_states={'A': 'B'},
                                    decision={'kind': 'historical_wait'})
                else:
                    store.commit(run, expected_revision=before['revision'], task_states={'A': state},
                                 decision={'kind': 'fixture_wait_or_error'})
                store.set_execution(run, allowed=False)
                store.set_execution(run, allowed=True)
                self.finish(state)
                self.assertEqual(self.host.sent, [])
                self.assertEqual(store.read(run)['task_states'], {'A': state, 'B': 'C'})
                self.assertIn('error', self.checkout('A', 'claim'))

    def test_stop_during_checkout_discards_uncommitted_transition(self):
        from evolis.checkout import Checkout
        from evolis.session_binding import Caller, SessionBinding
        from evolis.workflow import CapabilityRegistry

        path = self.root / 'task/a.yaml'
        path.write_text(path.read_text().replace('acceptance: []', 'acceptance: [{method: race}]'))
        caller = Caller('main', 'route')
        service = SessionBinding(self.root)
        store = service.store
        run = service.run(caller, {'workflow_name': 'demo'}, CapabilityRegistry(
            {'evolis_git_status': lambda: None}, {'race': lambda: []}))['run_id']

        def stop_during_verification(*_):
            store.set_execution(run, allowed=False)
            store.set_execution(run, allowed=True)
            return []

        checkout = Checkout(service, {'race': stop_during_verification})
        self.assertTrue(checkout.submit(caller, 'A', 'claim')['accepted'])
        self.assertIn('not confirmed', checkout.submit(caller, 'A', 'success')['error'])
        self.assertEqual(store.read(run)['task_states'], {'A': 'R', 'B': 'C'})

    def test_stop_during_tool_keeps_a_late_receipt_without_advancing(self):
        from evolis.task_tools import WORKSPACE_TOOLS

        store = RunStore(self.root)
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')

        def stop_after_admission(*_):
            store.set_execution(run, allowed=False)
            store.set_execution(run, allowed=True)
            return {'status': 'fixture'}

        with patch.dict(WORKSPACE_TOOLS, {'evolis_git_status': stop_after_admission}):
            outcome = self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status', tool_args={})
        self.assertTrue(outcome['late_after_stop'])
        current = store.read(run)
        self.assertEqual(current['task_states'], {'A': 'R', 'B': 'C'})
        start, stop, resume, receipt = current['decisions'][-4:]
        self.assertEqual([d['kind'] for d in (start, stop, resume, receipt)],
                         ['task_tool_started', 'run_stop', 'run_resume', 'task_tool_finished'])
        self.assertEqual(start['call_id'], receipt['call_id'])
        self.assertTrue(receipt['late_after_stop'])

    def test_committed_evidence_resets_idle_without_experiment_result(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.finish('execute')
        self.assertIn('next-step hint', self.hook(turn_id='retry', user_message=self.host.sent[0][0]) or '')
        self.finish('retry')
        self.assertEqual(len(self.host.sent), 2)
        store = RunStore(self.root)
        self.assertEqual(store.read(run)['decisions'][-1]['motion']['consecutive_idle_turns'], 1)
        self.hook(turn_id='new-evidence', user_message=self.host.sent[-1][0])
        self.record()
        self.finish('new-evidence')
        self.assertEqual(len(self.host.sent), 3)
        self.assertEqual(store.read(run)['decisions'][-1]['motion']['consecutive_idle_turns'], 0)

    def test_waiting_terminal_and_revoked_do_not_send(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        waiting = legacy_block(RunStore(self.root), run, 'A', 'attempt', {'external_question': 'Need a human answer'})
        self.assertEqual(waiting['current']['state'], 'B')
        self.finish('waiting')
        self.assertEqual(self.host.sent, [])
        store = RunStore(self.root)
        # Drive the remaining negative states via committed control snapshots;
        # neither completion nor withdrawal may be inferred from model text.
        snapshot = store.read(run)
        store.commit(run, expected_revision=snapshot['revision'], task_states={'A': 'F'},
                     decision={'kind': 'fixture_terminal'})
        self.finish('terminal')
        self.assertEqual(self.host.sent, [])

    def test_plain_running_task_points_to_ask_and_legacy_block_remains_recoverable(self):
        workflow = self.root / 'workflow/demo.yaml'
        workflow.write_text(workflow.read_text().replace(', hint: advisory-A', ''), encoding='utf-8')
        card = self.root / 'task/a.yaml'
        card.write_text(card.read_text().replace('evolis_git_status', 'evolis_multica_issue_details'), encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.call('evolis_task_tool', task_name='A', tool_name='evolis_multica_issue_details', tool_args={})
        store = RunStore(self.root)
        before = store.read(run)
        self.assertEqual(before['decisions'][-1]['kind'], 'task_tool_finished')
        self.assertEqual(before['decisions'][-1]['status'], 'error')
        self.finish('manual')
        self.assertEqual(len(self.host.sent), 1)
        token, route = self.host.sent[0]
        self.assertEqual(route, 'route')
        context = self.hook(turn_id='continuation', user_message=token)
        self.assertIn('evolis_ask', context or '')
        self.assertIn('Continue this same Task', context or '')
        result = legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'The fixture has no authorized input.'})
        self.assertTrue(result['accepted'])
        self.assertEqual((result['receipt']['from'], result['receipt']['to']), ('R', 'B'))
        self.assertEqual(store.read(run)['control']['claims'], before['control']['claims'])
        self.assertEqual(store.read(run)['task_states'], {'A': 'B', 'B': 'C'})
        self.finish('continuation')
        self.assertEqual(len(self.host.sent), 1)
        blocked = store.read(run)
        from evolis.run_store import RunConflictError
        with self.assertRaises(RunConflictError):
            store.unblock(run, 'A', expected_revision=blocked['revision'] - 1)
        self.assertEqual(store.unblock(run, 'A', expected_revision=blocked['revision'])['state'], 'R')
        self.assertEqual(store.read(run)['control']['claims'], before['control']['claims'])

    def test_no_progress_after_consumption_is_not_a_checkout(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.finish('origin')
        token = self.host.sent[0][0]
        self.assertIn('evolis_ask', self.hook(turn_id='continuation', user_message=token) or '')
        self.finish('continuation')
        self.assertEqual(len(self.host.sent), 2)
        self.hook(turn_id='second-idle', user_message=self.host.sent[-1][0])
        self.finish('second-idle')
        self.finish('unattributed')
        state = RunStore(self.root).read(run)
        self.assertEqual(state['task_states'], {'A': 'R', 'B': 'C'})
        self.assertEqual(state['decisions'][-1]['kind'], 'stalled_alert')
        self.assertEqual(state['decisions'][-1]['stalled_alert']['consecutive_idle_turns'], 2)
        self.assertEqual(len(self.host.sent), 2)
        self.finish('human', user_message='Continue')
        self.assertEqual(len(self.host.sent), 3)
        state = RunStore(self.root).read(run)
        self.assertEqual(state['decisions'][-2]['kind'], 'stalled_alert_cleared')
        self.assertEqual(state['decisions'][-1]['motion']['consecutive_idle_turns'], 0)

    def test_scoped_review_authorization_requires_native_recovery(self):
        scoped = patch('evolis.session_binding._review_target', return_value=(
            'https://github.com/example/demo/pull/10', 'a' * 40, 'multica-github-delivery'))
        scoped.start()
        self.addCleanup(scoped.stop)

        def normalize(questions):
            return ([dict(q, qid=f'q{i}', choices_offered=q.get('choices'), multi_select=False)
                     for i, q in enumerate(questions)], None)

        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        claimed = store.read(run)['control']['claims']['A']
        self.assertTrue(legacy_block(RunStore(self.root), run, 'A', 'blocked', {'reason': 'Explicit permission to retry the pending operation is missing.'})['accepted'])
        blocked = store.read(run)
        self.finish('generic-retry')
        self.assertEqual(store.read(run), blocked)
        self.assertEqual(self.host.sent, [])
        context = self.current_context()
        self.assertEqual(context['next'], 'clarify_blocker')
        blocker = context['blocker']
        self.assertEqual(blocker['kind'], 'approval')
        args = blocker['arguments']
        self.assertIn('request review', args['questions'][0]['question'])
        self.viewer_reply('chat-approval', 'I approve')
        self.assertEqual(store.read(run), blocked)

        def exchange(call, outcome, submitted_args, answer):
            def fire(hook, **facts):
                for callback in self.host.hooks[hook]:
                    callback(session_id=self.session, **facts)
            q = submitted_args['questions'][0]
            result = {'outcome': outcome, 'responses': [{'question': q['question'],
                      'choices_offered': q.get('choices'), 'status': 'answered', 'user_response': answer}]}
            tool = dict(tool_name='clarify', turn_id=call, tool_call_id=call, args=submitted_args)
            def dispatch():
                fire('pre_tool_call', **tool)
                fire('on_human_input_request', kind='clarify', request_id=call)
                fire('on_human_input_resolved', kind='clarify', request_id=call, outcome=outcome)
                fire('post_tool_call', **tool, status='ok', result=json.dumps(result))
            self.host.middleware['tool_execution'](tool_name='clarify', session_id=self.session,
                                                   turn_id=call, tool_call_id=call, next_call=dispatch)

        with patch.dict(sys.modules, {'tools.clarify_tool': SimpleNamespace(_normalize_questions=normalize)}):
            exchange('wrong', 'submitted', {'questions': [{'question': 'Continue something else?'}]}, 'yes')
            self.assertEqual(store.read(run), blocked)
            keep, resume = args['questions'][0]['choices']
            for index, (outcome, answer) in enumerate([('submitted', keep), ('timed_out', resume), ('submitted', 'yes')]):
                exchange(f'retry-{index}', outcome, args, answer)
                self.assertEqual(store.read(run)['task_states']['A'], 'B')
                self.assertEqual(self.current_context()['blocker']['arguments'], args)
            exchange('valid-recovery', 'submitted', args, resume)
        final = store.read(run)
        self.assertEqual(final['task_states'], {'A': 'R', 'B': 'C'})
        self.assertEqual(final['control']['claims']['A'], claimed)
        self.assertEqual(final['decisions'][-1]['kind'], 'clarify_result')
        self.assertEqual((final['decisions'][-1]['from'], final['decisions'][-1]['to']), ('B', 'R'))
        self.assertNotIn('retry_form', str(Queries(self.root).task_show(run, 'A')))
        entries = Queries(self.root).events(run, 'A')['events']
        clear = [e['decision'] for e in entries if e['kind'] == 'clarify_result']
        self.assertEqual([e['to'] for e in clear], ['B', 'B', 'B', 'R'])
        self.assertNotIn('retry_form', json.dumps(entries))

    def test_ordinary_question_cannot_be_unlocked_by_followup_form(self):
        from evolis.clarify import Clarify, question_contract, retry_form
        from evolis.session_binding import Caller, SessionBinding
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        question = 'Which fixture input should be used?'
        self.assertTrue(legacy_block(RunStore(self.root), run, 'A', 'attempt', {'external_question': question})['accepted'])
        context = self.current_context()
        self.assertEqual(context['next'], 'wait_for_human_reply')
        self.assertEqual(context['blocker'], {'kind': 'human_reply', 'question': question})
        service = SessionBinding(self.root)
        flow, caller = Clarify(service), Caller('main', 'route')
        store = service.store
        claim = store.read(run)['control']['claims']['A']
        normalized = [dict(qid='q0', question=question, choices_offered=None, multi_select=False)]
        check = question_contract(normalized)
        owner = flow.capture(caller, 'turn')
        flow.register(caller, 'turn', 'call', 'request', owner, check, retry_form(normalized))
        flow.resolved(caller, 'turn', 'call', 'request', 'submitted')
        flow.result(caller, 'turn', 'call', json.dumps({'outcome': 'submitted', 'responses': [
            dict(question=question, choices_offered=None, status='answered', user_response='fixture input')]}), check)
        self.assertEqual(store.read(run)['task_states']['A'], 'B')
        self.assertEqual(store.read(run)['control']['claims']['A'], claim)

    def test_review_prompt_pins_only_accepted_draft_head(self):
        from evolis.session_binding import blocked_form
        from evolis.github_delivery import DRAFT, REQUEST
        from evolis.multica_intake import BIND
        head, pr = 'a' * 40, 'https://github.com/example/demo/pull/10'
        issue = 'cf209aee-c957-4dbb-b29a-ae3cbcebe39b'
        snapshot = {'run_id': 'f' * 32, 'definition': {'id': 'multica-github-delivery',
                    'tasks': [{'id': 'review', 'task': {'tools': [REQUEST]}}]}, 'decisions': [
            {'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok', 'multica_binding': {'issue_id': issue}},
            {'kind': 'task_tool_finished', 'tool_name': DRAFT, 'status': 'ok', 'call_id': 'original',
             'result': {'ready': True, 'pr_url': pr, 'head_sha': head}},
            {'kind': 'checkout', 'to': 'S', 'metadata': {'call_id': 'original'}},
            {'kind': 'task_tool_finished', 'tool_name': DRAFT, 'status': 'ok', 'call_id': 'unconfirmed',
             'result': {'ready': True, 'pr_url': 'https://github.com/example/demo/pull/11', 'head_sha': 'b' * 40}},
        ]}
        form = blocked_form(snapshot, {'task_name': 'review', 'metadata': {'reason': 'Missing permission'}})
        assert form is not None
        question = form['question']
        for item in (head, pr, 'request review'):
            self.assertIn(item, question)
        for item in ('/pull/11', issue, 'Missing permission', snapshot['run_id']):
            self.assertNotIn(item, question)

    def test_attempt_evidence_prompts_checkout_without_a_next_step_hint(self):
        workflow = self.root / 'workflow/demo.yaml'
        workflow.write_text(workflow.read_text().replace(', hint: advisory-A', ''), encoding='utf-8')
        card = self.root / 'task/a.yaml'
        card.write_text(card.read_text() + 'checkout:\n  success:\n    metadata: {marker: string}\n'
                        '    evidence: {input: url}\n', encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        evidence = {'input': {'kind': 'url', 'ref': 'https://example.test/evidence'}}
        attempt = self.call('evolis_checkout', task_name='A', action='attempt', metadata={}, evidence=evidence)
        self.assertTrue(attempt['accepted'])
        self.finish('incomplete')
        self.assertEqual(len(self.host.sent), 1)
        self.assertIn('Continue this same Task', self.hook(turn_id='fill', user_message=self.host.sent[0][0]) or '')
        metadata = {'marker': 'read marker'}
        attempt = self.call('evolis_checkout', task_name='A', action='attempt', metadata=metadata, evidence=evidence)
        self.assertTrue(attempt['accepted'])
        self.assertEqual(attempt['current']['state'], 'R')
        self.finish('fill')
        self.assertEqual(len(self.host.sent), 2)
        context = self.hook(turn_id='repair', user_message=self.host.sent[1][0])
        assert context is not None
        args = json.loads(context.split('Arguments: ', 1)[1])
        self.assertEqual(args, dict(task_name='A', action='success', metadata=metadata, evidence=evidence))
        self.assertTrue(self.call('evolis_checkout', **args)['accepted'])
        self.finish('repair')
        self.assertEqual(len(self.host.sent), 3)
        self.assertEqual(RunStore(self.root).read(run)['task_states'], {'A': 'S', 'B': 'P'})

    def test_changed_file_at_same_ref_counts_only_after_committed_evidence(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        file = self.root / 'evolis' / 'evidence' / run / 'fixture.txt'
        file.parent.mkdir(parents=True)
        evidence = {'input': {'kind': 'file', 'ref': 'fixture.txt'}}
        args = dict(task_name='A', evidence=evidence, metadata={})
        file.write_bytes(b'fixture A')
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('original')
        self.assertEqual(len(self.host.sent), 1)
        original_token = self.host.sent[0][0]
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('same-bytes')
        self.assertEqual(len(self.host.sent), 1)
        file.write_bytes(b'fixture B')
        self.finish('uncommitted-file-change')
        self.assertEqual(len(self.host.sent), 1)
        result = self.call('evolis_checkout', action='attempt', **args)
        self.assertTrue(result['accepted'])
        self.assertEqual(result['receipt']['evidence_file_digests'], {'input': sha256(b'fixture B').hexdigest()})
        self.finish('committed-new-bytes')
        self.assertEqual(len(self.host.sent), 2)
        hook = self.host.hooks['pre_llm_call'][0]
        self.assertEqual(hook(session_id='main', turn_id='stale', user_message=original_token)['action'], 'block')
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('same-new-bytes-via-other-tool')
        self.assertEqual(len(self.host.sent), 2)

    def test_queued_hint_is_blocked_after_revocation(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.record()
        self.finish('original')
        store = RunStore(self.root)
        snapshot = store.read(run)
        snapshot['control']['execution_allowed'] = False
        store.commit(run, expected_revision=snapshot['revision'], task_states={},
                     decision={'kind': 'permit_revoked'}, control=snapshot['control'])
        verdict = self.host.hooks['pre_llm_call'][0](session_id='main', turn_id='queued',
                                                    user_message=self.host.sent[0][0])
        self.assertEqual(verdict['action'], 'block')
        self.assertIn('error', self.checkout('A', 'success'))
        self.finish('after-revoke')
        self.assertEqual(len(self.host.sent), 1)
        self.assertFalse(any(e['kind'] == 'delivery_consumed' for e in read_observations(store, store.read(run))))

    def test_rejected_delivery_remains_unconsumed_and_is_not_retried(self):
        self.call('evolis_run', workflow_name='demo')
        self.host.accept_delivery = False
        self.finish('original')
        self.finish('later')
        self.assertEqual(len(self.host.sent), 1)
        hook = self.host.hooks['pre_llm_call'][0]
        self.assertEqual(hook(session_id='main', turn_id='later', user_message=self.host.sent[0][0])['action'], 'block')

    def compact(self, **facts):
        for callback in self.host.hooks['post_compaction']:
            callback(session_id=self.session, **facts)

    def wire(self, request, api_mode='chat_completions', **facts):
        return self.host.middleware['llm_request'](request=request, api_mode=api_mode,
                                                   **{'session_id': self.session, 'turn_id': 'B-turn', **facts})

    def claim_b(self):
        self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        self.checkout('A', 'success')
        return self.checkout('B', 'claim')['current']

    def test_compaction_recovery_preserves_continuation_and_guards_evidence(self):
        self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        self.record()
        self.finish('original')
        self.compact()
        self.assertIn('paused', self.record()['error'])
        context = self.hook(turn_id='repair', user_message=self.host.sent[0][0])
        assert context is not None
        user = {'role': 'user', 'content': context}
        restored = self.wire({'messages': [user]}, turn_id='repair')['request']['messages']
        self.assertIn('frozen-a', restored[0]['content'])
        self.assertEqual(restored[1:], [user])
        self.assertTrue(self.call('evolis_checkout', **json.loads(context.split('Arguments: ', 1)[1]))['accepted'])
        self.finish('repair')
        self.assertEqual(len(self.host.sent), 2)

    def test_checkout_delivers_frozen_successor_and_preserves_tool_authority(self):
        self.assertEqual(self.host.sections, {'evolis.system-guide': plugin.SYSTEM_GUIDE})
        self.assertIsNone(self.hook())
        started = self.call('evolis_run', workflow_name='demo')
        before = self.current_context()
        self.assertEqual((before['guide'], before['hint'], before['revision']), ('frozen-a', 'advisory-A', 0))
        self.assertNotIn('frozen-b', self.hook())
        self.assertNotIn('workspace', before)
        self.assertIsNone(self.hook(session='mismatch'))
        self.assertIsNone(self.hook(parent_session_id='parent'))
        self.child = True
        self.assertIsNone(self.hook())
        self.child = False
        self.session = 'unrelated'
        self.assertIsNone(self.hook(session='unrelated'))
        self.session = 'main'
        (self.root / 'task/b.yaml').unlink()  # Must use the committed definition, not live YAML.
        claimed = self.checkout('A', 'claim')['current']
        self.assertEqual(claimed['guide_version'], before['guide_version'])
        self.assertNotIn('next_call', claimed)
        status = {'tool_name': 'evolis_git_status', 'tool_args': {}}
        self.assertEqual(self.call('evolis_task_tool', task_name='A', **status)['status'], '')
        result = self.checkout('A', 'success')
        self.assertTrue(result['accepted'])
        self.assertEqual(result['receipt']['task_states'], {'A': 'S', 'B': 'P'})
        successor = result['current']
        self.assertEqual((successor['task_name'], successor['guide'], successor['hint']),
                         ('B', 'frozen-b\n\nobjective-B', 'advisory-B'))
        self.assertNotEqual(successor['guide_version'], before['guide_version'])
        call = successor['next_call']
        self.assertEqual(call, {'name': 'evolis_checkout', 'arguments': {'task_name': 'B', 'action': 'claim'}})
        self.assertIn('error', self.call('evolis_task_tool', task_name='A', **status))
        self.assertIn('error', self.call('evolis_task_tool', task_name='B', **status))
        # Feed the Checkout result's call directly into the registered tool (no new Turn hook).
        claimed_b = self.call(call['name'], **call['arguments'])['current']
        after = self.current_context()
        self.assertEqual((after['task_name'], after['state'], after['guide_version']),
                         ('B', 'R', successor['guide_version']))
        self.assertEqual(claimed_b['guide_version'], successor['guide_version'])
        self.assertNotIn('frozen-a', self.hook())
        self.assertNotIn('advisory-A', self.hook())
        self.assertIn('error', self.call('evolis_task_tool', task_name='B', **status))
        self.checkout('B', 'success')
        self.assertEqual(self.current_context()['next'], 'logout')
        self.call('evolis_logout')
        self.assertIsNone(self.hook())
        self.assertEqual(RunStore(self.root).read(started['run_id'])['task_states'], {'A': 'S', 'B': 'S'})

    def test_read_error_never_reuses_previous_guide(self):
        self.call('evolis_run', workflow_name='demo')
        self.assertIn('frozen-a', self.hook())
        with patch.object(RunStore, 'list_runs', side_effect=OSError('private storage path')):
            message = self.hook()
        self.assertIn('could not confirm', message)
        self.assertNotIn('storage path', message)
        self.assertNotIn('frozen-a', message)

    def test_no_guidance_after_execution_revoked(self):
        run = self.call('evolis_run', workflow_name='demo')
        store = RunStore(self.root)
        snapshot = store.read(run['run_id'])
        snapshot['control']['execution_allowed'] = False
        store.commit(run['run_id'], expected_revision=0, task_states={}, decision={'kind': 'permit_revoked'},
                     control=snapshot['control'])
        self.assertIsNone(self.hook())
        self.assertIn('error', self.checkout('A', 'claim'))

    def test_compaction_restores_exact_committed_b_and_preserves_history(self):
        b = self.claim_b()
        (self.root / 'task/b.yaml').unlink()
        tool_msg = {'role': 'tool', 'tool_call_id': 'claim-b', 'content': 'retained tool output'}
        request = {'messages': [{'role': 'system', 'content': 'unrelated system text'}, tool_msg]}
        self.assertIsNone(self.wire(request))  # no compaction yet
        self.compact()
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertIsNone(self.wire(request, turn_id='B-turn:side_question'))
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        result = self.wire(request)
        restored = result['request']
        text = restored['messages'][0]['content']
        self.assertTrue(text.startswith('unrelated system text\n\n' + plugin.SYSTEM_GUIDE))
        view = json.loads(text.split(plugin.GUIDE_PREFIX, 1)[1])
        self.assertEqual(view, self.current_context())
        self.assertEqual((view['task_name'], view['state'], view['guide'], view['guide_version']),
                         ('B', 'R', b['guide'], b['guide_version']))
        self.assertNotIn('frozen-a', text)
        self.assertEqual(result['reason'], 'committed guide version=' + b['guide_version'])
        self.assertEqual(restored['messages'][1:], [tool_msg])
        self.assertEqual(request['messages'][0]['content'], 'unrelated system text')
        self.assertEqual(self.wire(restored)['request'], restored)  # idempotent
        self.assertEqual(self.wire(request)['request'], restored)  # fresh retry kwargs
        self.assertIn('error', self.call('evolis_task_tool', task_name='A',
                                        tool_name='evolis_git_status', tool_args={}))
        self.assertTrue(self.checkout('B', 'success')['accepted'])
        self.assertTrue(self.call('evolis_logout')['unbound'])
        self.assertIsNone(self.wire(request))

    def test_failed_recovery_pauses_side_effects_and_recovers_on_later_request(self):
        started = self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        self.compact()
        good = {'input': [], 'instructions': 'host system'}
        self.assertIsNotNone(self.wire(good, 'codex_responses'))
        before = RunStore(self.root).read(started['run_id'])['revision']
        with self.assertLogs(plugin.__name__, level='WARNING') as logs:
            with patch.object(RunStore, 'list_runs', side_effect=OSError('private path')):
                self.assertIsNone(self.wire(good, 'codex_responses'))
        self.assertNotIn('private path', str(logs.output))
        self.assertEqual(self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status',
                                   tool_args={})['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.checkout('A', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.call('evolis_list', instance='workflow_run')['runs'][0]['state'], 'R')
        self.assertEqual(RunStore(self.root).read(started['run_id'])['revision'], before)
        with self.assertLogs(plugin.__name__, level='WARNING'):
            self.assertIsNone(self.wire({'input': None}, 'codex_responses'))
        self.assertEqual(self.checkout('A', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertIn(plugin.SYSTEM_GUIDE, self.wire(good, 'codex_responses')['request']['instructions'])
        self.assertTrue(self.checkout('A', 'success')['accepted'])
        self.assertEqual(self.checkout('B', 'claim')['error'], plugin.GUIDE_PAUSED)
        self.assertIn('frozen-b', self.wire(good, 'codex_responses')['request']['instructions'])
        self.assertEqual(self.checkout('B', 'claim')['current']['state'], 'R')

    def test_compaction_is_scoped_and_never_grants_rotated_session_authority(self):
        request = {'messages': []}
        self.compact()  # unbound session
        self.assertIsNone(self.wire(request))
        self.claim_b()
        self.child = True
        self.compact()
        self.child = False
        self.assertIsNone(self.wire(request))
        self.compact()
        self.assertIsNone(self.wire(request, session_id='unrelated'))
        self.session = 'unrelated'
        self.assertIsNone(self.wire(request))
        self.session = 'rotated'
        with self.assertLogs(plugin.__name__, level='WARNING'):
            self.compact(old_session_id='main')
        self.assertIsNone(self.wire(request))
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.call('evolis_list', instance='workflow_run')['runs'], [])

    def test_block_payloads_preserve_host_cache_metadata_and_fixed_guide(self):
        self.claim_b()
        self.compact()
        for mode, source, get_blocks in (
            ('anthropic_messages', {'messages': [], 'system': [
                {'type': 'text', 'text': plugin.SYSTEM_GUIDE, 'cache_control': {'type': 'ephemeral'}}]},
             lambda request: request['system']),
            ('bedrock_converse', {'messages': [], 'system': [
                {'text': plugin.SYSTEM_GUIDE}, {'cachePoint': {'type': 'default'}}]},
             lambda request: request['system']),
            ('chat_completions', {'messages': [{'role': 'system', 'content': [
                {'type': 'text', 'text': plugin.SYSTEM_GUIDE}]}]},
             lambda request: request['messages'][0]['content']),
        ):
            with self.subTest(mode=mode):
                original = get_blocks(source)
                result = get_blocks(self.wire(source, mode)['request'])
                self.assertEqual(result[:-1], original)
                self.assertIn('frozen-b', result[-1]['text'])
                self.assertNotIn(plugin.SYSTEM_GUIDE, result[-1]['text'])
