"""Local development-node start journal. No sender, authority or delivery binding."""

import re
from dataclasses import asdict

from evolis.core.workflow import read_workflow_definition
from evolis.storage.train_queue import QueueChanged

from .graph import HEAT, digest

__all__ = ['StartJournal']


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('Invalid start identifier')
    return value


def _pin(board, request):
    rows = {row['node_id']: row for row in board.rows}
    row = rows.get(request['node_id'])
    if (board.view['revision'] != request['expected_revision'] or not row
            or row['generation'] != request['generation'] or row['workflow_id'] != HEAT
            or 'bind' not in row['eligibility']['actions']):
        raise QueueChanged('start_not_eligible')
    definition = read_workflow_definition(board.root, HEAT)
    if row['definition_digest'] != digest(asdict(definition)):
        raise QueueChanged('start_definition_changed')
    parents = []
    for key in row['after']:
        parent = rows[key]
        if parent['lifecycle'] != 'landed' or not parent['landing_receipt']:
            raise QueueChanged('start_missing_predecessor')
        parents.append([key, parent['generation'], parent['landing_receipt']])
    return {'target': board.view['target'], 'workflow_id': HEAT, 'project_id': row['project_id'],
            'issue_id': row['issue_id'], 'definition_digest': row['definition_digest'], 'parents': parents}


class StartJournal:
    """One Profile, develop only. Actor is attribution, never permission to launch."""

    def __init__(self, board):
        self.board = board
        self.storage = board.storage

    def lookup(self, operation_id: str) -> dict:
        row = self.storage.read(identity='train-start:' + _identifier(operation_id))
        if not row:
            raise FileNotFoundError('Unknown start operation')
        return row['entry']

    def reserve(self, node_id: str, generation: int, expected_revision: int, *, actor: str, key: str) -> dict:
        if type(generation) is not int or generation < 1 or type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('Invalid start revision')
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError('Missing start actor')
        operation = digest(['start', actor, _identifier(key)])[:32]
        request = dict(node_id=_identifier(node_id), generation=generation, expected_revision=expected_revision,
                       actor_digest=digest(actor), operation_id=operation)
        try:
            previous = self.lookup(operation)
        except FileNotFoundError:
            pin = _pin(self.board, request)
            entry = dict(request=request, pin=pin, scope_digest=digest([request, pin]), phase='reserved',
                         cancel_requested=False, observation=None)
            return self.storage.record_start(entry, previous=None)
        if previous['request'] != request:
            raise QueueChanged('start_key_conflict')
        return previous

    def mark_unknown(self, operation_id: str) -> dict:
        """Fence uncertain work before any possible side effect. Never a send grant."""
        saved = self.lookup(operation_id)
        if saved['phase'] != 'reserved' or _pin(self.board, saved['request']) != saved['pin']:
            raise QueueChanged('start_not_reserved')
        return self.storage.record_start(dict(saved, phase='unknown'), previous=saved)

    def cancel(self, operation_id: str) -> dict:
        saved = self.lookup(operation_id)
        if saved['cancel_requested']:
            return saved
        phase = 'cancelled' if saved['phase'] == 'reserved' else saved['phase']
        return self.storage.record_start(dict(saved, phase=phase, cancel_requested=True), previous=saved)

    def observe(self, operation_id: str, *, scope_digest: str, run_id: str, binding_id: str) -> dict:
        """Correlate a report, not a trusted host receipt. Never mark running or clear cancellation."""
        saved = self.lookup(operation_id)
        if scope_digest != saved['scope_digest']:
            raise QueueChanged('start_scope_changed')
        observed = dict(run_id=_identifier(run_id), binding_id=_identifier(binding_id))
        if saved['observation'] == observed:
            return saved
        if saved['phase'] != 'unknown':
            raise QueueChanged('start_observation_conflict')
        return self.storage.record_start(dict(saved, phase='reported', observation=observed), previous=saved)
