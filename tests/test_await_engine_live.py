"""Opt-in read-only provider acceptance; no test discovery contacts live services."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep, time

from evolis.connectors.github.ci_observer import KIND as GITHUB
from evolis.connectors.github.ci_observer import GitHubCIObserver
from evolis.connectors.multica.runtime_observer import KIND as MULTICA
from evolis.connectors.multica.runtime_observer import MulticaRuntimeObserver
from evolis.core.await_engine import AwaitEngine, AwaitSpec, AwaitStore, register_await_observers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-root', type=Path, required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--pr-number', required=True)
    parser.add_argument('--head-sha', required=True)
    parser.add_argument('--workflow-run', required=True)
    parser.add_argument('--runtime-id', required=True)
    args = parser.parse_args()
    # stdin is the active Run projection from the installed CLI, not a copied credential/configuration.
    import sys

    run = json.load(sys.stdin)
    bound = run['multica_issue']
    assert bound['repository'] == args.repository
    observers = {}
    register_await_observers(observers, {GITHUB: GitHubCIObserver(), MULTICA: MulticaRuntimeObserver.for_profile(
        args.profile_root, bound)})
    specs = (
        AwaitSpec('github-live', GITHUB, {'repository': args.repository, 'pr_number': args.pr_number,
                  'head_sha': args.head_sha, 'run_id': args.workflow_run}, 90),
        AwaitSpec('multica-live', MULTICA, {'runtime_id': args.runtime_id, 'issue_id': bound['issue_id']}, 30),
    )
    # No native Run/Session changes. Only the isolated journal is written.
    with TemporaryDirectory() as scratch:
        store = AwaitStore(Path(scratch) / 'awaits.sqlite3')
        engine = AwaitEngine(store, observers)
        outcomes = []
        for spec in specs:
            state = engine.trigger(spec)
            while state.readback is None:
                sleep(max(0, state.due_at - time()))
                state = engine.poll(spec.await_id)
            outcomes.append(state.readback.outcome)
        reread = AwaitStore(store.path)
        wakes = {wake.await_id: wake for wake in reread.pending_wakes()}
        assert set(wakes) == {spec.await_id for spec in specs}
        for spec in specs:
            assert reread.read(spec.await_id).readback == wakes[spec.await_id].readback
        sys.stdout.write(json.dumps({'delivery_run': run['run_id'], 'connection': bound['connection'],
                                    'targets': {spec.await_id: spec.target for spec in specs},
                                    'wakes': [asdict(wake) for wake in wakes.values()]}, sort_keys=True) + '\n')
    return 0 if outcomes == ['passed', 'passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())