"""Run with the selected wheel installed, outside any production Profile."""

import argparse
import gc
import hashlib
import json
import platform
import statistics
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train import queue
from evolis.workflows.merge_train.fleet import Fleet, FleetState
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode, plan_queue


def graph(shape, size):
    ids = tuple(map(str, range(size)))
    for i, key in enumerate(ids):
        parents = ()
        if shape == 'chain' and i:
            parents = (ids[i - 1],)
        if shape == 'dense' or (shape == 'fan' and i == size - 1):
            parents = ids[:i]
        yield RunNode(key, None, parents, placeholder=True)


def car(i):
    ref = f'2026120900000{i}-abc'
    return RunNode(str(i), Car('release-' + ref, str(i) * 40, fixed_tag='0.3.66.' + ref.replace('-', '.')),
                   status='completed')


def cases():
    a, b, c = map(car, (1, 2, 3))
    return {'empty': (), 'chain': tuple(graph('chain', 10000)), 'fan': tuple(graph('fan', 1250)),
            'missing': (replace(a, after=('0',)),), 'duplicate_edge': (a, replace(b, after=('1', '1'))),
            'duplicate_id': (a, a), 'cycle': (replace(a, after=('2',)), replace(b, after=('1',))),
            'consumed': (replace(a, status='landed'), replace(a, run_id='4')),
            'no_pack': (a, replace(b, no_pack=True), c), 'batch': (a, b, c)}


def seed(fleet, nodes):
    payload = json.dumps(asdict(FleetState(nodes)))
    fleet.storage.write(0, payload, 'fixture')


def observe(nodes):
    with TemporaryDirectory() as directory:
        db = Database.for_profile(directory)
        fleet = Fleet(QueueStorage(db, 'develop'))
        seed(fleet, nodes)
        result: dict = {}
        try:
            before = fleet.read()
            if before.plan != plan_queue(nodes):
                raise RuntimeError('Plan changed on readback')
            receipt = fleet.set_pause(before.revision, paused=True, reason='benchmark')
            if receipt != fleet.read():
                raise RuntimeError('Pause receipt changed on readback')
            result = {'plan': asdict(before.plan), 'receipt': asdict(receipt)}
        except ValueError as exc:
            result = {'error': [type(exc).__name__, str(exc)]}
        with db.connect() as conn:
            result['audit'] = conn.execute(
                'SELECT event_type, actor, details_json FROM audit_events ORDER BY rowid'
            ).fetchall()
        return result


def median(fn):
    fn()
    samples = []
    for _ in range(11):
        gc.collect()
        start = time.process_time_ns()
        fn()
        samples.append((time.process_time_ns() - start) / 1e6)
    return statistics.median(samples)


def round_trip(root, fleet):
    return train_worker._job(root, fleet, train_worker._refresh(root, fleet))


def measure(shape, size):
    nodes = tuple(graph(shape, size))
    with TemporaryDirectory() as directory:
        root = Path(directory)
        fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
        seed(fleet, nodes)
        return {'shape': shape, 'V': size, 'E': sum(len(n.after) for n in nodes),
                'index_ms': median(lambda: queue._index(nodes, 'develop')),
                'plan_ms': median(lambda: plan_queue(nodes)), 'round_ms': median(lambda: round_trip(root, fleet))}


def timing():
    rows = []
    for shape in ('empty_edges', 'chain', 'fan', 'dense'):
        previous = None
        for size in ((125, 250, 500, 1000) if shape == 'dense' else (1250, 2500, 5000, 10000)):
            row = measure(shape, size)
            if previous:
                for key in ('index_ms', 'plan_ms', 'round_ms'):
                    row[key + '_ratio'] = row[key] / previous[key]
            previous = row
            rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['compare', 'timing'])
    parser.add_argument('--snapshot', type=Path)
    args = parser.parse_args()
    result: dict = {}
    if args.mode == 'timing':
        result = {'python': platform.python_version(), 'cpu': timing()}
    else:
        result = {name: observe(nodes) for name, nodes in cases().items()}
        if args.snapshot:
            data = json.loads(args.snapshot.read_bytes())
            row = next(r[1:] for r in data['queue'] if r[0] == 'develop')
            inbox = next((json.loads(r[2]) for r in data['records'] if r[0] == 'train-admission:develop'), {})
            view = Fleet(QueueStorage(Database(':memory:'), 'develop')).decode(row, inbox)
            result['snapshot'] = hashlib.sha256(json.dumps(asdict(view), sort_keys=True).encode()).hexdigest()
    sys.stdout.write(json.dumps(result, sort_keys=True) + '\n')


if __name__ == '__main__':
    main()
