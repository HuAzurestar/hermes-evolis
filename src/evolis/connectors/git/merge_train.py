"""Local merge-train operations on exclusively caller-owned detached worktrees."""

import os
import re
import shutil
import subprocess
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

from ...core.config import git_child_env  # noqa: TID252 - relocatable Hermes payload
from .workspace import run_local_git_bytes

__all__ = ['Assembly', 'MergeTrainGitError', 'assemble', 'changed_ranges', 'finalize_version',
           'inspect_commit', 'landing_history',
           'landing_in_history', 'package_version', 'revert', 'TestedLanding', 'verify_landing_tree']


class MergeTrainGitError(ValueError):
    """A precondition, Git operation, or postcondition failed."""


@dataclass(frozen=True)
class Assembly:
    head_sha: str
    conflicts: tuple[str, ...]
    conflict_files: tuple[tuple[str, tuple[str, ...]], ...] = ()


_GIT_CONFIG = (
    'core.hooksPath=' + os.devnull,
    'core.attributesFile=' + os.devnull,
    'core.fsmonitor=false',
    'commit.gpgSign=false',
    'merge.default=text',
    'merge.verifySignatures=false',
    'merge.autoStash=false',
    'rerere.enabled=false',
    'submodule.recurse=false',
    'maintenance.auto=false',
    'gc.auto=0',
)
_OPERATION_STATE = (
    'MERGE_HEAD', 'MERGE_AUTOSTASH', 'CHERRY_PICK_HEAD', 'REVERT_HEAD',
    'rebase-apply', 'rebase-merge', 'sequencer', 'BISECT_START',
)
_AUTHOR_NAME = 'Evolis Merge Train'
_AUTHOR_EMAIL = 'merge-train@evolis.invalid'
_MERGE_PARENT_COUNT = 2
_CONFLICT_STAGES = 3
_HUNK = re.compile(r'^@@ -([0-9]+)(?:,([0-9]+))? \+[0-9]+(?:,[0-9]+)? @@', re.MULTILINE)
_WHOLE_FILE = (0, 2**63 - 1)
_VERSION_LINE = re.compile(rb'(?m)^version[ \t]*=[ \t]*"[0-9][0-9a-z.+-]*"[ \t]*\r?$')
_PROJECT_SECTION = re.compile(rb'(?ms)^\[project\][ \t]*\r?\n(?P<body>.*?)(?=^\[|\Z)')
# The built-in union driver can silently resolve overlapping edits.
_UNION_ATTRIBUTE = '^[ \t\r\v\f]*[^# \t\r\v\f].*[ \t\r\v\f]merge=union([ \t\r\v\f]|$)'


def _git_env() -> dict[str, str]:
    env = git_child_env()
    env.update(
        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
        GIT_NO_REPLACE_OBJECTS='1', GIT_GRAFT_FILE=os.devnull, GIT_OPTIONAL_LOCKS='0',
        GIT_AUTHOR_NAME=_AUTHOR_NAME, GIT_AUTHOR_EMAIL=_AUTHOR_EMAIL,
        GIT_COMMITTER_NAME=_AUTHOR_NAME, GIT_COMMITTER_EMAIL=_AUTHOR_EMAIL,
    )
    return env


