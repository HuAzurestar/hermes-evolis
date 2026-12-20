"""Exercise real Ruff on inert SQL source, never evaluate the negative fixture."""

import shlex
import shutil
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from ruamel.yaml import YAML
from scripts import quality_guard as guard

__all__: list[str] = []

_OLD = 'src/evolis/storage/query.py'
_NEW = 'src/evolis/train/store.py'
_GOOD = 'def read(conn, value):\n    return conn.execute("SELECT id FROM sample WHERE id = ?", (value,))\n'
_BAD = 'def read(column):\n    return f"SELECT {column} FROM sample"  # noqa: S608\n'


def _commands():
    yaml = YAML(typ='safe')
    config = yaml.load(guard.ROOT / '.pre-commit-config.yaml')
    hook, = [h for repo in config['repos'] for h in repo['hooks'] if h['id'] == 'evolis-storage-sql']
    if not hook['always_run'] or hook['pass_filenames']:
        raise ValueError('SQL check must cover both roots on every commit')
    commands = {'hook': hook['entry']}
    for workflow in ('release-ci', 'pack-ci'):
        spec = yaml.load(guard.ROOT / f'.github/workflows/{workflow}.yml')
        steps = spec['jobs']['integration']['steps']
        command, = [step['run'] for step in steps if 'S608' in step.get('run', '')]
        commands[workflow] = command
    return commands


@skipUnless(find_spec('ruff'), 'requires the quality extra')
class SqlGuardTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        for name in (_OLD, _NEW):
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.write_text(_GOOD, encoding='utf-8')
        for name in guard.BASELINES.values():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.touch()

    def equal(self, actual, expected):
        if actual != expected:
            self.fail(f'{actual!r} != {expected!r}')

    def test_configured_commands_scan_both_paths_even_with_noqa(self):
        for origin, command in _commands().items():
            prefix = ['python', '-m', 'ruff', 'check', '--select', 'S608', '--ignore-noqa']
            argv = shlex.split(command)
            self.equal(argv, [*prefix, 'src/evolis/storage', _NEW])
            args = [*argv[3:], '--output-format', 'json']
            self.equal(guard.collect(self.root, 'ruff', args), [])
            for name in (_OLD, _NEW):
                with self.subTest(origin=origin, name=name):
                    (self.root / name).write_text(_BAD, encoding='utf-8')
                    finding, = guard.collect(self.root, 'ruff', args)
                    self.equal(finding.key[:2], (name, 'S608'))
                    (self.root / name).write_text(_GOOD, encoding='utf-8')

    def check_prune(self):
        # The retirement check needs both tools. Only Pyright is outside this SQL fixture.
        collect = guard.collect

        def fixture(root, tool, args):
            return [] if tool == 'pyright' else collect(root, tool, args)

        with patch.object(guard, 'collect', side_effect=fixture), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return guard.check(self.root, None, prune=True)

    def test_prune_and_forged_exact_allowance_cannot_absorb_sql(self):
        baseline = self.root / guard.BASELINES['ruff']
        for name in (_OLD, _NEW):
            with self.subTest(name=name):
                self.equal(self.check_prune(), 0)
                (self.root / name).write_text(_BAD, encoding='utf-8')
                finding, = guard.collect(self.root, 'ruff', guard.commands()['ruff'])
                self.equal(finding.key[:2], (name, 'S608'))
                self.equal(self.check_prune(), 1)
                self.equal(baseline.read_bytes(), b'')
                baseline.write_text(guard.render_baseline(Counter([finding.key])), encoding='utf-8')
                try:
                    self.check_prune()
                except guard.GuardError as exc:
                    if 'non-baselinable' not in str(exc):
                        raise
                else:
                    self.fail('Forged SQL baseline accepted')
                baseline.write_bytes(b'')
                (self.root / name).write_text(_GOOD, encoding='utf-8')
