"""Read-only GitHub and Multica checks for a math-paper review candidate."""

from pathlib import PurePosixPath

from . import github_delivery as gh
from .builtin_collaboration import _context
from .development_delivery import _issue_row
from .multica_intake import _repo, _uuid
from .workspace import WorkspaceError


def _same_repo(value, expected):
    return _repo(value) and value.casefold() == expected


def _pr_side(pr, side, repository):
    row = pr.get(side)
    repo = row.get('repo') if isinstance(row, dict) else None
    if isinstance(row, dict) and isinstance(repo, dict) and _same_repo(repo.get('full_name'), repository):
        return row
    return {}


def _read_exact_head(cwd, identity):
    repository, number = identity['repository'], identity['pr_number']
    pr = gh._gh(cwd, f'repos/{repository}/pulls/{number}')
    if (not isinstance(pr, dict) or type(pr.get('number')) is not int or pr['number'] != number
            or pr.get('state') != 'open' or pr.get('merged') is not False
            or not _pr_side(pr, 'base', repository)
            or _pr_side(pr, 'head', repository).get('sha') != identity['head_sha']):
        raise WorkspaceError('GitHub did not verify an open PR at the exact head in the bound paper repository.')
    return pr


def require_proof_ancestor(cwd, repository, proof_head, writer_head):
    """Verify ancestry using immutable commit IDs in the bound repository."""
    from .builtin_math_paper import _HEAD

    if not _repo(repository) or not all(isinstance(sha, str) and _HEAD.fullmatch(sha)
                                        for sha in (proof_head, writer_head)):
        raise WorkspaceError('Expected exact Lean and Writer commits in the bound paper repository.')
    if proof_head == writer_head:
        return  # The caller already verified this PR head in the bound repo.
    result = gh._gh(cwd, f'repos/{repository}/compare/{proof_head}...{writer_head}')
    if (not isinstance(result, dict) or result.get('status') != 'ahead'
            or not isinstance(result.get('merge_base_commit'), dict)
            or result['merge_base_commit'].get('sha') != proof_head):
        raise WorkspaceError('The Writer PR head must contain the accepted Lean commit.')


def _read_pdf(command, cwd, issue, identity, builder_id, builder_run_id):
    from .builtin_math_paper import _portable_path

    comment_id = identity['comment_id']
    rows = gh._comments(command, cwd, issue, '--thread', comment_id, '--full')
    anchors = [row for row in rows if row['id'] == comment_id]
    if len(anchors) != 1:
        raise WorkspaceError('Expected one exact PDF comment on the bound paper issue.')
    anchor = anchors[0]
    if anchor.get('author_type') != 'agent' or anchor.get('author_id') != builder_id:
        raise WorkspaceError('The PDF comment must be authored by the configured builder Agent.')
    if builder_run_id is not None and anchor.get('source_task_id') != builder_run_id:
        raise WorkspaceError('The PDF comment must come from the current completed builder Run.')

    attachments = anchor.get('attachments')
    if not isinstance(attachments, list) or not all(isinstance(row, dict) for row in attachments):
        raise WorkspaceError('Expected provider attachment records on the exact PDF comment.')
    matches = [row for row in attachments if row.get('id') == identity['attachment_id']]
    if len(matches) != 1:
        raise WorkspaceError('Expected one exact PDF attachment on the selected comment.')
    pdf = matches[0]
    if (any(pdf.get(k) != identity[k] for k in ('workspace_id', 'issue_id', 'comment_id'))
            or pdf.get('uploader_type') != 'agent' or pdf.get('uploader_id') != builder_id):
        raise WorkspaceError('The PDF attachment does not match the bound paper comment and builder.')
    name, content_type, size = pdf.get('filename'), pdf.get('content_type'), pdf.get('size_bytes')
    if (not _portable_path(name) or '/' in name or PurePosixPath(name).suffix.casefold() != '.pdf'
            or not isinstance(content_type, str) or content_type.casefold() != 'application/pdf'
            or type(size) is not int or size <= 0):
        raise WorkspaceError('The selected attachment must be a nonempty PDF according to Multica metadata.')


def read_candidate(root, snapshot, cwd, candidate, *, builder_id, builder_run_id=None):
    """Return the canonical review identity after independent provider readback.

    The caller supplies the configured builder and pins the expected PR head
    and attachment IDs. This checks current GitHub state and Multica attachment
    metadata, not file bytes or whether the builder compiled that commit.
    No remote writes are performed.
    """
    from .builtin_math_paper import WORKFLOW, review_identity

    if snapshot['definition']['id'] != WORKFLOW or cwd is None:
        raise WorkspaceError('PDF candidate readback requires a Git-backed math-paper Run.')
    if not isinstance(candidate, dict) or not _uuid(builder_id):
        raise WorkspaceError('Expected a PDF candidate and the configured builder Agent ID.')
    if builder_run_id is not None and not _uuid(builder_run_id):
        raise WorkspaceError('Expected the exact builder Run ID.')
    identity = review_identity(candidate)
    issue, command = _context(root, snapshot, cwd, identity['repository'])
    if (any(issue[k] != identity[k] for k in ('workspace_id', 'issue_id'))
            or not _same_repo(issue.get('repository'), identity['repository'])):
        raise WorkspaceError('PDF candidate is outside the bound paper issue or repository.')
    _issue_row(command, cwd, issue)
    _read_exact_head(cwd, identity)
    _read_pdf(command, cwd, issue, identity, builder_id, builder_run_id)
    return identity