class _Worktree:
    def __init__(self, path: Path):
        self.env = _git_env()
        search_path = os.pathsep.join(entry for entry in os.get_exec_path(self.env) if Path(entry).is_absolute())
        executable = shutil.which('git', path=search_path)
        if executable is None or not Path(executable).is_absolute():
            raise MergeTrainGitError('Git is unavailable on the trusted executable search path.')
        self.executable = executable
        self.env['PATH'] = search_path
        self.path = path.resolve()
        if not (self.path / '.git').exists() or Path(self._read('rev-parse', '--show-toplevel')) != self.path:
            raise MergeTrainGitError('Expected the root of a Git worktree.')
        self.git_dir = Path(self._read('rev-parse', '--absolute-git-dir'))
        self._check_config()
        object_format = self._read('rev-parse', '--show-object-format')
        if object_format not in ('sha1', 'sha256'):
            raise MergeTrainGitError('Unsupported Git object format.')
        self.oid_length = 40 if object_format == 'sha1' else 64

    def _run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        options = [arg for setting in _GIT_CONFIG for arg in ('-c', setting)]
        try:
            return run_local_git_bytes(self.path, self.executable, '--no-pager', *options, *args, env=self.env)
        except (OSError, subprocess.SubprocessError):
            pass  # Do not expose raw argv or Git output through exception chaining.
        raise MergeTrainGitError(f'Could not complete Git {args[0]}.')

    def _read(self, *args: str) -> str:
        result = self._run(*args)
        if result.returncode != 0:
            raise MergeTrainGitError(f'Git {args[0]} failed (exit {result.returncode}).')
        return os.fsdecode(result.stdout).rstrip('\n')

    def _check_config(self) -> None:
        keys = self._read('config', '--null', '--name-only', '--list').split('\0')
        if any(key.startswith('filter.') and key.endswith(('.clean', '.smudge', '.process'))
               or key.startswith('merge.') and key.endswith('.driver') for key in keys):
            raise MergeTrainGitError('Worktree configuration must not define external Git filters or merge drivers.')
        attributes = self.path / self._read('rev-parse', '--git-path', 'info/attributes')
        try:
            local_attributes = os.fsdecode(attributes.read_bytes())
        except FileNotFoundError:
            return
        except OSError:
            raise MergeTrainGitError('Could not inspect local Git attributes.') from None
        if re.search(_UNION_ATTRIBUTE, local_attributes, re.MULTILINE):
            raise MergeTrainGitError('The Git union merge attribute is not supported in a merge train.')

    def check_merge_attributes(self, *commits: str) -> None:
        # Check both sides and their ancestry tips before any changes. Git's
        # per-directory attributes can take effect as the checkout advances.
        for sha in dict.fromkeys(commits):
            result = self._run('grep', '--quiet', '--no-recurse-submodules', '--text', '--extended-regexp',
                               '-e', _UNION_ATTRIBUTE, sha, '--', ':(glob,icase)**/.gitattributes')
            if result.returncode == 0:
                raise MergeTrainGitError('The Git union merge attribute is not supported in a merge train.')
            if result.returncode != 1:
                raise MergeTrainGitError(f'Could not inspect tracked Git attributes (exit {result.returncode}).')

    def _has_state(self, marker: str) -> bool:
        path = self.git_dir / marker
        return path.exists() or path.is_symlink()

    def commit(self, sha: str) -> str:
        if not isinstance(sha, str) or len(sha) != self.oid_length or not re.fullmatch(r'[0-9a-f]+', sha):
            raise MergeTrainGitError('Expected a full lowercase Git commit OID.')
        if self._read('rev-parse', '--verify', '--end-of-options', f'{sha}^{{commit}}') != sha:
            raise MergeTrainGitError('The supplied OID must identify a commit directly.')
        return sha

    def clean_head(self) -> str:
        detached = self._run('symbolic-ref', '--quiet', 'HEAD')
        if detached.returncode != 1:
            raise MergeTrainGitError('Expected a detached Git HEAD.')
        if any(self._has_state(marker) for marker in _OPERATION_STATE):
            raise MergeTrainGitError('The Git worktree already has an operation in progress.')
        self._check_index()
        if self._read('status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching',
                      '--ignore-submodules=dirty'):
            raise MergeTrainGitError('Expected a clean Git worktree, without untracked or ignored files.')
        return self.commit(self._read('rev-parse', '--verify', 'HEAD'))

    def _check_index(self) -> None:
        entries = self._read('ls-files', '-v', '--stage', '-z').split('\0')
        for entry in filter(None, entries):
            if entry[0].islower() or entry[0] == 'S':
                raise MergeTrainGitError('The Git index must not hide changes with skip-worktree or assume-unchanged.')
            # Status must not inspect nested repos that have their own config and filters.
            mode_and_oid, _, name = entry.partition('\t')
            if mode_and_oid[2:].startswith('160000 ') and (self.path / name / '.git').exists():
                raise MergeTrainGitError('Expected a worktree without initialized submodules.')

    def parents(self, sha: str) -> tuple[str, ...]:
        # Read the commit headers, not the traversal view (which may be shallow).
        headers = self._read('cat-file', 'commit', sha).partition('\n\n')[0]
        return tuple(line.removeprefix('parent ') for line in headers.split('\n') if line.startswith('parent '))

    def is_ancestor(self, sha: str, tip: str) -> bool:
        result = self._run('merge-base', '--is-ancestor', sha, tip)
        if result.returncode not in (0, 1):
            raise MergeTrainGitError(f'Git merge-base failed (exit {result.returncode}).')
        return result.returncode == 0

    def _keep_packaging_version(self) -> bool:
        records = self._read('ls-files', '--unmerged', '-z').split('\0')[:-1]
        stages = [record.split('\t', 1) for record in records]
        if [row[1] for row in stages] != ['pyproject.toml'] * _CONFLICT_STAGES:
            return False
        modes = {row[0].split()[0] for row in stages}
        if modes not in ({'100644'}, {'100755'}):
            return False
        normalized: list[bytes] = []
        for stage in range(1, _CONFLICT_STAGES + 1):
            blob = self._run('show', f':{stage}:pyproject.toml')
            if blob.returncode != 0:
                return False
            try:
                start, end = _project_version_span(blob.stdout)
            except MergeTrainGitError:
                return False
            normalized.append(blob.stdout[:start] + b'__TRAIN_VERSION__' + blob.stdout[end:])
        if len(set(normalized)) != 1:
            return False
        self._read('restore', '--ours', '--worktree', '--', 'pyproject.toml')
        self._read('add', '--', 'pyproject.toml')
        self._read('commit', '--no-edit')
        return True

    def apply(self, previous: str, marker: str, *args: str,
              keep_packaging_version: bool = False) -> tuple[str, ...]:
        """Return conflict paths only after the unmerged operation was safely aborted."""
        result = self._run(*args)
        if result.returncode == 0:
            return ()
        operation = args[0]
        if self._has_state(marker):
            index = self._read('ls-files', '--unmerged', '-z').split('\0')[:-1]
            if self._read('rev-parse', '--verify', 'HEAD') != previous:
                raise MergeTrainGitError(f'HEAD changed during failed Git {operation}; refusing to abort.')
            if result.returncode == 1 and index and keep_packaging_version and self._keep_packaging_version():
                return ()
            self._read(operation, '--abort')
            if self.clean_head() != previous:
                raise MergeTrainGitError(f'Git {operation} abort did not restore the prior HEAD.')
            if result.returncode == 1 and index:
                return tuple(sorted({entry.split('\t', 1)[1] for entry in index}))
        raise MergeTrainGitError(f'Git {operation} failed (exit {result.returncode}).')


