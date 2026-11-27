"""Measure the real CLI against disposable Hermes homes (no model calls)."""

import argparse
import json
import os
from pathlib import Path
import platform
import pstats
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


# Each row is cumulative time; child calls can be included in other rows.
PHASES = {
    'launcher_config_path': ('hermes_runtime.py', 'cli_root'),
    'launcher_runtime_report': ('hermes_runtime.py', 'reported_project'),
    'runtime_root_probe': ('lifecycle.py', 'resolve_root'),
    'profile_provision': ('lifecycle.py', 'ensure_profile'),
    'payload_check': ('lifecycle.py', 'payload'),
    'payload_copy': ('lifecycle.py', 'copy_payload'),
    'payload_remove': ('lifecycle.py', 'remove_payload'),
    'yaml_read': ('lifecycle.py', 'read_config'),
    'config_update': ('lifecycle.py', 'update_config'),
    'all_child_processes': ('subprocess.py', 'run'),
}
CASES = ('first_install', 'repeat_install', 'doctor', 'uninstall')
PROFILE = 'evolis-perf'


def run(argv, cwd, env):
    start = perf_counter()
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    elapsed_ms = (perf_counter() - start) * 1000
    if result.returncode:
        raise RuntimeError(f'{argv!r} exited {result.returncode}: {result.stdout}\n{result.stderr}')
    return elapsed_ms, result.stdout


def sample(source, temp, profile, hermes_bin):
    with TemporaryDirectory(prefix='evolis-perf-', dir=temp) as path:
        work = Path(path).resolve()
        home = work / 'hermes'
        # Do not inherit model, credential, gateway or profile overrides.
        env = {key: os.environ[key] for key in ('PATH', 'HOME', 'USERPROFILE', 'SystemRoot',
                                               'SYSTEMROOT', 'LANG', 'TMPDIR', 'TEMP', 'TMP')
               if key in os.environ}
        env.update(HERMES_HOME=str(home), PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE='1')
        if hermes_bin is not None:
            env['PATH'] = str(hermes_bin) + os.pathsep + env.get('PATH', '')
        _, location = run(['hermes', '--profile', 'default', 'config', 'path'], work, env)
        if Path(location.strip().splitlines()[-1]).resolve() != home / 'config.yaml':
            raise RuntimeError('Hermes did not resolve the disposable home; refusing lifecycle writes')
        target = home / 'profiles' / PROFILE
        retained = {}
        rows = {}
        for case in CASES:
            command = 'install' if case in ('first_install', 'repeat_install') else case
            data = work / 'command.prof'
            prefix = ['-m', 'cProfile', '-o', str(data)] if profile else []
            ms, _ = run([sys.executable, *prefix, '-m', 'evolis.cli', command, '--profile', PROFILE], work, env)
            if profile:
                stats = pstats.Stats(str(data)).stats  # type: ignore[attr-defined]
                rows[case] = {}
                for label, (filename, name) in PHASES.items():
                    matches = [value for (path, _, fn), value in stats.items()
                               if Path(path).name == filename and fn == name]
                    rows[case][label] = {'ms': sum(value[3] for value in matches) * 1000,
                                         'calls': sum(value[1] for value in matches)}
            else:
                rows[case] = ms
            if case == 'first_install':
                run([sys.executable, '-m', 'evolis.cli', 'install', '--profile', PROFILE,
                     '--add-asset', 'verify-only'], work, env)
                for stem in ('runs', 'evidence'):
                    # A storage sentinel, not an executed Workflow Run.
                    (target / 'evolis' / stem / 'perf-fixture.json').write_bytes(b'{"perf_fixture":true}\n')
                files = [target / 'workflow' / 'verify-only.yaml',
                         *(target / 'evolis' / stem / 'perf-fixture.json' for stem in ('runs', 'evidence'))]
                retained = {file: file.read_bytes() for file in files}
            elif any(file.read_bytes() != original for file, original in retained.items()):
                raise RuntimeError(f'{case} did not preserve Workflow, Run or Evidence bytes')
        return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path, nargs='+', help='one or more checkouts, sampled in alternating order')
    parser.add_argument('--samples', type=int, default=10)
    parser.add_argument('--profiles', type=int, default=5, help='separate instrumented passes per checkout')
    parser.add_argument('--temp-dir', type=Path, required=True)
    parser.add_argument('--hermes-bin', type=Path, help='use the installed Hermes runtime bin directory')
    args = parser.parse_args()
    sources = [root.resolve() for root in args.checkout]
    hermes_bin = args.hermes_bin.resolve() if args.hermes_bin else None
    if hermes_bin is not None and not any((hermes_bin / name).is_file() for name in ('hermes', 'hermes.exe')):
        parser.error('--hermes-bin must contain a real Hermes launcher')
    if args.samples < 1 or args.profiles < 1 or len(set(sources)) != len(sources):
        parser.error('provide distinct checkouts and positive sample counts')
    for root in sources:
        if subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=root):
            parser.error(f'commit tracked changes before benchmarking {root}')
    results = {root: {'label': root.name, 'revision': subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip(),
        'wall_samples_ms': [], 'profile_samples': []} for root in sources}
    with TemporaryDirectory(prefix='evolis-packages-', dir=args.temp_dir) as package_dir:
        packages = {root: Path(package_dir).resolve() / str(i) for i, root in enumerate(sources)}
        for root, package in packages.items():
            subprocess.run(['uv', 'pip', 'install', '--python', sys.executable, '--target', str(package),
                            '--no-deps', str(root)], check=True)
        for profile, n, key in ((False, args.samples, 'wall_samples_ms'),
                                (True, args.profiles, 'profile_samples')):
            for i in range(n):
                # Reverse each round to balance machine drift across checkouts.
                for root in (sources if i % 2 == 0 else reversed(sources)):
                    results[root][key].append(sample(packages[root], args.temp_dir, profile, hermes_bin))
    for result in results.values():
        result['wall_median_ms'] = {case: statistics.median(row[case] for row in result['wall_samples_ms'])
                                    for case in CASES}
        result['profile_median'] = {case: {label: {
            key: statistics.median(row[case][label][key] for row in result['profile_samples'])
            for key in ('ms', 'calls')} for label in PHASES} for case in CASES}
    print(json.dumps({'host': platform.platform(), 'python': platform.python_version(),
                      'checkouts': list(results.values())}, indent=2))


if __name__ == '__main__':
    main()
