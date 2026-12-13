"""Run the exact assembled tree through an isolated installed-package test gate."""

import asyncio
import json
import os
import re
import shutil
import signal
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from ...core.config.environment import selected_environment  # noqa: TID252 - relocatable Hermes payload
from ...ports import (  # noqa: TID252 - relocatable Hermes payload
    PRIMARY_REPO_KEY,
    NodeContext,
    NodeDefinition,
    NodeResult,
    VcsPort,
)

__all__ = ['LocalPackGate']

_TIMEOUT_SECONDS = 900
_DARWIN_SUN_PATH_BYTES = 104
_CLI_SMOKE = 'from evolis.surfaces.cli.cli import main; raise SystemExit(main())'
_SUITE_COUNT = re.compile(rb'^Ran ([1-9][0-9]*) tests? in ', re.MULTILINE)
_LOG_TAIL_BYTES = 32768
_Verdict = Literal['pending', 'succeeded', 'failed']


def _scratch_parent(root: Path) -> Path:
    if sys.platform != 'darwin':
        return root
    # Keep child TMPDIR beside, not inside, evpack-*. Darwin's sun_path has 104 bytes
    # including NUL; leave room for the random directory and a nested daemon Profile.
    parent = root.resolve().parent
    endpoint = parent / 'ev-XXXXXXXX/ed-XXXXXXXX/p/evolis/daemon/rpc.sock'
    return parent if len(os.fsencode(endpoint)) < _DARWIN_SUN_PATH_BYTES else Path('/private/tmp')


def _test_environment(root: Path, scratch: Path) -> dict[str, str]:
    home = root / 'home'
    home.mkdir(mode=0o700)
    env = selected_environment(('PATH', 'LANG', 'LC_ALL', 'SystemRoot', 'WINDIR', 'SYSTEMDRIVE'))
    env['PATH'] = os.pathsep.join(entry for entry in os.get_exec_path(env) if Path(entry).is_absolute())
    return {**env, 'HOME': str(home), 'USERPROFILE': str(home), 'TMPDIR': str(scratch), 'TEMP': str(scratch),
            'TMP': str(scratch), 'HERMES_HOME': str(home / '.hermes'), 'PYTHONNOUSERSITE': '1', 'NO_PROXY': '*',
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}


async def _run(binary: Path, options: tuple[str, ...], cwd: Path, env: dict[str, str], log: Path) -> int:
    with log.open('xb') as stream:
        process = await asyncio.create_subprocess_exec(
            str(binary), *options, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=stream, stderr=asyncio.subprocess.STDOUT, start_new_session=os.name == 'posix',
        )
        try:
            return await asyncio.wait_for(process.wait(), _TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                if os.name == 'posix':
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            await process.wait()
            raise


def _suite_ran(log: Path) -> bool:
    with log.open('rb') as stream:
        stream.seek(max(0, log.stat().st_size - _LOG_TAIL_BYTES))
        return _SUITE_COUNT.search(stream.read(_LOG_TAIL_BYTES)) is not None


def _checks(root: Path, source: Path, evidence: Path, scratch: Path,
            fixed_tag: str | None) -> tuple[_Verdict, list[dict[str, object]]]:
    env = _test_environment(root, scratch)
    venv = root / 'venv'
    python = venv / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
    outcomes: list[dict[str, object]] = []
    local_checks = (
        ('smoke', python, ('-I', '-c', _CLI_SMOKE, '--help')),
        ('unittest', python, ('-m', 'unittest', 'discover', '-s', 'tests', '-v')),
    )
    landed_checks = (('doctor-run', python, ('-I', '-m', 'evolis.surfaces.train_release_probe', fixed_tag)),) if (
        fixed_tag is not None
    ) else local_checks
    for step, binary, options in (
        ('venv', Path(sys.executable), ('-I', '-m', 'venv', str(venv))),
        ('install', python, ('-I', '-m', 'pip', '--isolated', 'install', '.' if fixed_tag else '.[quality]')),
        *landed_checks,
    ):
        outcome: dict[str, object] = {'step': step, 'command': [str(binary), *options], 'exit_code': None}
        outcomes.append(outcome)
        try:
            code = asyncio.run(_run(binary, options, source, env, evidence / f'{step}.log'))
        except (OSError, asyncio.TimeoutError):
            return 'pending', outcomes
        outcome['exit_code'] = code
        if step == 'unittest' and not _suite_ran(evidence / 'unittest.log'):
            return 'pending', outcomes
        if code != 0:
            return ('failed' if step in {'smoke', 'unittest', 'doctor-run'} and code == 1 else 'pending'), outcomes
    return 'succeeded', outcomes


class LocalPackGate:
    kind: Literal['gate'] = 'gate'

    def __init__(self, vcs: VcsPort, evidence: Path) -> None:
        self.vcs = vcs
        self.evidence = evidence

    def execute(self, node: NodeDefinition, context: NodeContext) -> NodeResult:
        facts = dict(context.inputs)
        if not isinstance(head := facts.get('head_sha'), str):
            return NodeResult('pending', facts)
        fixed_tag = facts.get('fixed_tag')
        if not (node.id == 'merge_train.pre_merge' and fixed_tag is None or
                node.id == 'merge_train.post_merge' and isinstance(fixed_tag, str)):
            return NodeResult('pending', facts)
        probe = self.evidence / ('probe-' + uuid4().hex)
        probe.mkdir(mode=0o700)
        with TemporaryDirectory(prefix='evpack-') as tmp:
            root = Path(tmp)
            source = root / 'source'
            tree = self.vcs.create_worktree('verify-' + uuid4().hex, head, repo_key=PRIMARY_REPO_KEY)
            try:
                if tree.base_sha != head:
                    raise ValueError('Test worktree did not preserve the train head')
                shutil.copytree(tree.path, source, symlinks=True, ignore=shutil.ignore_patterns('.git'))
            finally:
                self.vcs.remove_worktree(tree, repo_key=PRIMARY_REPO_KEY)
            with TemporaryDirectory(prefix='ev-', dir=_scratch_parent(root)) as scratch:
                tag = fixed_tag if isinstance(fixed_tag, str) else None
                status, outcomes = _checks(root, source, probe, Path(scratch), tag)
        (probe / 'report.json').write_text(json.dumps({**facts, 'status': status, 'steps': outcomes}) + '\n',
                                          encoding='utf-8')
        return NodeResult(status, {**facts, 'report': str(probe.name + '/report.json')})
