"""Offline evidence only. Reports are observations, never retries or writer grants."""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from train_rehearsal_fixture import v3_database

from evolis.storage.database import Database
from evolis.storage.state import save_run
from evolis.train.graph import digest
from evolis.train.migration import reconcile_snapshot
from evolis.train.store import preview_migration
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import ExternalLanding, RunNode

__all__: list[str] = []

_MERGE = 'd' * 40
_OWNER = 'e' * 32


def _car(n):
    return Car(f'release-20261209000000-{n:03x}', f'{n:040x}', fixed_tag=f'0.3.29.20261209000000.{n:03x}')


def _delivery(n):
    car = _car(n)
    return {'run_id': f'{n:032x}', 'head': car.head, 'tag': car.fixed_tag}


def _landing(source):
    return {'delivery': source, 'landing_sha': _MERGE, 'promotion_run_id': _OWNER}


def _landed(n):
    return RunNode(f'{n:032x}', _car(n), status='landed', landing_sha=_MERGE, promotion_run_id=_OWNER)


class ReceiptTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.copy = self.root / 'standalone.db'
        self.sources = [_delivery(1), _delivery(2)]
        self.intent = dict(operation_id='write:1', kind='merge', members=self.sources, attempt=1,
                           head_sha='b' * 40, base_sha='a' * 40)

    def fixture(self, *nodes, records=()) -> dict:
        database = v3_database(self.root)
        with database.connect() as conn, closing(sqlite3.connect(self.copy)) as dest:
            payload = json.dumps({'nodes': [asdict(n) for n in nodes]})
            conn.execute('INSERT INTO train_queue VALUES (?, ?, ?)', ('develop', 1, payload))
            for row in records:
                if not save_run(conn, row):
                    self.fail('Invalid fixture')
            conn.backup(dest)
            dest.execute('PRAGMA journal_mode = DELETE')
        self.sha = hashlib.sha256(self.copy.read_bytes()).hexdigest()
        self.manifest = preview_migration(self.copy, snapshot_sha256=self.sha, target='develop')['manifest_digest']
        return dict(repository='HuAzurestar/hermes-evolis', target='develop', manifest_digest=self.manifest,
                    deliveries=self.sources, landings=[_landing(s) for s in self.sources],
                    intents=[self.intent], outcomes=[self.outcome(self.intent)])

    def outcome(self, intent):
        return dict(operation_id=intent['operation_id'], intent_digest=digest([self.manifest, intent]),
                    status='confirmed', result_sha=_MERGE)

    def compare(self, evidence):
        before = deepcopy(evidence)
        directory = sorted(self.root.iterdir())
        with patch.object(Database, 'connect', side_effect=AssertionError('writer reached')):
            result = reconcile_snapshot(self.copy, snapshot_sha256=self.sha, target='develop', evidence=evidence)
        if (evidence != before or directory != sorted(self.root.iterdir())
                or hashlib.sha256(self.copy.read_bytes()).hexdigest() != self.sha):
            self.fail('Input mutated')
        if result['cutover_allowed'] or result['replay_allowed'] or any(w['replay_allowed'] for w in result['writes']):
            self.fail('Evidence authorized an action')
        if result['report_digest'] != digest({k: v for k, v in result.items() if k != 'report_digest'}):
            self.fail('Unstable digest')
        return result

    def blocked(self, evidence, reason):
        report = self.compare(evidence)
        if reason not in report['blockers']:
            self.fail(f'Missing {reason}: {report}')

    def test_matched_pack_and_exact_repeats_are_one_observation(self):
        evidence = self.fixture(_landed(1), _landed(2))
        report = self.compare(evidence)
        if report['blockers'] or len(report['writes']) != 1 or len(report['matched_history']) != len(self.sources):
            self.fail(report)
        for name in ('intents', 'outcomes', 'deliveries', 'landings'):
            evidence[name] = list(reversed(evidence[name])) + evidence[name]
        if self.compare(evidence) != report:
            self.fail('Duplicates or receipt order changed the comparison')

    def test_history_conflicts_do_not_depend_on_last_row(self):
        evidence = self.fixture(_landed(1), _landed(2))
        for name, change, reason in [
            ('deliveries', {'head': 'f' * 40}, 'conflicting_delivery'),
            ('landings', {'landing_sha': 'f' * 40}, 'conflicting_landing'),
            ('intents', {'attempt': 2}, 'conflicting_intent'),
            ('outcomes', {'status': 'unknown'}, 'conflicting_outcome'),
        ]:
            with self.subTest(name=name):
                rows = [*evidence[name], evidence[name][0] | change]
                self.blocked(evidence | {name: rows}, reason)
                if self.compare(evidence | {name: rows}) != self.compare(evidence | {name: rows[::-1]}):
                    self.fail('Last receipt wins')

    def test_partial_history_and_disputed_pins(self):
        data = self.fixture(_landed(1), _landed(2))
        self.blocked(data | {'landings': []}, 'missing_landing')
        self.blocked(data | {'deliveries': []}, 'missing_delivery')
        self.blocked(data | {'landings': data['landings'][:1]}, 'merge_unreconciled')
        self.blocked(data | {'deliveries': self.sources + [_delivery(3)]}, 'unaccounted_delivery')
        moved = self.sources[0] | {'tag': 'moved'}
        self.blocked(data | {'deliveries': [moved]}, 'delivery_mismatch')
        self.blocked(data | {'landings': [_landing(moved)]}, 'unmatched_landing')
        self.blocked(data | {'landings': [_landing(self.sources[0]) | {'promotion_run_id': 'other'}]},
                     'landing_mismatch')
        self.blocked(data | {'deliveries': self.sources + [_delivery(3) | {'tag': self.sources[0]['tag']}]},
                     'conflicting_tag')

    def test_historical_alias_and_rollback_never_restore_the_same_pin(self):
        data = self.fixture(RunNode('alias', _car(1), status='completed'))
        alias = self.sources[0] | {'run_id': 'alias'}
        data['deliveries'] = [*self.sources, alias]
        self.blocked(data, 'consumed_source')
        data['landings'].append(_landing(alias) | {'landing_sha': '9' * 40})
        self.blocked(data, 'conflicting_consumption')
        revert = self.intent | {'kind': 'revert', 'operation_id': 'rollback:1'}
        data['intents'].append(revert)
        data['outcomes'].append(self.outcome(revert) | {'result_sha': revert['head_sha']})
        self.blocked(data, 'consumed_source')

    def test_deferred_source_and_unknown_dispatch_stay_fenced(self):
        key = self.sources[0]['run_id']
        pending = RunNode(key, None)
        records = [{'run_id': 'train-admission:develop', 'revision': 1,
                    'cars': {key: asdict(RunNode(key, _car(1), status='completed'))}},
                   {'run_id': 'train-dispatch:develop', 'revision': 1, 'target': 'develop', 'phase': 'unknown'}]
        report = self.compare(self.fixture(pending, records=records))
        if not {'consumed_source', 'dispatch_unresolved', 'deferred_admission'} <= set(report['blockers']):
            self.fail(report)

    def test_external_landing_is_compared_not_inferred(self):
        proof = ExternalLanding('a' * 40, _MERGE, 'squash', 'f' * 64, 1, _OWNER)
        data = self.fixture(RunNode(self.sources[0]['run_id'], _car(1), status='landed', external_landing=proof))
        if self.compare(data)['blockers']:
            self.fail('Exact external landing rejected')
        data['landings'][0]['landing_sha'] = '0' * 40
        self.blocked(data, 'landing_mismatch')

    def test_missing_or_uncertain_outcome_never_means_retry(self):
        data = self.fixture(_landed(1), _landed(2))
        result = data['outcomes'][0]
        self.blocked(data | {'outcomes': []}, 'missing_outcome')
        self.blocked(data | {'intents': []}, 'orphan_outcome')
        for change, reason in [({'status': 'unknown'}, 'write_unresolved'),
                               ({'status': 'not_written', 'result_sha': None}, 'write_conflict'),
                               ({'result_sha': None}, 'missing_write_result'),
                               ({'result_sha': '9' * 40}, 'merge_unreconciled')]:
            self.blocked(data | {'outcomes': [result | change]}, reason)

    def test_competing_operations_and_split_ownership_are_not_one_confirmed_merge(self):
        data = self.fixture(_landed(1), _landed(2))
        second = self.intent | {'operation_id': 'write:2', 'attempt': 2}
        self.blocked(data | {'intents': [self.intent, second],
                             'outcomes': [self.outcome(second), self.outcome(self.intent)]}, 'overlapping_write')
        data['landings'][1]['promotion_run_id'] = 'other'
        self.blocked(data, 'ambiguous_merge_owner')

    def test_write_scope_includes_attempt_kind_and_order(self):
        data = self.fixture(_landed(1), _landed(2))
        for change in [{'attempt': 2}, {'kind': 'ready'}, {'base_sha': '3' * 40}, {'head_sha': 'f' * 40},
                       {'members': self.sources[::-1]}]:
            self.blocked(data | {'intents': [self.intent | change]}, 'write_identity_mismatch')
        self.blocked(data | {'intents': [self.intent | {'members': self.sources * 2}]}, 'duplicate_member')
        self.blocked(data | {'intents': [self.intent | {'members': [_delivery(3)]}]}, 'write_source_mismatch')

    def test_non_merge_evidence_does_not_substitute_for_landing(self):
        data = self.fixture(_landed(1), _landed(2))
        for kind in ('publish', 'draft', 'ready', 'tag', 'revert'):
            intent = self.intent | {'kind': kind}
            row = self.outcome(intent)
            case = data | {'intents': [intent]}
            self.blocked(case | {'outcomes': [row]}, 'write_result_mismatch')
            self.blocked(case | {'outcomes': [row | {'status': 'not_written', 'result_sha': None}]},
                         'not_written_review')
            self.blocked(case | {'outcomes': [row | {'result_sha': intent['head_sha']}], 'landings': []},
                         'missing_landing')

    def test_reject_foreign_manifest_unknown_fields_and_bad_types(self):
        data = self.fixture(_landed(1), _landed(2))
        for change in [{'manifest_digest': '0' * 64}, {'target': 'main'}, {'repository': 'fixture/other'},
                       {'intents': [self.intent | {'attempt': True}]}, {'approval': 'forbidden'},
                       {'outcomes': None}, {'intents': [self.intent | {'members': []}]}]:
            try:
                self.compare(data | change)
            except ValueError:
                continue
            self.fail('Scope or shape mismatch was accepted')
