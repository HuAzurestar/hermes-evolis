"""Read-only PR file gate for the frozen paper_only route."""

from ...connectors.github import github_delivery as gh
from .builtin_math_paper import _HEAD, _portable_path
from .math_pdf_candidate import _read_exact_head
from ...connectors.multica.multica_intake import _repo

# The GitHub pull-files API serves at most this many files even with pagination.
_MAX_PR_FILES = 3000
_FILE_STATUSES = ('added', 'removed', 'modified', 'renamed', 'copied', 'changed', 'unchanged')


def _oid(value):
    return isinstance(value, str) and _HEAD.fullmatch(value) is not None


def _revision(pr):
    head, base = pr.get('head'), pr.get('base')
    gh._require(isinstance(head, dict) and isinstance(base, dict)
                and _oid(head.get('sha')) and _oid(base.get('sha'))
                and all(isinstance(side.get('ref'), str) and side['ref'] for side in (base, head)),
                'Could not verify the exact paper_only PR refs for the Lean file check.')
    count = pr.get('changed_files')
    gh._require(type(count) is int and 0 <= count <= _MAX_PR_FILES,
                'Could not verify a complete changed-file list for the paper_only PR (GitHub limit: 3000).')
    return head['ref'], head['sha'], base['ref'], base['sha'], count


def _git_path(value):
    return (isinstance(value, str) and '\x00' not in value
            and all(part not in ('', '.', '..') for part in value.split('/')))


def require_no_lean_changes(cwd, repository, pr, lean_dir):
    """Check the complete PR diff, bracketed by reads of its head and base.

    ``pr`` is the open PR already read with ``_read_exact_head``. The files
    endpoint is PR-number scoped, so re-read that same PR before trusting the
    paginated result. Neither role reports nor a local checkout are evidence
    of the complete GitHub diff.
    """
    gh._require(_repo(repository) and (lean_dir == '.' or _portable_path(lean_dir))
                and isinstance(pr, dict) and type(pr.get('number')) is int and pr['number'] > 0,
                'Expected a bound paper_only PR and a valid Lean directory.')
    repository = repository.casefold()
    revision = _revision(pr)
    number, head, count = pr['number'], revision[1], revision[-1]
    pages = gh._cli(['gh', 'api', '--hostname', 'github.com', '--method', 'GET', '--paginate', '--slurp',
                     f'repos/{repository}/pulls/{number}/files?per_page=100'],
                    'GitHub paper_only PR file read', cwd)
    gh._require(isinstance(pages, list) and bool(pages) and all(isinstance(page, list) for page in pages),
                'Invalid GitHub changed-file pages for the paper_only PR.')

    seen, paths = set(), set()
    for page in pages:
        for row in page:
            gh._require(isinstance(row, dict) and row.get('status') in _FILE_STATUSES,
                        'Invalid GitHub changed-file row for the paper_only PR.')
            name, previous = row.get('filename'), row.get('previous_filename')
            gh._require(_git_path(name) and name not in seen and
                        (_git_path(previous) if 'previous_filename' in row or row['status'] == 'renamed' else True),
                        'Invalid or duplicate GitHub changed-file path for the paper_only PR.')
            seen.add(name)
            paths.add(name)
            if previous is not None:
                paths.add(previous)
    gh._require(len(seen) == count, 'Incomplete GitHub changed-file list for the paper_only PR.')
    current = _read_exact_head(cwd, {'repository': repository, 'pr_number': number, 'head_sha': head})
    gh._require(_revision(current) == revision, 'The paper_only PR refs or file count changed during the Lean file check.')

    prefix = lean_dir.casefold() + '/'
    gh._require(not any(path.casefold().endswith('.lean') and
                        (lean_dir == '.' or path.casefold().startswith(prefix)) for path in paths),
                'The paper_only PR changes .lean files in the Lean directory. Start a new math-paper Run in full mode.')
