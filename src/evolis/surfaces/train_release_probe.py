"""Isolated installed-package smoke for a fixed train release."""

import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.adapters.hermes.lifecycle import Installation, lifecycle
from evolis.core.checkout import Checkout
from evolis.core.run_store import RunStore
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.cli.doctor_checks import report

__all__ = ['probe']

_WORKFLOW = '''schema: evolis.workflow/v1
id: train-release-smoke
tasks:
  - {id: smoke, uses: train-release-smoke, rely: []}
'''
_TASK = '''title: Fixed tag smoke
guide: One local deterministic step.
tools: []
acceptance: []
'''


def _minimal_run(profile: Path) -> str:
    (profile / 'task').mkdir(exist_ok=True)
    (profile / 'workflow' / 'train-release-smoke.yaml').write_text(_WORKFLOW, encoding='utf-8')
    (profile / 'task' / 'train-release-smoke.yaml').write_text(_TASK, encoding='utf-8')
    binding = SessionBinding(profile)
    caller = Caller('train-smoke', 'train-smoke')
    opened = binding.run(caller, {'workflow_name': 'train-release-smoke'}, CapabilityRegistry({}, {}))
    run_id = opened['run_id']
    checkout = Checkout(binding, {})
    for operation in ('claim', 'success'):
        if not checkout.submit(caller, 'smoke', operation)['accepted']:
            raise RuntimeError('Installed package rejected the minimal train Run transition')
    readback = RunStore(profile).read(run_id)
    if readback['task_states'] != {'smoke': 'S'}:
        raise RuntimeError('The installed package did not finish its minimal train Run')
    return run_id


def probe(expected: str) -> None:
    if version('hermes-evolis') != expected:
        raise RuntimeError('Installed package is not the fixed train version')
    with TemporaryDirectory(prefix='train-release-') as directory:
        target = Installation(Path(directory), Path(sys.executable), running_version=expected)
        target.home.mkdir(parents=True)
        target.mark_profile()
        target.config.write_text('{}\n', encoding='utf-8')
        if lifecycle('install', target) or lifecycle('doctor', target):
            raise RuntimeError('Disposable Profile did not pass the installed doctor checks')
        report(target.home, target.name)
        run_id = _minimal_run(target.home)
        sys.stdout.write(f'fixed_tag={expected} doctor=passed minimal_run={run_id} state=S\n')


if __name__ == '__main__':
    probe(sys.argv[1])
