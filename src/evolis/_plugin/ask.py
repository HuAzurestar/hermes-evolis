"""Host-bound Evolis interaction dispatch. Only the kernel creates approvals."""
import json
from uuid import uuid4

from .live_wait import LiveWaitBridge, foreground, tag

if __package__ == 'evolis._plugin':
    from evolis.core.interaction import require_fresh_question
    from ..run_store import RunConflictError
    from ..interaction import begin_interaction, normalize_spec, resolve_interaction
    from ..continuation import pending_clarify_wake
    from ..run_events import read_observations
    from ..session_binding import require_execution
else:
    from .run_store import RunConflictError
    from .interaction import begin_interaction, normalize_spec, require_fresh_question, resolve_interaction
    from .continuation import pending_clarify_wake
    from .run_events import read_observations
    from .session_binding import require_execution


TEXT = {'type': 'string'}
FLAG = {'type': 'boolean'}


def fields(mandatory, **properties):
    return {'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': {'type': 'object', 'properties': properties,
            'required': mandatory, 'additionalProperties': False}}


PROPERTIES = dict(task_name=TEXT, reason={**TEXT, 'maxLength': 512}, mode={**TEXT, 'enum': ['question', 'env_secret']},
                  questions=fields(['question', 'kind'], question=TEXT,
                                   kind={**TEXT, 'enum': ['single_select', 'multi_select', 'text_input']},
                                   choices={'type': 'array', 'maxItems': 4, 'items': TEXT}, allow_other=FLAG,
                                   placeholder=TEXT, multiline=FLAG, required=FLAG),
                  env_vars=fields(['name'], name=TEXT, label=TEXT, description=TEXT, secret=FLAG,
                                  scope={**TEXT, 'enum': ['run', 'profile']}, required=FLAG))


