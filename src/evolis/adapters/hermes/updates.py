"""Resolve fixed Evolis releases and update the current uv-managed CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from base64 import b64encode
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING

from evolis.core.config.environment import environment_value, generic_child_env

if TYPE_CHECKING:
    from packaging.version import Version

REPOSITORY = 'https://github.com/HuAzurestar/hermes-evolis.git'
PROJECT = 'hermes-evolis'
NUMBER = r'(?:0|[1-9][0-9]*)'
CHANNELS = {'stable': re.compile(rf'{NUMBER}\.{NUMBER}'),
            'preview': re.compile(rf'{NUMBER}\.{NUMBER}\.{NUMBER}'),
            'test': re.compile(rf'({NUMBER}\.{NUMBER}(?:\.{NUMBER})?)\.([0-9]{{14}})\.([0-9a-f]{{3}})')}
OID = re.compile(r'[a-f0-9]{40}')
_PATCH_VERSION_DOTS = 2
CREATE_NO_WINDOW = 0x08000000


class UpdateError(Exception):
    """A release channel or safe installation target could not be resolved."""


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str

    @property
    def version(self) -> Version:
        from packaging.version import Version

        if match := CHANNELS['test'].fullmatch(self.tag):
            base, stamp, anchor = match.groups()
            # Published two-component tags have legacy .dev metadata. Never relabel them.
            phase = 'post' if base.count('.') == _PATCH_VERSION_DOTS else 'dev'
            return Version(f'{base}.{phase}{stamp}+g{anchor}')
        return Version(self.tag)

    def newer_than(self, current: str) -> bool:
        from packaging.version import InvalidVersion, Version

        try:
            return self.version > Version(current)
        except InvalidVersion:
            return False


def _project_version(text: str) -> str:
    project = text.partition('[project]')[2].split('\n[', 1)[0]
    match = re.search(r'^version\s*=\s*"([^"\r\n]+)"\s*$', project, re.MULTILINE)
    return match[1] if match else 'unknown'


def package_version(source_dir: Path | None = None) -> str:
    if source_dir is not None:
        # The source launcher must not report a different preinstalled version.
        return _project_version((source_dir.parent / 'pyproject.toml').read_text(encoding='utf-8'))
    try:
        return distribution(PROJECT).version
    except PackageNotFoundError:
        return 'unknown'


def releases(output: str, *, develop_version: str | None = None) -> dict[str, Release]:
    refs = {}
    for line in output.splitlines():
        sha, _, ref = line.partition('\trefs/tags/')
        if OID.fullmatch(sha) and ref:
            refs[ref] = sha
    latest: dict[str, Release] = {}
    for tag, sha in refs.items():
        for channel, pattern in CHANNELS.items():
            match = pattern.fullmatch(tag)
            if not match:
                continue
            release = Release(tag, refs.get(tag + '^{}', sha))
            if channel == 'test':
                if develop_version is None or not release.newer_than(develop_version):
                    continue
                try:
                    datetime.strptime(match[2], '%Y%m%d%H%M%S')
                except ValueError:
                    continue
            if channel not in latest or release.version > latest[channel].version:
                latest[channel] = release
    return latest


def _git(*args: str) -> str:
    env = {**generic_child_env(), 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never'}
    try:
        result = subprocess.run(['git', *args], env=env,
                                capture_output=True, text=True, timeout=12, check=False,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError('Could not check GitHub: verify Git, network and repository read access.') from exc
    if result.returncode:
        raise UpdateError('Could not read the Evolis repository. Check GitHub access for this private repository.')
    return result.stdout


def remote_version(commit: str) -> Version:
    from packaging.version import InvalidVersion, Version

    if not OID.fullmatch(commit):
        raise UpdateError('Could not verify the release revision.')
    try:
        with TemporaryDirectory(prefix='evolis-release-') as directory:
            _git('init', '--bare', directory)
            _git('-C', directory, 'fetch', '--no-tags', '--depth=1', REPOSITORY, commit)
            return Version(_project_version(_git('-C', directory, 'show', 'FETCH_HEAD:pyproject.toml')))
    except (InvalidVersion, OSError) as exc:
        raise UpdateError('Could not verify the remote package version.') from exc


def check_releases(*, include_test: bool = False) -> dict[str, Release]:
    output = _git('ls-remote', REPOSITORY, 'refs/heads/develop', 'refs/tags/*')
    if not include_test:
        return releases(output)
    refs = [sha for line in output.splitlines() for sha, _, ref in (line.partition('\t'),)
            if ref == 'refs/heads/develop' and OID.fullmatch(sha)]
    if len(refs) != 1:
        raise UpdateError('Could not verify the current develop version; no test release is eligible.')
    result = releases(output, develop_version=str(remote_version(refs[0])))
    test = result.get('test')
    if test is not None and remote_version(test.commit) != test.version:
        raise UpdateError('The test tag does not match the package version at its commit.')
    return result


def installed_commit() -> str | None:
    try:
        raw = distribution(PROJECT).read_text('direct_url.json')
        source = json.loads(raw or '{}')
        commit = source.get('vcs_info', {}).get('commit_id')
        if source.get('url', '').rstrip('/').removesuffix('.git') == REPOSITORY.removesuffix('.git'):
            return commit if isinstance(commit, str) and OID.fullmatch(commit) else None
    except (PackageNotFoundError, OSError, TypeError, ValueError, AttributeError):
        pass
    return None


def windows_install(uv: str, target: str, tool_home: Path, commit: str) -> Path:
    """Replace the tool only after its Windows launcher and interpreter have exited."""
    powershell = Path(environment_value('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    def literal(value):
        return "'" + str(value).replace("'", "''") + "'"

    with NamedTemporaryFile(prefix='evolis-update-', suffix='.log', delete=False) as stream:
        log = Path(stream.name)
    script = f'''
$ErrorActionPreference = 'Stop'
$env:GIT_TERMINAL_PROMPT = '0'
$env:GCM_INTERACTIVE = 'Never'
$out = {literal(str(log) + '.stdout')}
$err = {literal(str(log) + '.stderr')}
try {{
    $parent = Get-Process -Id {os.getppid()} -ErrorAction SilentlyContinue
    $tool = Get-Process -Id {os.getpid()} -ErrorAction SilentlyContinue
    if ($tool) {{ Wait-Process -InputObject $tool -Timeout 30 }}
    if ($parent -and $parent.ProcessName -eq 'evolis' -and -not $parent.HasExited) {{
        Wait-Process -InputObject $parent -Timeout 30
    }}
    $homePath = {literal(str(tool_home) + os.sep)}
    if (Get-Process | Where-Object {{ $_.Path -and $_.Path.StartsWith($homePath, 'OrdinalIgnoreCase') }}) {{
        throw 'Close other Evolis processes before updating the CLI. No update was applied.'
    }}
    # uv writes progress to stderr even on success. Do not let PowerShell
    # translate that stream into terminating errors when capturing the log.
    $install = Start-Process -FilePath {literal(uv)} -ArgumentList @('tool','install','--reinstall',{literal(target)}) `
        -RedirectStandardOutput $out -RedirectStandardError $err -NoNewWindow -Wait -PassThru
    Get-Content -LiteralPath $out, $err
    if ($install.ExitCode -ne 0) {{ throw "uv exited $($install.ExitCode)" }}
    $receipts = @(Get-ChildItem -Path (Join-Path $homePath 'Lib/site-packages/hermes_evolis-*.dist-info/direct_url.json'))
    if ($receipts.Count -ne 1 -or ((Get-Content -Raw $receipts[0].FullName | ConvertFrom-Json).vcs_info.commit_id -ne {literal(commit)})) {{
        throw 'Could not verify the installed commit.'
    }}
    Write-Output 'EVOLIS_UPDATE=PASS'
}} catch {{
    Write-Output "EVOLIS_UPDATE=FAIL: $($_.Exception.Message)"
    exit 1
}} finally {{
    Remove-Item -LiteralPath $out, $err -ErrorAction SilentlyContinue
}}
'''
    # Write inside the helper. A detached Windows PowerShell host can have no
    # usable inherited console stream (e.g. when started through OpenSSH).
    script = f"& {{\n{script}\n}} *>&1 | Out-File -Encoding utf8 -FilePath {literal(log)}\n"
    subprocess.Popen([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand',
                      b64encode(script.encode('utf-16-le')).decode('ascii')],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=CREATE_NO_WINDOW, env=generic_child_env())
    return log


def assert_managed_tool() -> tuple[str, Path]:
    uv = shutil.which('uv')
    if not uv:
        raise UpdateError('uv is not on PATH. Install with uv or update this installation using its package manager.')
    try:
        tool = subprocess.run([uv, 'tool', 'dir'], capture_output=True, text=True, timeout=5, check=True,
                              env=generic_child_env())
        uv_root = Path(tool.stdout.strip())
        tool_home = (uv_root / PROJECT).resolve()
        if not uv_root.is_absolute() or Path(sys.prefix).resolve() != tool_home:
            raise UpdateError('This CLI is not running from the current uv tool installation. '
                              'Use its package manager; no files were changed.')
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError('Could not verify the current uv tool installation.') from exc
    return uv, tool_home


def apply_release(release: Release) -> Path | None:
    uv, tool_home = assert_managed_tool()
    env = {**generic_child_env(), 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never'}
    try:
        # Pin the exact commit selected from a fixed tag. Never re-resolve a moving name.
        target = f'git+{REPOSITORY}@{release.commit}'
        if os.name == 'nt':
            return windows_install(uv, target, tool_home, release.commit)
        subprocess.run([uv, 'tool', 'install', '--reinstall', target], check=True,
                       env=env, stdin=subprocess.DEVNULL)
        if installed_commit() != release.commit:
            raise UpdateError('uv exited successfully, but the installed commit could not be verified.')
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError('uv could not update the CLI. Check its output and close any process locking the tool.') from exc
    return None


def update(channel: str, *, check: bool, source_dir: Path | None = None) -> int:
    release = check_releases(include_test=channel == 'test').get(channel)
    if release is None:
        raise UpdateError(f'No published {channel} release was found.')
    print(f'Installed: {package_version(source_dir)}; {channel}: {release.tag}')
    if source_dir is None and installed_commit() == release.commit:
        print('Already installed for this channel.')
    elif check:
        print(f'Channel commit: {release.commit} (check only)')
    elif source_dir is not None:
        raise UpdateError('The source checkout is not updated in place. Run the installed evolis command.')
    else:
        if channel == 'test' and not release.newer_than(package_version()):
            raise UpdateError('The test release is not newer than the installed CLI.')
        log = apply_release(release)
        if log is None:
            print('CLI updated. Reopen running processes to use the new version.')
        else:
            print(f'Update queued until this CLI exits. Verify completion in: {log}')
    return 0