def assemble(path: Path, base_sha: str, heads: tuple[str, ...], *, keep_packaging_version: bool = False) -> Assembly:
    """Append no-ff merges in order, skipping only conflicts Git can cleanly abort.

    Earlier successful merges remain if a later operation fails. Already included
    heads are no-ops. The caller must not share or concurrently use this worktree.
    """
    worktree = _Worktree(path)
    base = worktree.commit(base_sha)
    candidates = tuple(worktree.commit(head) for head in heads)
    tip = worktree.clean_head()
    if tip != base:
        raise MergeTrainGitError('Detached HEAD does not match the pinned assembly base.')
    worktree.check_merge_attributes(base, *candidates)
    conflicts = []
    conflict_files = []
    for head in candidates:
        paths = worktree.apply(tip, 'MERGE_HEAD', 'merge', '--no-ff', '--no-edit', '--no-overwrite-ignore',
                               '--strategy=ort', '--', head, keep_packaging_version=keep_packaging_version)
        if paths:
            conflicts.append(head)
            conflict_files.append((head, paths))
            continue
        merged = worktree.clean_head()
        if merged == tip and worktree.is_ancestor(head, tip):
            continue
        if worktree.parents(merged) != (tip, head):
            raise MergeTrainGitError('Git merge did not produce the expected two-parent commit.')
        tip = merged
    return Assembly(tip, tuple(conflicts), tuple(conflict_files))


