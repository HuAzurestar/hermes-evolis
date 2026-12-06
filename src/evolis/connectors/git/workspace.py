"""Resolve trusted Git repositories and create and verify Run-local worktrees."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, NamedTuple, cast

from dotenv import dotenv_values

from ...core import config as core_config
from . import network

class WorkspaceError(ValueError):
    """The configured repository or the frozen workspace cannot be used."""


_GITHUB_REPO = re.compile(r'[A-Za-z0-9-]+/([A-Za-z0-9][A-Za-z0-9_.-]*)', re.ASCII)
_LOCAL_REPO = re.compile(r'local:[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
_WINDOWS_RESERVED = re.compile(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', re.I | re.ASCII)
_WORKFLOW = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}')
_GITHUB_NOREPLY = re.compile(r'[1-9][0-9]*\+([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)@users\.noreply\.github\.com')
_GIT_AUTHOR_FIELDS = ('git_author_name', 'git_author_email')
EVOLIS_REPO = 'HuAzurestar/hermes-evolis'
GENERIC = 'generic-pr-development'
EVOLIS = 'evolis-development'
WORKFLOWS = (GENERIC, EVOLIS)
REPOSITORIES = Path('evolis/repositories.json')


def workflow_for(repo):
    return EVOLIS if repo.casefold() == EVOLIS_REPO.casefold() else GENERIC


def github_repository(value: Any) -> bool:
    """Validate a GitHub slug that can also name a portable worktree directory."""
    match = _GITHUB_REPO.fullmatch(value) if isinstance(value, str) else None
    return bool(match and not match[1].endswith('.') and not _WINDOWS_RESERVED.fullmatch(match[1].split('.')[0]))


def local_repository(value: object) -> bool:
    """Recognize a Profile-owned local repository ID, never a path."""
    return isinstance(value, str) and bool(_LOCAL_REPO.fullmatch(value))


class LocalWorkspaceSelection(NamedTuple):
    """A path pair with explicit local-only provenance."""
    repo_dir: Path
    workspace_root: Path


def github_origin(repo):
    """Return the literal canonical HTTPS origin and slug; do not query the remote."""
    urls = _git(repo, 'config', '--null', '--get-all', 'remote.origin.url').split('\0')
    url = urls[0] if len(urls) == 2 else ''
    prefix = 'https://github.com/'
    if not url.startswith(prefix) or not url.endswith('.git') or not github_repository(url[len(prefix):-4]):
        raise WorkspaceError('Development requires a unique HTTPS GitHub origin with a portable repository name.')
    return url, url[len(prefix):-4]


def require_github_origin(cwd, url):
    for options in (('config', '--get-all', 'remote.origin.url'), ('remote', 'get-url', '--all', 'origin'),
                    ('remote', 'get-url', '--push', '--all', 'origin')):
        if _git(cwd, *options) != url:
            raise WorkspaceError('GitHub delivery requires the exact configured HTTPS origin for fetch and push.')


_REMOTE_READS = {'ls-remote', 'fetch'}  # Fetch can update local refs, but never writes remote refs.
_TRANSIENT_GIT_READ_FAILURES = {'timeout', 'transient_network_error'}
_GIT_READ_DIAGNOSTICS = (
    # Recognize permanent failures first, even if cleanup also reports a disconnect.
    ('auth', re.compile(r"authentication failed|permission denied|access denied|"
                        r"could not read (?:username|password)|proxy authentication required|"
                        r"returned error: (?:401|403|407)\b|connect tunnel failed, response 407\b")),
    ('ref_not_found', re.compile(r"couldn't find remote ref|no such ref was fetched|"
                                 r"not our ref|unadvertised object")),
    ('timeout', re.compile(r"\btimed out\b|\btimeout was reached\b")),
    ('transient_network_error', re.compile(r"could not resolve (?:proxy|host)|"
                                    r"failed to connect|couldn't connect to server|"
                                    r"connection (?:reset|refused|closed)|network is unreachable|"
                                    r"proxy connect aborted|connect tunnel failed|"
                                    r"remote end hung up unexpectedly|unexpected disconnect|"
                                    r"tls handshake|ssl_error_syscall|unexpected eof|early eof|"
                                    r"returned error: (?:500|502|503|504)\b")),
)


def _git_read_failure_category(exc, no_match_exit):
    if isinstance(exc, subprocess.TimeoutExpired):
        return 'timeout'
    if isinstance(exc, subprocess.CalledProcessError):
        if no_match_exit and exc.returncode == 2:
            return 'ref_not_found'
        stderr = exc.stderr or ''
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', errors='replace')
        stderr = stderr.lower()
        for category, pattern in _GIT_READ_DIAGNOSTICS:
            if pattern.search(stderr):
                return category
    return 'transient_network_error' if network.transient_remote(exc) else 'unknown'


class GitCommandFailure(WorkspaceError):
    """Safe diagnostics; never publish argv, stdout, stderr or credentials."""

    def __init__(self, command, exc, *, no_match_exit=False):
        safe_command = command if command in _REMOTE_READS or command == 'push' else 'git'
        label = 'Git' if safe_command == 'git' else f'Git {safe_command}'
        category = _git_read_failure_category(exc, no_match_exit) if command in _REMOTE_READS else None
        detail = f' ({category})' if category is not None else ''
        super().__init__(f'{label} failed in the configured repository/worktree{detail}.')
        if isinstance(exc, subprocess.TimeoutExpired):
            self.facts: dict[str, str | int] = {'kind': 'timeout'}
        elif isinstance(exc, subprocess.CalledProcessError):
            self.facts = {'kind': 'exit', 'exit_code': exc.returncode}
        else:
            self.facts = {'kind': 'spawn', **{key: getattr(exc, key) for key in ('errno', 'winerror')
                                             if type(getattr(exc, key, None)) is int}}
        self.facts['command'] = safe_command
        if category is not None:
            self.facts['category'] = category


def _run_git(command, cwd, env, *, check, **options):
    # Single launch point; callers build Git argv and validate their operands.
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True,
                            check=check, **options)
    return result.stdout.rstrip('\r\n') if check else result


def run_local_git_bytes(cwd: Path, git: str, *args: str, env: dict[str, str], https_only: bool = False):
    """Run trusted Git argv once. Transport is off unless the caller explicitly opts into HTTPS."""
    if not Path(git).is_absolute():
        raise WorkspaceError('Expected an absolute path to the trusted Git executable.')
    env = dict(env, GIT_ALLOW_PROTOCOL='https' if https_only else '', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    result = _run_git([git, *args], cwd, env, stdin=subprocess.DEVNULL, check=False, timeout=60)
    return cast('subprocess.CompletedProcess[bytes]', result)


def _git(cwd, *args, local_only=False, config=()) -> str:
    env = core_config.git_child_env()
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['GIT_TERMINAL_PROMPT'] = '0'
    if local_only:
        env.update(GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1')
    # Git for Windows ships /dev/null in its path namespace, too.
    command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *config, *args]
    delays = network.READ_BACKOFF if args[0] in _REMOTE_READS and not local_only else ()
    if delays:
        env['LC_ALL'] = 'C'  # Keep Git's diagnostics matchable across locales.
    no_match_exit = args[0] == 'ls-remote' and '--exit-code' in args[1:]
    for delay in (*delays, None):
        try:
            return cast('str', _run_git(command, cwd, env, encoding='utf-8', errors='replace', check=True, timeout=30))
        except (OSError, subprocess.SubprocessError) as exc:
            failure = GitCommandFailure(args[0], exc, no_match_exit=no_match_exit)
        # Raise outside the handler to keep raw argv and output out of the exception chain.
        if delay is None or failure.facts['category'] not in _TRANSIENT_GIT_READ_FAILURES:
            raise failure
        time.sleep(delay)
    raise AssertionError('Git retry loop did not complete.')


def run_git(cwd: str | Path, *args: str, local_only: bool = False, config: tuple[str, ...] = ()) -> str:
    """Run trusted workspace Git argv with sanitized failures and read-only retries."""
    return _git(cwd, *args, local_only=local_only, config=config)


def worktree_identity(path):
    """Return the canonical common and per-worktree Git directories for a checkout root."""
    def git_path(flag):
        return Path(_git(path, 'rev-parse', '--path-format=absolute', flag)).resolve(strict=True)
    if git_path('--show-toplevel') != path:
        raise WorkspaceError('Expected the root of a Git working tree.')
    return git_path('--git-common-dir'), git_path('--git-dir')


def _local_identity(repo):
    metadata = repo / '.git'
    if not metadata.is_dir() or metadata.is_symlink() or _identity(repo) != (metadata, metadata):
        raise WorkspaceError('A local repository must be the source checkout root with its own .git directory.')
    return metadata


def local_checkout_config(path):
    """Disable external checkout filters found in the destination's effective config."""
    keys = _git(path, 'config', '--null', '--name-only', '--list', local_only=True).split('\0')
    drivers = {key.rsplit('.', 1)[0] for key in keys if key.startswith('filter.')
               and key.rsplit('.', 1)[-1] in {'smudge', 'process', 'required'}}
    if any('=' in driver or '\ufffd' in driver or not driver.isprintable() for driver in drivers):
        raise WorkspaceError('Cannot safely disable checkout filters with non-portable names.')
    config = ['-c', 'submodule.recurse=false', '-c', 'core.sparseCheckout=false']
    for driver in sorted(drivers):
        for override in ('smudge=', 'process=', 'required=false'):
            config.extend(('-c', f'{driver}.{override}'))
    return config


