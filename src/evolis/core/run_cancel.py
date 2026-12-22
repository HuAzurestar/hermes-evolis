"""Offline Run cancellation and opt-in, conservative Git worktree recycling."""

from os.path import samestat
from pathlib import Path

from dotenv import dotenv_values

from .config.legacy_env import warn_legacy_env
from .run_store import RunStore
from .session_binding import terminal_state
from ..connectors.git.workspace import WorkspaceError, _git, _identity, repository_registry


# A local abort or cancellation is not a receipt that a child has stopped.
def _outstanding_work(decisions):
    calls, waits = set(), set()
    for row in decisions:
        kind = row.get('kind')
        identity = tuple(row.get(k) for k in ('task_name', 'claim_id', 'binding_id'))
        if kind in ('task_tool_started', 'task_tool_finished'):
            key = (*identity, row.get('call_id'))
            if kind == 'task_tool_started':
                calls.add(key)
            else:
                calls.discard(key)
        elif kind in ('await_operation', 'external_operation_started', 'external_operation_finished'):
            key = (*identity, row.get('operation_id'))
            if kind == 'external_operation_finished' or (kind == 'await_operation' and row.get('status') == 'finished'):
                waits.discard(key)
            else:
                waits.add(key)
    return bool(calls or waits)


def quiescent_cancellation(control: dict[str, object], decisions: list[dict[str, object]]) -> int | None:
    """Match the permanent stop receipt and prove outstanding tool calls have returned."""
    revision = control.get('stop_revision')
    cancellation = control.get('cancelled')
    if (not cancellation or control.get('execution_allowed') is not False or control.get('binding')
            or control.get('claims') or type(revision) is not int
            or not 0 < revision <= len(decisions) or _outstanding_work(decisions)):
        return None
    row = decisions[revision - 1]
    if row.get('kind') != 'run_cancel' or {k: v for k, v in row.items() if k != 'kind'} != cancellation:
        return None
    return revision


def _configured_pairs(profile: Path) -> set[tuple[Path, Path]]:
    registry = repository_registry(profile, include_local=True)
    if registry is not None:
        return {paths for _, paths, _ in registry.values()}
    # Do not infer authority from a launcher environment variable or cwd .env.
    config = dotenv_values(profile / '.env', interpolate=False, encoding='utf-8-sig')
    repo, root = config.get('TEST_REPO_DIR'), config.get('WORKSPACE_ROOT')
    if not repo or not root:
        return set()
    warn_legacy_env()
    return {((profile / Path(repo).expanduser()).resolve(), (profile / Path(root).expanduser()).resolve())}


def _canonical(value):
    path = Path(value)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Invalid or noncanonical frozen path.')
    return path


def _registered_worktree(repo, path):
    raw = _git(repo, 'worktree', 'list', '--porcelain', '-z', local_only=True)
    matches = []
    for record in raw.split('\0\0'):
        first, *fields = record.split('\0')
        if first.startswith('worktree ') and Path(first[len('worktree '):]) == path:
            matches.append(fields)
    return matches


def _clean_check_config(path):
    # Status can otherwise run arbitrary clean/process filters. Disable them for
    # both checks, so a worktree requiring a filter may be conservatively kept.
    keys = _git(path, 'config', '--null', '--name-only', '--list', local_only=True).split('\0')
    drivers = {key.rsplit('.', 1)[0] for key in keys if key.startswith('filter.')
               and key.rsplit('.', 1)[-1] in {'clean', 'process', 'required'}}
    config = ['--no-replace-objects']
    for driver in sorted(drivers):
        if '=' in driver or '\ufffd' in driver or not driver.isprintable():
            raise WorkspaceError('Cannot safely disable a checkout filter.')
        for override in ('clean=', 'process=', 'required=false'):
            config.extend(('-c', f'{driver}.{override}'))
    return config


