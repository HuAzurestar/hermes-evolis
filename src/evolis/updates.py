"""Resolve fixed Evolis releases and update the current uv-managed CLI."""

from base64 import b64encode
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile

REPOSITORY = 'https://github.com/HuAzurestar/hermes-evolis.git'
PROJECT = 'hermes-evolis'
CHANNELS = {'stable': re.compile(r'(\d+)\.(\d+)'), 'preview': re.compile(r'(\d+)\.(\d+)\.(\d+)')}
OID = re.compile(r'[a-f0-9]{40}')
CREATE_NO_WINDOW = 0x08000000


class UpdateError(Exception):
    """A release channel or safe installation target could not be resolved."""


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str


def package_version(source_dir: Path | None = None) -> str:
    if source_dir is not None:
        # The source launcher must not report a different preinstalled version.
        project = (source_dir.parent / 'pyproject.toml').read_text(encoding='utf-8')
        match = re.search(r'^version\s*=\s*"([^"\r\n]+)"\s*$', project, re.MULTILINE)
        return match[1] if match else 'unknown'
    try:
        return distribution(PROJECT).version
    except PackageNotFoundError:
        return 'unknown'


def releases(output: str) -> dict[str, Release]:
    refs = {}
    for line in output.splitlines():
        sha, _, ref = line.partition('\trefs/tags/')
        if OID.fullmatch(sha) and ref:
            refs[ref] = sha
    latest = {}
    for channel, pattern in CHANNELS.items():
        choices = []
        for tag in refs:
            if match := pattern.fullmatch(tag):
                choices.append((tuple(map(int, match.groups())), tag))
        if choices:
            _, tag = max(choices)
            latest[channel] = Release(tag, refs.get(tag + '^{}', refs[tag]))
    return latest


def check_releases() -> dict[str, Release]:
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never'}
    try:
        result = subprocess.run(['git', 'ls-remote', '--tags', REPOSITORY], env=env,
                                capture_output=True, text=True, timeout=12, check=False,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError('Could not check GitHub: verify Git, network and repository read access.') from exc
    if result.returncode:
        raise UpdateError('Could not read the Evolis release tags. Check GitHub access for this private repository.')
    return releases(result.stdout)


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
    powershell = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    def literal(value):
        return "'" + str(value).replace("'", "''") + "'"

    with NamedTemporaryFile(prefix='evolis-update-', suffix='.log', delete=False) as stream:
        log = Path(stream.name)
    script = f'''
$ErrorActionPreference = 'Stop'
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
                     creationflags=CREATE_NO_WINDOW)
    return log


def apply_release(release: Release) -> Path | None:
    uv = shutil.which('uv')
    if not uv:
        raise UpdateError('uv is not on PATH. Install with uv or update this installation using its package manager.')
    try:
        tool = subprocess.run([uv, 'tool', 'dir'], capture_output=True, text=True, timeout=5, check=True)
        uv_root = Path(tool.stdout.strip())
        tool_home = (uv_root / PROJECT).resolve()
        if not uv_root.is_absolute() or Path(sys.prefix).resolve() != tool_home:
            raise UpdateError('This CLI is not running from the current uv tool installation. '
                              'Use its package manager; no files were changed.')
        # Pin the exact commit selected from a fixed tag. Never re-resolve a moving name.
        target = f'git+{REPOSITORY}@{release.commit}'
        if os.name == 'nt':
            return windows_install(uv, target, tool_home, release.commit)
        subprocess.run([uv, 'tool', 'install', '--reinstall', target], check=True)
        if installed_commit() != release.commit:
            raise UpdateError('uv exited successfully, but the installed commit could not be verified.')
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError('uv could not update the CLI. Check its output and close any process locking the tool.') from exc
    return None


def update(channel: str, *, check: bool, source_dir: Path | None = None) -> int:
    release = check_releases().get(channel)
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
        log = apply_release(release)
        if log is None:
            print('CLI updated. Reopen running processes to use the new version.')
        else:
            print(f'Update queued until this CLI exits. Verify completion in: {log}')
    return 0