def revert(path: Path, merge_sha: str) -> str:
    """Revert an ancestor merge against its first parent at the current detached tip."""
    worktree = _Worktree(path)
    target = worktree.commit(merge_sha)
    tip = worktree.clean_head()
    parents = worktree.parents(target)
    if len(parents) != _MERGE_PARENT_COUNT or not worktree.is_ancestor(target, tip):
        raise MergeTrainGitError('Expected a two-parent merge in the detached HEAD history.')
    worktree.check_merge_attributes(tip, target, parents[0])
    if worktree.apply(tip, 'REVERT_HEAD', 'revert', '--no-edit', '--strategy=ort', '-m', '1', '--', target):
        raise MergeTrainGitError('Git revert conflicted and was aborted.')
    reverted = worktree.clean_head()
    if worktree.parents(reverted) != (tip,):
        raise MergeTrainGitError('Git revert did not produce a commit on the original tip.')
    return reverted


def _version_only(worktree: _Worktree, before: str, after: str) -> bool:
    normalized = []
    for sha in (before, after):
        result = worktree._run('cat-file', 'blob', sha)
        if result.returncode:
            return False
        try:
            first, last = _project_version_span(result.stdout)
        except MergeTrainGitError:
            return False
        normalized.append(result.stdout[:first] + b'<version>' + result.stdout[last:])
    return normalized[0] == normalized[1]


def _file_ranges(worktree: _Worktree, base: str, head: str, record: str, path: str) -> tuple[tuple[int, int], ...]:
    old_mode, new_mode, old_blob, new_blob, status = record.removeprefix(':').split()
    if status != 'M' or old_mode != new_mode or old_mode not in {'100644', '100755'}:
        return (_WHOLE_FILE,)
    if path == 'pyproject.toml' and _version_only(worktree, old_blob, new_blob):
        return ()
    diff = worktree._read('diff', '--no-color', '--no-ext-diff', '--no-textconv', '--unified=0',
                          '--no-renames', base, head, '--', f':(top,literal){path}')
    hunks = ((int(first), int(count) if count else 1) for first, count in _HUNK.findall(diff))
    return tuple((first, first + max(0, count - 1)) for first, count in hunks) or (_WHOLE_FILE,)


def _history_ranges(repo: _Worktree, fork: str, tip: str, record: bytes, name: bytes) -> tuple[tuple[int, int], ...]:
    old_mode, new_mode, _, _, status = record.removeprefix(b':').split()
    if status != b'M' or old_mode != new_mode or old_mode not in {b'100644', b'100755'}:
        return (_WHOLE_FILE,)
    diff = repo._read('diff', '--no-color', '--no-ext-diff', '--no-textconv', '--unified=0',
                      '--no-renames', '--diff-algorithm=myers', '--no-indent-heuristic', fork, tip,
                      '--', f':(top,literal){os.fsdecode(name)}')
    # An insertion at a boundary can conflict with either adjacent old line.
    hunks = tuple((int(first), int(first) + max(0, int(count or '1') - 1) + (count == '0'))
                  for first, count in _HUNK.findall(diff))
    return hunks or (_WHOLE_FILE,)


@dataclass(frozen=True)
class LandingHistory:
    method: str
    landing_sha: str | None = None


def _raw_delta(repo: _Worktree, before: str, after: str) -> dict[bytes, bytes]:
    result = repo._run('diff-tree', '-r', '--raw', '-z', '--no-renames', '--no-abbrev', before, after, '--')
    if result.returncode:
        raise MergeTrainGitError('Exact Git tree delta is unavailable.')
    rows = result.stdout.split(b'\0')[:-1]
    return dict(zip(rows[1::2], rows[::2], strict=True))


