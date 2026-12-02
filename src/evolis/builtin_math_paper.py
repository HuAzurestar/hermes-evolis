"""Preflight and human PDF review rules; no dispatch or merge authority."""

from datetime import datetime
from pathlib import PurePosixPath
import json
import re

from .builtin_development import _read, configured_roles
from .builtin_collaboration import _context
from .development_delivery import _issue_row
from .github_delivery import _comments
from .math_git_identity import IDENTITY, ROLES as ROLE_ORDER, planned_identity
from .multica_intake import _repo, _uuid
from .workspace import WorkspaceError

WORKFLOW = 'math-paper'
PLAN = 'evolis_math_paper_plan'
_HEAD = re.compile(r'[0-9a-f]{40}')
_WINDOWS_DEVICE = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.I)
REVISION_REASON_MAX = 4000
_REVISIONS = {'proof': ROLE_ORDER, 'writing': ROLE_ORDER[1:],
              'layout': ROLE_ORDER[1:], 'latex': ROLE_ORDER[1:]}


def _portable_path(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        return False
    forbidden = '<>:"\\|?*'
    parts = value.split('/')
    return (all(part not in ('', '.', '..') and not part.endswith((' ', '.'))
                and not _WINDOWS_DEVICE.fullmatch(part.split('.')[0].rstrip()) for part in parts)
            and all(c not in forbidden and c.isprintable() for c in value)
            and not PurePosixPath(value).is_absolute())


def preflight(root, snapshot, policy):
    """Validate all three bindings together before any remote task is launched.

    The dispatcher must use the verified paper issue binding, not the issue
    describing implementation of the workflow. Platforms in role config are
    preferences, not proof of the runtime that actually executed a task.
    """
    if snapshot['definition']['id'] != WORKFLOW:
        raise WorkspaceError('Math-paper preflight requires a math-paper Run.')
    bound, roles = configured_roles(root, snapshot)
    if not all(role in roles for role in ROLE_ORDER):
        raise WorkspaceError('Configure lean, writer and pdf-builder Multica roles.')
    assignments = {role: roles[role] for role in ROLE_ORDER}
    if len({row['agent_id'] for row in assignments.values()}) != len(ROLE_ORDER):
        raise WorkspaceError('Math-paper roles must be assigned to three distinct Agents.')

    if (not isinstance(policy, dict) or policy.keys() != {'repository', 'lean_dir', 'tex_entry'}
            or not _repo(repo := policy['repository']) or not _repo(bound.get('repository'))
            or repo.casefold() != bound['repository'].casefold()):
        raise WorkspaceError('Math-paper repository must match the verified Multica scope.')
    lean_dir, tex_entry = policy['lean_dir'], policy['tex_entry']
    if ((lean_dir != '.' and not _portable_path(lean_dir)) or not _portable_path(tex_entry)
            or PurePosixPath(tex_entry).suffix != '.tex'):
        raise WorkspaceError('Use repository-relative Lean and LaTeX paths with a .tex entry point.')

    return {'workspace_id': bound['workspace_id'], 'issue_id': bound['issue_id'],
            'repository': bound['repository'], 'lean_dir': lean_dir, 'tex_entry': tex_entry,
            'roles': {role: {'stage': stage, 'agent_id': row['agent_id'],
                             **({'platform': row['platform']} if 'platform' in row else {})}
                      for stage, (role, row) in enumerate(assignments.items(), start=1)}}


def configured_plan(root, snapshot, cwd):
    """Resolve a paper plan from operator config and re-read its bound parent."""
    if cwd is None:
        raise WorkspaceError('A math-paper plan requires the bound Git worktree.')
    from .workflow_config import frozen
    resolved = frozen(snapshot)
    config = ({key: resolved.get(key) for key in ('repository', 'lean_dir', 'tex_entry', 'reviewer_id')}
              if resolved else _read(root / 'evolis' / f'{WORKFLOW}.json'))
    reviewer_id = config.get('reviewer_id')
    if not _uuid(reviewer_id):
        raise WorkspaceError('Configure an authorized human PDF reviewer.')
    plan = preflight(root, snapshot, {k: v for k, v in config.items() if k != 'reviewer_id'})
    if reviewer_id in {row['agent_id'] for row in plan['roles'].values()}:
        raise WorkspaceError('The PDF reviewer cannot be one of the three role Agents.')
    bound, command = _context(root, snapshot, cwd, plan['repository'])
    _issue_row(command, cwd, bound)
    return {**plan, 'reviewer_id': reviewer_id}


def execute_plan(root, snapshot, cwd, args):
    if args:
        raise WorkspaceError('Math-paper planning reads only operator configuration; use empty arguments.')
    plan = configured_plan(root, snapshot, cwd)
    # Freeze optional host-side acceptance policy, also used to reconstruct
    # existing v1 child descriptions. Never source it from recipient reports.
    return {**plan, IDENTITY: planned_identity(root, plan['repository']), 'ready': True}


def review_identity(candidate):
    """Build the identity from verified PR and attachment readback, not task prose."""
    ids = ('workspace_id', 'issue_id', 'comment_id', 'attachment_id')
    repository, number, head = (candidate.get(k) for k in ('repository', 'pr_number', 'head_sha'))
    if (not all(_uuid(candidate.get(key)) for key in ids) or not _repo(repository)
            or type(number) is not int or number <= 0
            or not isinstance(head, str) or not _HEAD.fullmatch(head)):
        raise WorkspaceError('Review requires a verified paper issue, PR head and PDF attachment.')
    return {**{key: candidate[key] for key in ids}, 'repository': repository.casefold(),
            'pr_number': number, 'head_sha': head}


def review_outcome(candidate, decision, *, reviewer_id):
    """Interpret an authenticated decision on the current artifact.

    The caller must supply a committed, provider-authenticated human decision
    and live readback of the candidate, never a Task's self-reported metadata.
    The result only routes review; even an approval does not merge anything.
    """
    identity = review_identity(candidate)
    if not _uuid(reviewer_id):
        raise WorkspaceError('Configure an authorized human PDF reviewer.')
    if decision is None:
        return {'state': 'in_review', 'identity': identity}
    if (not isinstance(decision, dict) or decision.get('author_type') != 'member'
            or decision.get('author_id') != reviewer_id):
        raise WorkspaceError('Only the designated human reviewer can decide.')
    # Strict comparison avoids True == 1 and refuses stale attachments even
    # when the same PR commit was used for a second compilation.
    claimed = decision.get('identity')
    if not isinstance(claimed, dict) or claimed.keys() != identity.keys() or any(
            type(claimed[key]) is not type(value) or claimed[key] != value for key, value in identity.items()):
        raise WorkspaceError('Decision does not cover the current PDF artifact.')
    verdict = decision.get('verdict')
    common = {'author_type', 'author_id', 'identity', 'verdict'}
    if verdict == 'approve' and decision.keys() == common:
        return {'state': 'approved', 'identity': identity}
    reason, category = decision.get('reason'), decision.get('category')
    if (verdict != 'revise' or decision.keys() != common | {'reason', 'category'}
            or not isinstance(category, str) or category not in _REVISIONS
            or not isinstance(reason, str) or not reason.strip() or len(reason) > REVISION_REASON_MAX):
        raise WorkspaceError('Revision requires a supported category and a reason.')
    return {'state': 'revision_required', 'identity': identity, 'restart_roles': list(_REVISIONS[category]),
            'reason': reason.strip()}


def _unique_json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate keys in PDF decision.')
    return obj


def _decision_order(row):
    try:
        stamp = row['created_at']
        time = datetime.fromisoformat(stamp.removesuffix('Z') + '+00:00' if stamp.endswith('Z') else stamp)
        if time.utcoffset() is not None:
            return time
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    raise WorkspaceError('Cannot identify the latest human reply; a fresh, unambiguous decision is required.')


def read_review(root, snapshot, cwd, candidate, *, reviewer_id, decision_comment_id=None):
    """Read one explicit human decision; never infer approval from a thread.

    The caller supplies an independently verified live PR/PDF candidate and
    the designated reviewer from operator-owned configuration. This adapter
    authenticates the selected decision via the bound Multica thread and
    refuses a reply that the designated reviewer has since superseded.
    """
    if snapshot['definition']['id'] != WORKFLOW or cwd is None:
        raise WorkspaceError('PDF review requires a Git-backed math-paper Run.')
    pending = review_outcome(candidate, None, reviewer_id=reviewer_id)
    identity = pending['identity']
    issue, command = _context(root, snapshot, cwd, identity['repository'])
    if (any(issue[k] != identity[k] for k in ('workspace_id', 'issue_id'))
            or issue.get('repository', '').casefold() != identity['repository']):
        raise WorkspaceError('PDF candidate is outside the bound paper issue.')
    _issue_row(command, cwd, issue)
    if decision_comment_id is None:
        return pending
    if not _uuid(decision_comment_id):
        raise WorkspaceError('Expected the exact Multica decision comment ID.')

    pdf_comment = identity['comment_id']
    thread = _comments(command, cwd, issue, '--thread', pdf_comment, '--full')
    anchors = [row for row in thread if row['id'] == pdf_comment]
    matches = [row for row in thread if row['id'] == decision_comment_id]
    if (len(anchors) != 1 or len(matches) != 1 or decision_comment_id == pdf_comment
            or matches[0].get('parent_id') != pdf_comment):
        raise WorkspaceError('Decision must be a unique direct reply to the current PDF comment.')
    row = matches[0]
    def is_human_reply(entry):
        return (entry.get('parent_id') == pdf_comment and entry.get('author_type') == 'member'
                and entry.get('author_id') == reviewer_id and entry.get('source_task_id') is None)

    if not is_human_reply(row):
        raise WorkspaceError('Only the designated human reviewer can decide.')
    replies = [entry for entry in thread if is_human_reply(entry)]
    if len(replies) > 1:
        selected_time = _decision_order(row)
        if any(_decision_order(entry) >= selected_time for entry in replies if entry is not row):
            raise WorkspaceError('Select the latest unambiguous direct reply from the designated human reviewer.')
    try:
        text = row.get('content')
        if not isinstance(text, str) or not 0 < len(text) <= 12000:
            raise ValueError('Invalid comment body.')
        body = json.loads(text, object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError) as exc:
        raise WorkspaceError('Expected a JSON PDF decision in the selected reply.') from exc
    if not isinstance(body, dict) or {'author_type', 'author_id'} & body.keys():
        raise WorkspaceError('Decision authorship must come from Multica, not the comment body.')
    verdict = review_outcome(candidate, {**body, 'author_type': row['author_type'],
                                         'author_id': row['author_id']}, reviewer_id=reviewer_id)
    return {**verdict, 'decision_comment_id': decision_comment_id}