def _settings(profile_root):
    keys = ('TEST_REPO_DIR', 'WORKSPACE_ROOT')
    # Prefer the Profile; the launcher can also pin its .env by absolute filename.
    files = [profile_root / '.env']
    if source := core_config.environment.launcher_env_file():
        files.append(Path(source))
    for file in files:
        config = dotenv_values(file, interpolate=False, encoding='utf-8-sig')
        if any(key in config for key in keys):
            repo_dir, workspace_root = (config.get(key) for key in keys)
            if not repo_dir or not workspace_root:
                break
            core_config.warn_legacy_env()
            return tuple((file.parent / Path(value).expanduser()).resolve() for value in (repo_dir, workspace_root))
    raise WorkspaceError('Git workflows require TEST_REPO_DIR and WORKSPACE_ROOT in the same .env.')


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('Duplicate repository registry key.')
    return result


def _git_author(row):
    if not any(field in row for field in _GIT_AUTHOR_FIELDS):
        return None
    name, email = (row.get(field) for field in _GIT_AUTHOR_FIELDS)
    match = _GITHUB_NOREPLY.fullmatch(email) if isinstance(email, str) else None
    if (not isinstance(name, str) or not name or name.strip() != name
            or any(c in ".,:;\"\\'" for c in (name[0], name[-1]))  # Git trims these from identity names.
            or any(c in '<>' or not c.isprintable() for c in name)
            or not match or len(match[1]) > 39):
        raise WorkspaceError('Configure both git_author_name and git_author_email; '
                             'use a GitHub ID+LOGIN noreply address.')
    return name, email