def _substantive_delta(repo: _Worktree, before: str, after: str) -> dict[bytes, bytes]:
    delta = _raw_delta(repo, before, after)
    change = delta.get(b'pyproject.toml', b'').split()
    if (change and change[0][1:] == change[1] and change[1] in (b'100644', b'100755')
            and _version_only(repo, change[2].decode('ascii'), change[3].decode('ascii'))):
        del delta[b'pyproject.toml']
    return delta


_HISTORY_LIMIT = 128


def _ancestral_landing(repo: _Worktree, source: str, target: str, parent: str) -> LandingHistory:
    history = repo._read('rev-list', '--first-parent', f'--max-count={_HISTORY_LIMIT + 1}', target).splitlines()
    history.reverse()
    landing = bisect_left(history, True, key=lambda sha: repo.is_ancestor(source, sha))
    commit = history[landing]
    parents = repo.parents(commit)
    if commit == source:
        return LandingHistory('source_ancestor', commit)
    if not parents or repo.is_ancestor(source, parents[0]):
        return LandingHistory('history_limit')
    previous = parents[0]
    fork = repo._read('merge-base', '--all', parent, previous).splitlines()
    if len(fork) != 1:
        return LandingHistory('ambiguous_history')
    delivery = _substantive_delta(repo, fork[0], source)
    if not delivery or not delivery.keys().isdisjoint(_substantive_delta(repo, source, commit)):
        return LandingHistory('unverified_ancestral_merge')
    return LandingHistory('source_ancestor', commit)


def landing_history(path: Path, source: str, target: str) -> LandingHistory:
    """Prove delivery history, not patch-id similarity or mere non-ancestry."""
    repo = _Worktree(path)
    repo.commit(source)
    repo.commit(target)
    if repo._read('rev-parse', '--is-shallow-repository') != 'false':
        return LandingHistory('incomplete_history')
    parents = repo.parents(source)
    if len(parents) != 1:
        return LandingHistory('nonlinear_source')
    parent = parents[0]
    if repo.is_ancestor(source, target):
        return _ancestral_landing(repo, source, target, parent)
    return _rewritten_landing(repo, source, target, parent)


def _rewritten_landing(repo: _Worktree, source: str, target: str, parent: str) -> LandingHistory:
    forks = repo._read('merge-base', '--all', parent, target).splitlines()
    if len(forks) != 1:
        return LandingHistory('ambiguous_history')
    fork = forks[0]
    delivery = _substantive_delta(repo, fork, source)
    if not delivery:
        return LandingHistory('empty_delivery')
    commits = repo._read('rev-list', '--first-parent', f'--max-count={_HISTORY_LIMIT + 1}', target,
                         '^' + fork).splitlines()
    if len(commits) > _HISTORY_LIMIT:
        return LandingHistory('history_limit')
    return _match_history(repo, source, (fork, target), commits, delivery)


def _match_history(repo: _Worktree, source: str, bounds: tuple[str, str], commits: list[str],
                   delivery: dict[bytes, bytes]) -> LandingHistory:
    fork, target = bounds
    source_ranges = {name: _history_ranges(repo, fork, source, record, name) for name, record in delivery.items()}
    overlap = False
    previous = fork
    exact = []
    for commit in reversed(commits):
        if repo.parents(commit)[:1] != (previous,):
            return LandingHistory('ambiguous_history')
        delta = _substantive_delta(repo, previous, commit)
        if delta == delivery:
            exact.append(commit)
        if not overlap and not delivery.keys().isdisjoint(delta):
            overlap = _overlaps_at(repo, fork, commit, source_ranges)
        previous = commit
    if len(exact) == 1 and delivery.keys().isdisjoint(_substantive_delta(repo, source, target)):
        return LandingHistory('equivalent_tree_delta', exact[0])
    if overlap or _overlaps_at(repo, fork, target, source_ranges):
        return LandingHistory('overlapping_history')
    return LandingHistory('disjoint_delivery_history')


def _overlaps_at(repo: _Worktree, fork: str, tip: str,
                 source_ranges: dict[bytes, tuple[tuple[int, int], ...]]) -> bool:
    # Compare snapshots in the same fork coordinates, not adjacent commit hunks
    # whose line numbers can shift. An overlap observed then reverted still blocks.
    delta = _substantive_delta(repo, fork, tip)
    return any(max(first, start) <= min(last, end)
               for name in source_ranges.keys() & delta.keys()
               for first, last in source_ranges[name]
               for start, end in _history_ranges(repo, fork, tip, delta[name], name))


