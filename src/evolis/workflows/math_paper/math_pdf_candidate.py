"""Read-only GitHub and Multica checks for a math-paper review candidate."""

from pathlib import PurePosixPath

from ...connectors.github import github_delivery as gh
from ..development.builtin_collaboration import _context
from ..development.development_delivery import _issue_row
from ...connectors.multica.multica_intake import _repo, _uuid
from ...connectors.git.workspace import WorkspaceError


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


_DUAL_REPORT_FIELDS = frozenset({
    'pr_number', 'head_sha', 'base_sha', 'comment_id', 'baseline_attachment_id',
    'redline_attachment_id', 'exit_code', 'missing_references', 'serious_warnings',
    'baseline_page_count', 'page_count', 'redline_method', 'full_manuscript', 'body_highlighted',
})
_DUAL_GUIDE_MARKER = 'PDF delivery contract: dual-v2.'


def requires_dual_pdf(snapshot):
    """Select the contract from the frozen task, never the submitted report."""
    return any(node['id'] == 'pdf-builder'
               and _DUAL_GUIDE_MARKER in (node['task'].get('guide') or '').splitlines()
               for node in snapshot['definition'].get('tasks', ()))


def _dual_refs(report):
    from .builtin_math_paper import _HEAD

    base = report.get('base_sha')
    baseline, redline = (report.get(k) for k in ('baseline_attachment_id', 'redline_attachment_id'))
    if (not isinstance(base, str) or not _HEAD.fullmatch(base) or base == report.get('head_sha')
            or not _uuid(baseline) or not _uuid(redline) or baseline == redline):
        raise WorkspaceError('Expected a distinct comparison base and two distinct PDF attachment IDs.')
    return base, baseline, redline


def _require_compiled_redline(report):
    if (report.get('redline_method') not in ('latexdiff', 'latex_body_highlight')
            or report.get('full_manuscript') is not True or report.get('body_highlighted') is not True):
        raise WorkspaceError('Redline must be a full manuscript compiled with body highlights, not a source-diff PDF.')


def _validate_dual_build(report):
    from .builtin_math_paper import _HEAD

    if not isinstance(report, dict) or report.keys() != _DUAL_REPORT_FIELDS:
        raise WorkspaceError('Expected the exact dual-PDF Builder report fields.')
    refs = _dual_refs(report)
    _require_compiled_redline(report)
    head = report.get('head_sha')
    if (not isinstance(head, str) or not _HEAD.fullmatch(head)
            or type(report.get('pr_number')) is not int or report['pr_number'] <= 0
            or not _uuid(report.get('comment_id'))
            or any(type(report[k]) is not int or report[k] != 0 for k in
                   ('exit_code', 'missing_references', 'serious_warnings'))
            or any(type(report[k]) is not int or report[k] <= 0 for k in ('baseline_page_count', 'page_count'))):
        raise WorkspaceError('Dual-PDF report requires an exact PR/head and two clean builds.')
    return refs


def validate_dual_pdf_report(report, writer):
    """Validate the authenticated Builder report against accepted Writer evidence."""
    _validate_dual_build(report)
    if (any(report[k] != writer.get(k) for k in ('head_sha', 'pr_number'))
            or ('base_sha' in writer and report['base_sha'] != writer['base_sha'])):
        raise WorkspaceError('Dual-PDF report must cover the accepted Writer PR/head and comparison base.')
    return report


def _read_attachments(command, cwd, issue, identity, builder_id, builder_run_id):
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
    return anchor, attachments


def _require_attachment(attachments, attachment_id, identity, builder_id):
    from .builtin_math_paper import _portable_path

    matches = [row for row in attachments if row.get('id') == attachment_id]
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
    return pdf


def _pdf_url(command, attachment):
    # Accept only the configured provider route, never worker-supplied URLs,
    # signed storage redirects or URLs embedded in a comment's prose.
    path = f'/api/attachments/{attachment["id"]}/download'
    server = command[command.index('--server-url') + 1].rstrip('/') if '--server-url' in command else ''
    if (not server or attachment.get('download_url') not in (None, path)
            or attachment.get('markdown_url') not in (None, server + path)):
        raise WorkspaceError('Multica did not verify a direct download URL for the PDF attachment.')
    return server + path


def read_candidate(root, snapshot, cwd, candidate, *, builder_id, builder_run_id=None, require_dual=False):
    """Return the canonical review identity after independent provider readback.

    The caller supplies the configured builder and pins the expected PR head
    and attachment IDs. With require_dual, both artifacts must be bound to the
    same comment from the completed builder execution, and the attested build
    must cover the live PR base and head. This checks authenticated build
    evidence and provider metadata, not the PDF bytes. No remote writes.
    """
    from .builtin_math_paper import WORKFLOW, review_identity

    if snapshot['definition']['id'] != WORKFLOW or cwd is None:
        raise WorkspaceError('PDF candidate readback requires a Git-backed math-paper Run.')
    if not isinstance(candidate, dict) or not _uuid(builder_id):
        raise WorkspaceError('Expected a PDF candidate and the configured builder Agent ID.')
    if builder_run_id is not None and not _uuid(builder_run_id):
        raise WorkspaceError('Expected the exact builder Run ID.')
    dual_refs = None
    if require_dual or requires_dual_pdf(snapshot):
        if builder_run_id is None:
            raise WorkspaceError('Dual PDF delivery requires the exact completed builder Run ID.')
        report = {key: candidate[key] for key in _DUAL_REPORT_FIELDS if key in candidate}
        dual_refs = _validate_dual_build(report)
        if candidate.get('attachment_id', dual_refs[2]) != dual_refs[2]:
            raise WorkspaceError('Review attachment_id must identify the verified redline PDF.')
        candidate = {**candidate, 'attachment_id': dual_refs[2]}
    identity = review_identity(candidate)
    issue, command = _context(root, snapshot, cwd, identity['repository'])
    if (any(issue[k] != identity[k] for k in ('workspace_id', 'issue_id'))
            or not _same_repo(issue.get('repository'), identity['repository'])):
        raise WorkspaceError('PDF candidate is outside the bound paper issue or repository.')
    _issue_row(command, cwd, issue)
    pr = _read_exact_head(cwd, identity)
    if dual_refs is not None and pr['base'].get('sha') != dual_refs[0]:
        raise WorkspaceError('GitHub did not verify the exact PR base used for the baseline PDF.')
    anchor, attachments = _read_attachments(command, cwd, issue, identity, builder_id, builder_run_id)
    revised_pdf = _require_attachment(attachments, identity['attachment_id'], identity, builder_id)
    if dual_refs is None:
        return identity
    base, baseline, redline = dual_refs
    original_pdf = _require_attachment(attachments, baseline, identity, builder_id)
    links = {'baseline_pdf_url': _pdf_url(command, original_pdf),
             'redline_pdf_url': _pdf_url(command, revised_pdf),
             'pr_url': f'https://github.com/{identity["repository"]}/pull/{identity["pr_number"]}'}
    body = anchor.get('content')
    words = set(body.split()) if isinstance(body, str) else set()
    if anchor.get('parent_id') is not None or not set(links.values()).issubset(words):
        raise WorkspaceError('The parent review comment must display all three verified direct URLs as plain text.')
    return {**identity, 'base_sha': base, 'baseline_attachment_id': baseline,
            'redline_attachment_id': redline, **links}
