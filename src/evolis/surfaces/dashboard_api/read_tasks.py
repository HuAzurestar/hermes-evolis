"""Allowlisted reads of committed Task state and Evidence."""

from typing import Literal

from evolis.contracts.dashboard import EvidencePreview, RunTask, TaskEvidence
from evolis.core.checkout_evidence import validate_url
from evolis.core.query import QueryNotFound
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard.evidence_preview import preview_file

__all__ = ['evidence_preview', 'get_task']


def _references(task, source):
    if source == 'recorded':
        return (task['recorded_evidence'] or {}).get('evidence') or {}
    return task['evidence'] or {}


def _evidence(task) -> list[TaskEvidence]:
    sources: tuple[Literal['submitted', 'recorded'], ...] = ('submitted', 'recorded')
    items = []
    for source in sources:
        for name, ref in sorted(_references(task, source).items()):
            if ref['kind'] == 'file':
                items.append(TaskEvidence(name=name, source=source, kind='file', url=None))
            elif ref['kind'] == 'url':
                try:
                    url = validate_url(ref['ref'])
                except ValueError:
                    continue
                items.append(TaskEvidence(name=name, source=source, kind='url', url=url))
    return items


def get_task(views: RunViews, run_id: str, params: dict) -> RunTask:
    task = views.queries.task_show(run_id, params['task_name'])
    return RunTask(task_name=task['task_name'], state=task['state'], revision=task['revision'],
                   submission_revision=task['submission_revision'], evidence=_evidence(task))


def evidence_preview(views: RunViews, run_id: str, params: dict) -> EvidencePreview:
    task = views.queries.task_show(run_id, params['task_name'])
    item = _references(task, params.get('source', 'submitted')).get(params['name'])
    if not item or item['kind'] != 'file':
        raise QueryNotFound('Evidence not found')
    text, truncated = preview_file(views.queries.root / 'evolis' / 'evidence' / run_id, item['ref'])
    return EvidencePreview(text=text, truncated=truncated)