def landing_in_history(path: Path, landing: str, target: str) -> bool:
    repo = _Worktree(path)
    return repo.is_ancestor(repo.commit(landing), repo.commit(target))


@dataclass(frozen=True)
class TestedLanding:
    merge: str
    base: str
    tree: str
    head: str


def verify_landing_tree(path: Path, target: str, facts: TestedLanding) -> bool:
    repo = _Worktree(path)
    repo.commit(facts.merge)
    repo.commit(facts.base)
    repo.commit(facts.head)
    if not re.fullmatch(r'[0-9a-f]{40}', facts.tree) or not repo.is_ancestor(facts.merge, repo.commit(target)):
        return False
    # Native receipts name the tested base and head. A squash has only the base parent.
    return (repo.parents(facts.merge) in {(facts.base,), (facts.base, facts.head)}
            and repo._read('rev-parse', facts.merge + '^{tree}') == facts.tree
            and repo._read('rev-parse', facts.head + '^{tree}') == facts.tree)


def changed_ranges(path: Path, head: str) -> tuple[tuple[str, int, int, str], ...]:
    """Return first-parent source spans with old blob identities, not working-tree data."""
    worktree = _Worktree(path)
    head = worktree.commit(head)
    parents = worktree.parents(head)
    if not parents:
        raise MergeTrainGitError('Train source needs a parent to compute its change ranges.')
    base = worktree.commit(parents[0])
    records = worktree._read('diff', '--raw', '-z', '--no-renames', '--no-abbrev', base, head, '--').split('\0')[:-1]
    return tuple((name, first, last, record.split()[2])
                 for record, name in zip(records[::2], records[1::2], strict=True)
                 for first, last in _file_ranges(worktree, base, head, record, name))


def _project_version_span(content: bytes) -> tuple[int, int]:
    sections = list(_PROJECT_SECTION.finditer(content))
    if len(sections) != 1:
        raise MergeTrainGitError('Expected a single canonical [project] table.')
    start, end = sections[0].span('body')
    lines = list(_VERSION_LINE.finditer(content, start, end))
    if len(lines) != 1:
        raise MergeTrainGitError('Expected one canonical project version line.')
    return lines[0].span()


def package_version(path: Path, sha: str) -> str:
    tree = _Worktree(path)
    data = tree._read('show', f'{tree.commit(sha)}:pyproject.toml').encode('utf-8')
    start, end = _project_version_span(data)
    return data[start:end].split(b'"')[1].decode('ascii')


def inspect_commit(path: Path, sha: str) -> tuple[str, str, tuple[str, ...]]:
    """Require a clean detached cursor and inspect raw ancestry, not shallow traversal."""
    tree = _Worktree(path)
    tip = tree.clean_head()
    return tip, tree._read('rev-parse', tree.commit(sha) + '^{tree}'), tree.parents(sha)


def finalize_version(path: Path, version: str) -> str:
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.[1-9][0-9]*)?', version):
        raise MergeTrainGitError('Expected a stable or preview package version.')
    tree = _Worktree(path)
    before = tree.clean_head()
    manifest = tree.path / 'pyproject.toml'
    if manifest.is_symlink() or not manifest.is_file():
        raise MergeTrainGitError('Expected a regular pyproject.toml.')
    data = manifest.read_bytes()
    start, end = _project_version_span(data)
    if data[start:end].split(b'"')[1] == version.encode('ascii'):
        return before
    line = f'version = "{version}"'.encode('ascii')
    if data[start:end].endswith(b'\r'):
        line += b'\r'
    manifest.write_bytes(data[:start] + line + data[end:])
    tree._read('add', '--', 'pyproject.toml')
    tree._read('commit', '-m', f'Set promotion version {version}', '--', 'pyproject.toml')
    return tree.clean_head()