def _worktree_status(profile, snapshot, binding):
    repo = _canonical(binding['repo_dir'])
    path = _canonical(binding['worktree'])
    common = _canonical(binding['git_common_dir'])
    git_dir = _canonical(binding['git_dir'])
    nested = 'run_container' in binding
    container = _canonical(binding['run_container']) if nested else path
    if (container.name != snapshot['run_id'] or (nested and path.parent != container)
            or (repo, container.parent) not in _configured_pairs(profile)
            or container.is_relative_to(repo) or repo.is_relative_to(container)
            or git_dir.parent != common / 'worktrees'
            or _identity(repo)[0] != common):
        return 'skipped_unverified'
    matches = _registered_worktree(repo, path)
    if not path.exists():
        return 'skipped_unverified' if matches or git_dir.exists() else 'already_absent'
    if (len(matches) != 1 or any(field.partition(' ')[0] in ('bare', 'prunable') for field in matches[0])
            or not (path / '.git').is_file() or (path / '.git').is_symlink()
            or _identity(path) != (common, git_dir)):
        return 'skipped_unverified'
    if (Path.cwd().resolve().is_relative_to(container)
            or any(field.partition(' ')[0] == 'locked' for field in matches[0])
            or _outstanding_work(snapshot['decisions'])
            or any(p.name.endswith('.lock') or p.name in {
                'MERGE_HEAD', 'REBASE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_START',
                'rebase-apply', 'rebase-merge', 'sequencer',
            } for p in git_dir.iterdir())):
        return 'skipped_busy'

    directory_id = path.stat()
    metadata_id = git_dir.stat()
    config = _clean_check_config(path)
    status = _git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                  '--ignored=matching', '--ignore-submodules=none', local_only=True, config=config)
    index = _git(path, 'ls-files', '-v', '-z', local_only=True, config=config)
    if status or any(row[:1].islower() or row.startswith('S ') for row in index.split('\0')):
        return 'skipped_dirty'

    # Git can remove a clean detached worktree even when it is the only ref
    # retaining commits. Require a shared ref to retain that HEAD. An attached
    # branch already does so, and `worktree remove` does not delete branches.
    if 'detached' in matches[0]:
        head = _git(path, 'rev-parse', '--verify', 'HEAD', local_only=True)
        if not _git(repo, 'for-each-ref', f'--contains={head}', '--count=1', '--format=%(refname)',
                    'refs/heads', 'refs/tags', 'refs/remotes', local_only=True, config=config):
            return 'skipped_unreferenced_head'

    # Cancellation prevents new controlled writers, and the journal check above
    # excludes recorded in-flight work. Arbitrary editors/shells must be stopped
    # by the operator. Recheck identity and let Git recheck for dirt/locks at
    # removal; never force, delete a branch, or fall back to recursive deletion.
    if (_canonical(str(path)) != path or _identity(path) != (common, git_dir)
            or _registered_worktree(repo, path) != matches
            or not samestat(directory_id, path.stat()) or not samestat(metadata_id, git_dir.stat())):
        return 'skipped_unverified'
    _git(repo, 'worktree', 'remove', '--', str(path), local_only=True, config=config)
    if container != path:
        try:
            _canonical(str(container)).rmdir()  # Only a still-empty nested Run directory.
        except (OSError, ValueError, RuntimeError):
            pass
    return 'removed'


def cancel_run(profile_root, run_id, *, reason=None, prune_worktree=False, source='local_cli', expected_revision=None):
    """Commit cancellation first. A skip or failure to recycle cannot undo it."""
    profile = Path(profile_root).expanduser().resolve()
    store = RunStore(profile)
    fenced = expected_revision is not None
    if not fenced:
        expected_revision = store.read(run_id)['revision']
    result = store.cancel(run_id, expected_revision=expected_revision, reason=reason, source=source)
    if not prune_worktree or (fenced and not result['changed']):
        return {**result, 'worktree': {'status': 'not_requested'}}

    worktree = {'status': 'failed'}
    try:
        # Serialize competing cancellation/prune requests in this Profile. A
        # later journal revision may record that an already-started tool exited.
        with store.binding_lock():
            snapshot = store.read(run_id)
            binding = snapshot.get('workspace')
            if binding is None:
                worktree['status'] = 'not_bound'
            elif isinstance(binding, dict):
                if isinstance(path := binding.get('worktree'), str):
                    worktree['path'] = path
                if (terminal_state(snapshot) == 'cancelled'
                        and (snapshot.get('control') or {}).get('execution_allowed') is False):
                    worktree['status'] = _worktree_status(profile, snapshot, binding)
                else:
                    worktree['status'] = 'skipped_unverified'
    except WorkspaceError:
        # Do not expose command output, paths from live configuration or status
        # entries (which can include secret filenames).
        worktree['status'] = 'failed'
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        worktree['status'] = 'skipped_unverified'
    return {**result, 'worktree': worktree}