class Ask:
    def __init__(self, service, caller, ids, args, *, owner=None):
        self.service, self.caller, self.ids, self.args = service, caller, ids, args
        snapshot = service.bound_run(caller)
        self.run = snapshot['run_id']
        self.revision = snapshot['revision']
        task = args['task_name']
        self.claim = snapshot['control']['claims'].get(task, {}).get('claim_id')
        if owner is not None and (owner[0], owner[1], owner[4]) != (self.run, task, self.claim):
            raise ValueError('Claim changed before native presentation.')
        if not self.claim or not ids.get('turn_id') or not ids.get('call_id'):
            raise ValueError('A current claim and host call identity are required.')
        require_execution(snapshot, caller, task_id=task, claim_id=self.claim)
        self.surface = foreground(caller)
        self.marker = '[Evolis ' + uuid4().hex + ']'
        self.bridge = LiveWaitBridge(self.surface, self.winner, self.marker)
        self.wait = None
        self.native_block = self._preflight(snapshot) if owner is not None else None

    def _preflight(self, snapshot):
        control = snapshot['control']
        spec = normalize_spec(self.args['reason'], self.args['mode'], self.args['questions'])
        try:
            require_fresh_question(snapshot['definition']['id'], snapshot['decisions'], dict(
                task_name=self.args['task_name'], claim_id=self.claim, binding_id=control['binding']['binding_id'],
                stop_revision=control.get('stop_revision'), interaction_spec=spec))
        except RunConflictError as exc:
            return str(exc)
        return None if self.surface else self.marker + ' deferred to Dashboard.'

    def begin_native(self):
        # A preflight is not a reservation. Never accept a reply without a committed wait.
        try:
            self.begin()
        except RunConflictError as exc:
            return {'error': str(exc)}
        if self.surface:
            self.bridge.start()
        return None

    def begin(self):
        snapshot = begin_interaction(self.service.store, self.run, expected_revision=self.revision,
                                     claim_id=self.claim, **self.ids, **self.args)
        self.wait = snapshot['decisions'][-1]
        self.revision = snapshot['revision']

    def winner(self, snapshot=None):
        snapshot = snapshot or self.service.store.read(self.run)
        return next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'interaction_result'
                     and d['claim_id'] == self.claim and d['interaction_id'] == self.wait['interaction_id']), None)

    def receipt(self, *, retry=True):
        snapshot = self.service.bound_run(self.caller)
        if snapshot['run_id'] != self.run or snapshot['control']['binding']['binding_id'] != self.wait['binding_id']:
            raise ValueError('Interaction binding changed.')
        if result := self.winner(snapshot):
            if result['source'] == 'evolis_dashboard':
                offer = pending_clarify_wake(snapshot, read_observations(self.service.store, snapshot))
                if offer and offer['origin_turn_id'] == self.ids['turn_id'] and snapshot['decisions'][
                        snapshot['decisions'].index(offer) - 1] == result:
                    try:
                        self.service.store.commit(self.run, expected_revision=snapshot['revision'], task_states={},
                                                  decision=dict(kind='interaction_wake', status='superseded_in_place',
                                                                task_name=self.wait['task_name'], claim_id=self.claim,
                                                                interaction_id=self.wait['interaction_id'], delivery_id=offer['delivery_id']))
                    except RunConflictError:
                        # A dispatch reservation may race the takeover. Re-read the
                        # exact offer; never re-submit the answer after a conflict.
                        if retry:
                            return self.receipt(retry=False)
                        raise
            return result['interaction_result']
        return {'outcome': 'deferred_to_dashboard', 'interaction_id': self.wait['interaction_id']}

    def finish(self, answers=None):
        if answers is not None:
            try:
                resolve_interaction(self.service.store, self.run, expected_revision=self.revision,
                                    interaction_id=self.wait['interaction_id'], claim_id=self.claim, source='hermes', answers=answers)
            except ValueError:
                pass  # Invalid input/late click: never use it as a successful reply.
        return self.receipt()

    def native_form(self):
        spec = (self.wait['interaction_spec'] if self.wait else
                normalize_spec(self.args['reason'], self.args['mode'], self.args.get('questions')))
        return [dict(question=tag(self.marker, i) + q['question'],
                     **({'choices': q['choices']} if q.get('choices') else {}),
                     **({'multi_select': True} if q['kind'] == 'multi_select' else {}))
                for i, q in enumerate(spec['questions'])]

    def native_answers(self, result):
        try:
            payload = json.loads(result)
            if payload.get('outcome') != 'submitted':
                return None
            rows, form = payload['responses'], self.native_form()
            if len(rows) != len(form):
                return None
            answers = []
            for q, row in zip(form, rows):
                if row['question'] != q['question'] or row['choices_offered'] != q.get('choices'):
                    return None
                if row['status'] == 'answered':
                    answers.append(row['user_response'])
                elif row['status'] == 'skipped':
                    answers.append([] if q.get('multi_select') else '')
                else:
                    return None
            return answers
        except (TypeError, ValueError, KeyError, AttributeError):
            return None

    def run_tool(self):
        self.begin()
        spec = self.wait['interaction_spec']
        if not self.surface or (spec['mode'] == 'env_secret' and (not self.surface.peer or any(
                row['scope'] == 'profile' for row in spec['env_vars']))):
            return self.receipt()  # No thread, no timeout, no chat/IM fallback for secrets.
        self.bridge.start()
        try:
            if spec['mode'] == 'question':
                from tools.clarify_tool import clarify_tool
                return self.finish(self.native_answers(clarify_tool(self.native_form(), self.surface.callback)))
            values = {}
            try:
                for field in spec['env_vars']:
                    if self.winner():
                        break
                    value = self.surface.secret(field, self.marker)
                    if not value and field['required']:
                        return self.receipt()
                    if value:
                        values[field['name']] = value
                return self.finish(values)
            except Exception:
                # Never propagate exception text from a credential consumer.
                return self.receipt()
            finally:
                values.clear()
        finally:
            self.bridge.close()
