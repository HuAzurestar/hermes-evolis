"""Consume a prepared train dispatch in a claimed native promotion run."""

import re
from pathlib import Path
from typing import Any

from ...connectors.git.workspace import WorkspaceError, run_git  # noqa: TID252 - relocatable Hermes payload
from ...connectors.multica.multica_intake import binding  # noqa: TID252 - relocatable Hermes payload
from ...core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ...storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_dispatch import DispatchIndex  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ...train import promotion as native  # noqa: TID252 - relocatable Hermes payload
from ..merge_train import dispatch  # noqa: TID252 - relocatable Hermes payload
from ..merge_train.fleet import Fleet  # noqa: TID252 - relocatable Hermes payload
from .release_policy import REPO

__all__ = ['check_revision', 'check_sources', 'draft_matches', 'guard_train_claim', 'prepare_arguments',
           'prepare_selected', 'reconcile_publish',
           'train_approval_details', 'train_approval_scope', 'train_changelog', 'validate_train_head']

_ID = re.compile('[a-f0-9]{32}')
_TARGET = 'develop'


def _current(root: Path, pack_id: str) -> tuple[DispatchIndex, dict[str, Any]]:
    database = Database.for_profile(root)
    index = DispatchIndex(database)
    row = index.current(_TARGET)
    if row is None or row['pack_id'] != pack_id or row['phase'] != 'pending_promotion':
        raise WorkspaceError('No matching train dispatch is pending for develop')
    fleet = Fleet(QueueStorage(database, _TARGET)).read()
    if fleet.revision != row['queue_revision'] or fleet.state.paused:
        raise WorkspaceError('Train queue or pause state changed after dispatch')
    return index, row


def _switch(cwd: Path, branch: str, head: str) -> None:
    if run_git(cwd, 'status', '--porcelain', local_only=True):
        raise WorkspaceError('Train promotion requires a clean Run worktree')
    actual = run_git(cwd, 'rev-parse', '--verify', '--end-of-options', head + '^{commit}', local_only=True)
    if actual != head:
        raise WorkspaceError('The exact prepared train commit is unavailable in the Run repository')
    if run_git(cwd, 'branch', '--list', branch, local_only=True):
        if run_git(cwd, 'branch', '--show-current', local_only=True) != branch or run_git(
            cwd, 'rev-parse', 'HEAD', local_only=True,
        ) != head:
            raise WorkspaceError('The reserved promotion branch belongs to another candidate')
        return
    run_git(cwd, 'switch', '-c', branch, head, local_only=True)


def _describe(root: Path, source: dict[str, Any]) -> dict[str, Any]:
    row = RunStore(root).read(source['run_id'])
    item = binding(row) or {}
    issue = str(item.get('identifier') or '')
    summary = ' '.join(str(row.get('summary') or '').split())[:100].replace('@', '＠')
    summary = re.sub(r'([\\`*_[\]<>])', r'\\\1', summary)
    return {**source, 'issue': issue if re.fullmatch(r'[A-Z0-9]{1,64}-[1-9][0-9]{0,19}', issue) else '',
            'summary': summary}


def _bind_train(root: Path, run_id: str, cwd: Path, args: dict, authorize) -> dict:
    pack_id, anchor = args['pack_id'], args['anchor']
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in (pack_id, anchor, run_id)):
        raise WorkspaceError('Train promotion requires an exact pack ID and an issue-bound source Run')
    index, manifest = _current(root, pack_id)
    owner = manifest.get('promotion_run_id')
    if owner and owner != run_id:
        raise WorkspaceError('This dispatch already belongs to another promotion Run')
    if not owner and 'pack_checkout' not in manifest and dispatch.requires_native_pack(manifest):
        raise WorkspaceError('native_pack_required')
    source_ids = tuple(source['run_id'] for source in manifest['sources'])
    if anchor not in source_ids:
        raise WorkspaceError('The issue-bound source Run is not in this dispatched train')
    scope = _claim(root, index, manifest, (run_id, anchor), authorize)
    train_sources = [_describe(root, source) for source in manifest['sources']]
    branch = f'release-promote-develop-train-{pack_id}'
    _switch(cwd, branch, manifest['head_sha'])
    return _plan(manifest, scope, train_sources, branch)