def _registry_entries(root, rows):
    if not isinstance(rows, list):
        raise ValueError('Expected a list of repository entries.')
    result = {}
    for row in rows:
        fields = {'repository', 'repo_dir', 'workspace_root'}
        if (not isinstance(row, dict) or not fields <= row.keys()
                or row.keys() - (fields | {'default_workflow', 'allow_merge', *_GIT_AUTHOR_FIELDS})
                or not (github_repository(row['repository']) or local_repository(row['repository']))
                or type(row.get('allow_merge', False)) is not bool):
            raise ValueError('Invalid repository registry entry.')
        slug = row['repository']
        if local_repository(slug) and row.keys() != fields:
            raise WorkspaceError('Local repositories accept only repository, repo_dir and workspace_root.')
        _git_author(row)
        key = slug.casefold()
        if key in result:
            raise WorkspaceError('Duplicate repository slug in Profile evolis/repositories.json.')
        default = row.get('default_workflow')
        if ('default_workflow' in row and (not isinstance(default, str) or not _WORKFLOW.fullmatch(default)
                                           or default in WORKFLOWS and default != workflow_for(slug))):
            raise ValueError('Invalid default workflow for the repository.')
        paths = []
        for field in ('repo_dir', 'workspace_root'):
            value = row[field]
            if (not isinstance(value, str) or not value.strip()
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise ValueError('Invalid repository registry path.')
            paths.append((root / Path(value).expanduser()).resolve())
        repo, workspaces = paths
        if workspaces.is_relative_to(repo):
            raise ValueError('The workspace root must be outside the source checkout.')
        result[key] = (row, (repo, workspaces))
    return result


def _load_repository_registry(root):
    path = root / REPOSITORIES
    try:
        raw = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError as exc:
        if not path.is_symlink():
            return None  # Only a missing registry enables the paired .env fallback.
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    try:
        config = json.loads(raw, object_pairs_hook=_unique_keys)
        rows = config['repositories'] if isinstance(config, dict) and config.keys() == {'repositories'} else None
        return _registry_entries(root, rows)
    except WorkspaceError:
        raise
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc


def _repository_selections(entries, *, include_local=False):
    return {key: (row['repository'], paths, row.get('default_workflow')) for key, (row, paths) in entries.items()
            if include_local or github_repository(row['repository'])}


def repository_registry(root: Path, *, include_local=False
                        ) -> dict[str, tuple[str, tuple[Path, Path], str | None]] | None:
    entries = _load_repository_registry(root)
    return None if entries is None else _repository_selections(entries, include_local=include_local)


def repository_merge_allowed(root, repository):
    """Return live merge permission; absent registry returns None, malformed registry raises."""
    if not github_repository(repository):
        raise WorkspaceError('Expected a GitHub repository as owner/name.')
    entries = _load_repository_registry(root)
    entry = (entries or {}).get(repository.casefold())
    return None if entries is None else entry is not None and entry[0].get('allow_merge') is True


def repository_settings(root):
    """Read editable settings, retaining configured path spellings."""
    entries = _load_repository_registry(root)
    return {key: row for key, (row, _) in (entries or {}).items()}


def save_repository_settings(root, rows, *, verify_repository=None, before_replace=None):
    """Validate and atomically save operator-owned settings; caller holds the writer lock."""
    path = root / REPOSITORIES
    temporary = None
    try:
        entries = _registry_entries(root, rows)
        if verify_repository is not None:
            select_repository(root, _repository_selections(entries, include_local=True), verify_repository,
                              allow_local=True)
        if path.is_symlink():
            raise WorkspaceError('Refusing to replace a linked repository registry.')
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'repositories': rows}, stream, indent=2)
            stream.write('\n')
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError('Could not save the Profile repository registry.') from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def select_repository(root, entries, repository, *, allow_local=False):
    """Return verified ID, paths and default; local requires explicit opt-in and ID."""
    if allow_local and local_repository(repository):
        entry = (entries or {}).get(repository)
        if entry is None or entry[0] != repository:
            raise WorkspaceError('The selected local repository is not registered in this Profile.')
        repo, workspaces = entry[1]
        _check_local_source(repo, workspaces)
        _base_commit(repo, local_only=True)
        return repository, LocalWorkspaceSelection(repo, workspaces), None
    if repository is not None and not github_repository(repository):
        raise WorkspaceError('Select a GitHub repository as owner/name.')
    if entries is None:
        selection = _settings(root)
        default = None
    else:
        entries = {key: entry for key, entry in entries.items() if github_repository(entry[0])}
        if not entries:
            raise WorkspaceError('Invalid Profile Git workflow configuration: no repositories are registered.')
        if repository is None:
            if len(entries) != 1:
                slugs = ', '.join(row[0] for _, row in sorted(entries.items()))
                raise WorkspaceError(f'Multiple Git repositories are configured. Select an explicit repository: {slugs}.')
            repository = next(iter(entries))
        entry = entries.get(repository.casefold())
        if entry is None:
            raise WorkspaceError('The selected repository is not registered in this Profile.')
        _, selection, default = entry
    repo, workspaces = selection
    if workspaces.is_relative_to(repo):
        raise WorkspaceError('The workspace root must be outside the source checkout.')
    _identity(repo)
    url, actual = github_origin(repo)
    if repository is not None and actual.casefold() != repository.casefold():
        raise WorkspaceError('The selected repository does not match the local Git origin.')
    require_github_origin(repo, url)
    return actual, selection, default


