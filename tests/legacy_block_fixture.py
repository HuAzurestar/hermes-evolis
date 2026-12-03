"""Replay a pre-interaction checkout receipt without authorizing new free blocks."""


from evolis.clarify import Clarify
from evolis.run_store import _publish
from evolis.trajectory_business import record_revision


def seed_historical(store, run, *, expected_revision, decision, task_states):
    # Simulate loading a file published by the old binary, not a new transition.
    snap = store.read(run)
    assert snap['revision'] == expected_revision
    snap['revision'] += 1
    snap['decisions'].append(decision)
    snap['task_states'].update(task_states)
    _publish(store._path(run), snap)
    record_revision(store._profile, snap, decision)
    return snap


class HistoricalClarify(Clarify):
    def _commit(self, snapshot, decision, states):
        if decision.get('from') == 'R' and decision.get('to') == 'B':
            return seed_historical(self.store, snapshot['run_id'], expected_revision=snapshot['revision'],
                                   decision=decision, task_states=states)
        return super()._commit(snapshot, decision, states)


def legacy_block(store, run, task, action, metadata, *, call_id=None, turn_id=None):
    snapshot = store.read(run)
    assert snapshot['task_states'][task] == 'R'
    claim = snapshot['control']['claims'][task]
    row = dict(kind='checkout', action=action, task_name=task, metadata=metadata, evidence={}, missing=[],
               task_states={task: 'B'}, call_id=call_id, turn_id=turn_id, **claim, **{'from': 'R', 'to': 'B'})
    if 'external_question' in metadata:
        row['external_question'] = metadata['external_question']
    seed_historical(store, run, expected_revision=snapshot['revision'], decision=row, task_states={task: 'B'})
    return {'accepted': True, 'receipt': row, 'current': {'state': 'B'}}