def _claim(root, index, manifest, identity, authorize):
    run_id, anchor = identity
    pack_id = manifest['pack_id']
    scope: dict = {}
    if 'pack_checkout' in manifest:
        if 'single' in manifest:
            raise WorkspaceError('Ambiguous train proof')
        scope['native'] = native.validate(root, index, manifest, run_id, anchor)
    elif 'single' in manifest or not manifest.get('promotion_run_id'):
        scope['single'] = native.single_scope(root, manifest, run_id, anchor)
    try:
        dispatch.check_dispatch_live(root, manifest, tuple(s['run_id'] for s in manifest['sources']))
        authorize()
        if 'single' in scope:
            def unchanged():
                current = native.single_scope(root, manifest, run_id, anchor)
                authorize()
                return current == scope['single']
            index.bind(_TARGET, pack_id, run_id, expected=manifest, recheck=unchanged)
        elif scope:
            def recheck():
                current = native.validate(root, index, manifest, run_id, anchor)
                authorize()
                return current == scope['native']
            index.bind(_TARGET, pack_id, run_id, expected=manifest, recheck=recheck)
        else:
            index.bind(_TARGET, pack_id, run_id)
    except QueueChanged as exc:
        raise WorkspaceError(str(exc)) from exc
    return scope


def _plan(manifest, scope, train_sources, branch):
    first = train_sources[0]
    pack_id = manifest['pack_id']
    return {'ready': True, 'repository': REPO, 'branch': branch, 'source_branch': first['branch'],
            'source_sha': first['head_sha'], 'source_tag': first['tag'], 'base_branch': _TARGET,
            'base_sha': manifest['base_sha'], 'version': manifest['version'], 'alias': 'preview', 'conflicts': [],
            'train': {**scope, 'pack_id': pack_id, 'sources': train_sources, 'ejected': manifest['ejected'],
                      'ejection_reasons': manifest.get('ejection_reasons', {}),
                      'head_sha': manifest['head_sha'], 'tree_sha': manifest['tree_sha']}}


def draft_matches(plan, revisions, pr):
    train = plan.get('train', {})
    return (not revisions and 'native' not in train and 'single' not in train) or pr.get('draft') is True


def reconcile_publish(snapshot, facts, *, draft=False, remote=None):
    native.reconcile_publish(snapshot, facts, draft=draft, remote=remote)


def prepare_arguments(pinned_run):
    return ({'target'}, {'target', 'train_pack_id'}) if pinned_run else (
        {'source_branch', 'target'}, {'source_run_id', 'target'},
    )


def prepare_selected(cwd, args, context, prepare_legacy):
    if 'train_pack_id' not in args:
        root, _, anchor, _ = context
        if root is not None and anchor and args.get('target') == _TARGET:
            active = DispatchIndex(Database.for_profile(root)).current(_TARGET)
            if active and any(s['run_id'] == anchor for s in active['sources']):
                raise WorkspaceError('Reserved source requires its exact train_pack_id')
        return prepare_legacy()
    if args['target'] != _TARGET:
        raise WorkspaceError('Stable promotion uses the existing single-car native workflow')
    root, run_id, anchor, authorize = context
    return _bind_train(root, run_id, cwd, {'pack_id': args['train_pack_id'], 'anchor': anchor}, authorize)