def _check_local_source(repo, root):
    if repo.resolve() != repo or root.resolve() != root or root.is_relative_to(repo):
        raise WorkspaceError('Local repository paths must stay canonical, with workspace_root outside the source checkout.')
    if root.exists() and not root.is_dir():
        raise WorkspaceError('The local workspace root must be a directory.')
    return _local_identity(repo)


def _base_commit(repo, *, local_only=False):
    base_sha = (_git(repo, 'rev-parse', '--verify', 'HEAD^{commit}', local_only=True) if local_only
                else _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}'))
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', base_sha):
        raise WorkspaceError('Git did not return a full commit SHA for HEAD.')
    return base_sha


def _workspace_git_author(entries, selection):
    # Only a row for the exact path pair and actual origin may supply an identity.
    matches = {key: row for key, (row, paths) in (entries or {}).items()
               if paths == selection}
    if not any(_git_author(row) for row in matches.values()):
        return None
    url, slug = github_origin(selection[0])
    require_github_origin(selection[0], url)
    if slug.casefold() not in matches:
        raise WorkspaceError('The selected repository does not match the local Git origin.')
    return _git_author(matches[slug.casefold()])


def _worktree_config_preflight(repo, common):
    # Without the extension, --worktree writes can alias --local on some Git versions.
    enabled = _git(repo, 'config', '--local', '--no-includes', '--type=bool',
                   '--default=false', '--get', 'extensions.worktreeConfig')
    raw = _git(repo, 'config', '--local', '--includes', '--null', '--list')
    settings = [entry.partition('\n')[::2] for entry in raw.split('\0') if entry]
    shared_core = any(k == 'core.worktree' or (k == 'core.bare' and v.lower() not in ('false', 'no', 'off', '0'))
                      for k, v in settings)
    # Even an unmatched includeIf may supply shared core settings to a sibling.
    unsafe_activation = enabled != 'true' and (
        (common / 'config').is_symlink() or any(k.startswith('includeif.') for k, _ in settings)
        or any(p.exists() or p.is_symlink()
               for p in [common / 'config.worktree', *common.glob('worktrees/*/config.worktree')]))
    if shared_core or unsafe_activation:
        raise WorkspaceError('Git worktree identity requires an operator migration of the repository\'s worktree config.')
    return enabled != 'true'


