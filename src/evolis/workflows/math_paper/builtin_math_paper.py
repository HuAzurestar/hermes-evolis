"""Preflight and human PDF review rules; no dispatch or merge authority."""

from pathlib import PurePosixPath
import re

from ..development.builtin_development import _read, configured_roles
from ..development.builtin_collaboration import _context
from ..development.development_delivery import _issue_row
from .math_git_identity import IDENTITY, ROLES as ROLE_ORDER, planned_identity
from ...connectors.multica.multica_intake import _repo, _uuid
from ...connectors.git.workspace import WorkspaceError

WORKFLOW = 'math-paper'
PLAN = 'evolis_math_paper_plan'
REVIEW = 'evolis_math_pdf_review'
_HEAD = re.compile(r'[0-9a-f]{40}')
_WINDOWS_DEVICE = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.I)
_MAX_PORTABLE_PATH_CHARS = 1024
REVISION_REASON_MAX = 4000
REVIEW_LINKS = {'baseline_pdf_url': 'Original PDF', 'redline_pdf_url': 'Full redline PDF', 'pr_url': 'GitHub PR'}
_REVISIONS = {'proof': ROLE_ORDER, 'writing': ROLE_ORDER[1:],
              'layout': ROLE_ORDER[1:], 'latex': ROLE_ORDER[1:]}


def paper_only(snapshot):
    """Only a policy frozen at Run creation can remove the Lean prerequisite."""
    from ...core.config.workflow_config import frozen

    return frozen(snapshot).get('mode') == 'paper_only'


def _portable_path(value):
    if not isinstance(value, str) or not value or len(value) > _MAX_PORTABLE_PATH_CHARS:
        return False
    forbidden = '<>:"\\|?*'
    parts = value.split('/')
    return (all(part not in ('', '.', '..') and not part.endswith((' ', '.'))
                and not _WINDOWS_DEVICE.fullmatch(part.split('.')[0].rstrip()) for part in parts)
            and all(c not in forbidden and c.isprintable() for c in value)
            and not PurePosixPath(value).is_absolute())


def preflight(root, snapshot, policy):
    """Validate all active role bindings before any remote task is launched.

    The dispatcher must use the verified paper issue binding, not the issue
    describing implementation of the workflow. Platforms in role config are
    preferences, not proof of the runtime that actually executed a task.
    """
    if snapshot['definition']['id'] != WORKFLOW:
        raise WorkspaceError('Math-paper preflight requires a math-paper Run.')
    bound, roles = configured_roles(root, snapshot)
    only_paper = paper_only(snapshot)
    active_roles = ROLE_ORDER[1:] if only_paper else ROLE_ORDER
    if not isinstance(roles, dict) or not all(role in roles for role in active_roles):
        raise WorkspaceError(f'Configure {", ".join(active_roles)} Multica roles.')
    assignments = {role: roles[role] for role in active_roles}
    if len({row['agent_id'] for row in assignments.values()}) != len(active_roles):
        raise WorkspaceError('Math-paper roles must be assigned to distinct Agents.')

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
            **({'mode': 'paper_only'} if only_paper else {}),
            'roles': {role: {'stage': stage, 'agent_id': row['agent_id'],
                             **({'platform': row['platform']} if 'platform' in row else {})}
                      for stage, (role, row) in enumerate(assignments.items(), start=1)}}


def configured_plan(root, snapshot, cwd):
    """Resolve a paper plan from operator config and re-read its bound parent."""
    if cwd is None:
        raise WorkspaceError('A math-paper plan requires the bound Git worktree.')
    from ...core.config.workflow_config import frozen
    resolved = frozen(snapshot)
    config = ({key: resolved.get(key) for key in ('repository', 'lean_dir', 'tex_entry', 'reviewer_id')}
              if resolved else _read(root / 'evolis' / f'{WORKFLOW}.json'))
    reviewer_id = config.get('reviewer_id')
    if not _uuid(reviewer_id):
        raise WorkspaceError('Configure an authorized human PDF reviewer.')
    plan = preflight(root, snapshot, {k: v for k, v in config.items()
                                     if k not in ('reviewer_id', 'native_reviewer_id', 'mode')})
    if reviewer_id in {row['agent_id'] for row in plan['roles'].values()}:
        raise WorkspaceError('The PDF reviewer cannot be one of the active role Agents.')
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
    identity = {**{key: candidate[key] for key in ids}, 'repository': repository.casefold(),
                'pr_number': number, 'head_sha': head}
    dual = ('baseline_attachment_id', 'redline_attachment_id')
    if any(key in candidate for key in dual):
        base, redline, baseline = candidate.get('base_sha'), candidate.get(dual[1]), candidate.get(dual[0])
        if (not _uuid(baseline) or redline != candidate['attachment_id'] or baseline == redline
                or not isinstance(base, str) or not _HEAD.fullmatch(base) or base == head):
            raise WorkspaceError('Review requires the exact comparison base and two distinct verified PDF IDs.')
        identity.update(base_sha=base, baseline_attachment_id=baseline, redline_attachment_id=redline)
    return identity


def require_native_reviewer(root, reviewer_id):
    # Native adapters authenticate the Profile operator, not a Multica member.
    # Never infer equivalence from the CLI credentials or the submitter's text.
    config = _read(root / 'evolis' / f'{WORKFLOW}.json')
    if not _uuid(reviewer_id) or any(config.get(key) != reviewer_id
                                    for key in ('reviewer_id', 'native_reviewer_id')):
        raise WorkspaceError('Authorize the designated reviewer as the Profile operator via native_reviewer_id.')


def review_form(identity, *, paper_only=False, links=None, landing_mode=None):
    repo, pr, head, attachment = (identity[k] for k in ('repository', 'pr_number', 'head_sha', 'attachment_id'))
    question = f'Review PDF {attachment} for {repo} PR #{pr} at {head}. No merge will occur.'
    if links or 'baseline_attachment_id' in identity:
        if links is None or set(links) != set(REVIEW_LINKS):
            raise WorkspaceError('PDF review requires all three verified direct URLs.')
        question = '\n'.join([f'Review head {head}. Landing mode: {landing_mode}. No merge will occur.',
                              *(f'{label}: {links[key]}' for key, label in REVIEW_LINKS.items())])
    return dict(task_name='review', reason='Human review of the verified PDF (does not authorize merging).',
                mode='question', questions=[
                    dict(question=question,
                         kind='single_select', choices=['Return for revision', 'Approve PDF'], allow_other=False),
                    dict(question='Revision category (skip for approval)', kind='single_select',
                         choices=[key for key in _REVISIONS if not paper_only or key != 'proof'],
                         allow_other=False, required=False),
                    dict(question='Revision reason (skip for approval; maximum 4000 characters)',
                         kind='text_input', multiline=True, required=False)])


def native_verdict(identity, answers, *, paper_only=False):
    choice, category, reason = answers
    if choice == 'Approve PDF' and not category and not reason:
        return dict(state='approved', identity=identity, ready=True)
    if choice == 'Return for revision' and category == 'proof' and paper_only:
        raise ValueError('Proof revisions require a new Run in full mode.')
    if (choice == 'Return for revision' and category in _REVISIONS
            and reason.strip() and len(reason) <= REVISION_REASON_MAX):
        return dict(state='revision_required', identity=identity, ready=False,
                    restart_roles=list(_REVISIONS[category]), reason=reason.strip())
    raise ValueError('Approve without revision details, or return with a category and reason.')


def _unique_json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate keys in role report.')
    return obj