def guard_train_claim(root: Path, snapshot: dict, plan: dict, authorize):
    train = plan.get('train')
    if train is None:
        return plan, authorize
    index = DispatchIndex(Database.for_profile(root))
    if outcome := index.outcome(train['pack_id']):
        if outcome.get('promotion_run_id') != snapshot['run_id']:
            raise WorkspaceError('The posted train receipt belongs to another promotion')
        return plan, _deny_finished

    def check_owner():
        _, row = _current(root, train['pack_id'])
        if row.get('promotion_run_id') != snapshot['run_id']:
            raise WorkspaceError('This promotion does not own the train dispatch')
        if 'native' in train or 'pack_checkout' in row or 'single' in train or 'single' in row:
            native.validate_plan(root, index, row, snapshot['run_id'], plan)

    def check(**kwargs):
        check_owner()
        if 'native' in train and kwargs.get('reserve') and kwargs.get('write_key', '').startswith(('push:', 'draft:')):
            kwargs['push_scope'] = native.publish_scope(plan)
        return authorize(**kwargs)

    check_owner()
    return plan, check


def _deny_finished(**_kwargs):
    raise WorkspaceError('The train already has a recorded landing outcome; only readback is allowed')


def check_revision(plan, revisions):
    if revisions and 'train' in plan:
        raise WorkspaceError('A revised train needs a newly prepared and dispatched pack. Cancel the unpublished '
                             'promotion and use train release --confirm release-cancelled at the current revision.')
    return revisions


def check_sources(cwd, plan, remote, tag_commit):
    sources = plan.get('train', {}).get('sources') or [dict(head_sha=plan['source_sha'], tag=plan['source_tag'],
                                                          branch=plan['source_branch'])]
    for source in sources:
        sha = source['head_sha']
        same_tag = tag_commit(cwd, source['tag']) == sha
        current = plan['base_branch'] == 'main' or remote(cwd, f"refs/heads/{source['branch']}") == sha
        if not same_tag or not current:
            raise WorkspaceError('Published source identity changed.')


def validate_train_head(cwd: Path, plan: dict, head: str) -> None:
    train = plan.get('train')
    if train and (train['head_sha'] != head or train['tree_sha'] != run_git(
        cwd, 'rev-parse', head + '^{tree}', local_only=True,
    )):
        raise WorkspaceError('The candidate is not the exact prepared train commit and tree')


def train_changelog(facts: dict) -> str:
    train = facts.get('train')
    if not train:
        return f'Source release `{facts["source_tag"]}`; tested tree `{facts["tree_sha"]}`. Merge commit only.'
    cars = '\n'.join(f'- {row["issue"] or row["run_id"]}: `{row["tag"]}` — {row["summary"]}'
                     for row in train['sources'])
    reasons = train.get('ejection_reasons', {})
    rejected = '\n'.join(f'- {run_id}: {reasons.get(run_id, "see train evidence")}'
                         for run_id in train['ejected']) or 'none'
    return (f'Train `{train["pack_id"]}`; tested tree `{facts["tree_sha"]}`. Merge commit only.\n\n'
            f'Changelog:\n{cars}\n\nEjected during isolated verification:\n{rejected}')


def train_approval_details(facts: dict, action: str) -> str:
    if 'train' not in facts:
        return ''
    rollback = (' If the fixed-tag installation smoke fails after this merge, authorize an automatic '
                'create-only rollback Draft. This does not authorize its merge.') if action == 'merge' else ''
    pack = facts['train'].get('native')
    origin = (f"\nNative Pack `{pack['pack_checkout']['run_id']}`; manifest `{pack['manifest_digest']}`; "
              f"issue-bound source `{pack['anchor']}`; trigger `{pack['trigger_id']}`.") if pack else ''
    return '\n\n' + train_changelog(facts) + origin + rollback


def train_approval_scope(facts: dict, action: str) -> dict:
    scope = {key: facts[key] for key in ('repository', 'base_branch', 'base_sha', 'branch', 'head_sha', 'tree_sha')}
    if 'train' in facts:
        scope['train'] = facts['train']
        if action == 'merge':
            scope['rollback_on_failed_fixed_tag_smoke'] = 'create_draft_only'
    return scope