def _configure_worktree_author(path, common, git_dir, author, enable_extension):
    config = git_dir / 'config.worktree'
    if git_dir == common or config.is_symlink():
        raise WorkspaceError('Refusing to set Git identity outside the linked worktree config.')
    if enable_extension:
        _git(path, 'config', '--local', '--replace-all', 'extensions.worktreeConfig', 'true')
    name, email = author
    for section in ('user', 'author', 'committer'):
        for key, value in (('name', name), ('email', email)):
            _git(path, 'config', '--file', str(config), '--replace-all', '--', f'{section}.{key}', value)
    for key in ('GIT_AUTHOR_IDENT', 'GIT_COMMITTER_IDENT'):
        if not _git(path, 'var', key).startswith(f'{name} <{email}> '):
            raise WorkspaceError('Git did not resolve the configured worktree identity.')


def create_workspace(profile_root, run_id, *, nested=False, selection=None):
    """Provision a Run from a pre-resolved pair or select from Profile settings."""
    entries = _load_repository_registry(profile_root)
    if selection is None:
        selection = (_settings(profile_root) if entries is None
                     else select_repository(profile_root, _repository_selections(entries), None)[1])
    repo, root = selection
    local_only = isinstance(selection, LocalWorkspaceSelection)
    if local_only and (nested or not any(local_repository(key) and paths == selection
                                         for key, (_, paths) in (entries or {}).items())):
        raise WorkspaceError('Local workspace requires a registered path pair and does not support GitHub delivery layout.')
    if local_only and (not _WORKFLOW.fullmatch(run_id) or run_id.endswith('.')
                       or _WINDOWS_RESERVED.fullmatch(run_id.split('.')[0])):
        raise WorkspaceError('Invalid local workspace Run ID.')
    if root.is_relative_to(repo):
        raise WorkspaceError('WORKSPACE_ROOT must be outside TEST_REPO_DIR.')
    common = _check_local_source(repo, root) if local_only else _identity(repo)[0]
    author = None if local_only else _workspace_git_author(entries, selection)
    enable_extension = _worktree_config_preflight(repo, common) if author else False
    base_sha = _base_commit(repo, local_only=local_only)
    name = github_origin(repo)[1].split('/')[1] if nested else None
    root.mkdir(parents=True, exist_ok=True)
    path = root / run_id
    container = None
    if name is not None:
        path.mkdir()
        container, path = path, path / name
    added = False
    reserved = False
    try:
        path.mkdir()
        reserved = True
        if local_only:
            _git(repo, 'worktree', 'add', '--detach', '--no-checkout', '--', str(path), base_sha, local_only=True)
        else:
            _git(repo, 'worktree', 'add', '--detach', '--', str(path), base_sha)
        added = True
        actual_common, git_dir = _identity(path)
        if actual_common != common or _git(path, 'rev-parse', 'HEAD') != base_sha:
            raise WorkspaceError('Git worktree does not match the pinned repository and base.')
        if local_only:
            _git(path, 'read-tree', '--reset', '-u', base_sha, local_only=True, config=local_checkout_config(path))
        if author:
            _configure_worktree_author(path, common, git_dir, author, enable_extension)
    except BaseException:
        if added:
            discard_workspace({'repo_dir': str(repo), 'worktree': str(path)})
        elif reserved:
            try:
                path.rmdir()  # Only if still empty after a failed Git command.
            except OSError:
                pass
        if container is not None:
            try:
                container.rmdir()
            except OSError:
                pass
        raise
    return {'repo_dir': str(repo), 'base_sha': base_sha, 'worktree': str(path),
            'git_common_dir': str(common), 'git_dir': str(git_dir),
            **({'repository_kind': 'local'} if local_only else {}),
            **({'run_container': str(container)} if container is not None else {})}


def discard_workspace(binding):
    try:
        _git(Path(binding['repo_dir']), 'worktree', 'remove', '--', binding['worktree'])
        if container := binding.get('run_container'):
            Path(container).rmdir()
    except (WorkspaceError, OSError):
        pass  # Preserve any dirty/unconfirmed workspace instead of forcing removal.


def bound_worktree(binding, requested):
    if not binding:
        raise WorkspaceError('This Run has no bound Git worktree.')
    path = Path(binding['worktree'])
    try:
        if requested is not None:
            candidate = Path(requested)
            if not candidate.is_absolute() or candidate.resolve(strict=True) != path:
                raise WorkspaceError('cwd must be the bound Run worktree root.')
        if path.resolve(strict=True) != path or _identity(path) != (
                Path(binding['git_common_dir']), Path(binding['git_dir'])):
            raise WorkspaceError('Bound Run worktree identity no longer matches.')
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError('Requested or bound Run worktree is unavailable.') from exc
    return path


def git_status(cwd, args):
    if args:
        raise WorkspaceError('evolis_git_status accepts only an optional cwd.')
    return {'status': _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=all')}


# Only trusted, worktree-aware handlers belong here, never the general Hermes registry.
WORKSPACE_TOOLS = {'evolis_git_status': git_status}
_identity, _local_checkout_config = worktree_identity, local_checkout_config  # Legacy imports.
