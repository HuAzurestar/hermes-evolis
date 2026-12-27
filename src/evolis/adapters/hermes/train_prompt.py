"""Allow only pinned native intake data on the daemon-to-Hermes path."""
import json
import re

__all__ = ['train_prompt']


def train_prompt(operation, workflow, request):
    if request.get('target') != 'develop':
        raise ValueError('invalid_target')
    if workflow == 'evolis-release-promote':
        url = request['issue_url']
        if not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9_./%~-]+', url):
            raise ValueError('invalid_issue')
        keys = [request['source_run_id'], request['train_pack_id']]
        entry = dict(workflow_name=workflow, issue_url=url, source_run_id=keys[0])
        intake = dict(target='develop', train_pack_id=keys[1])
    elif workflow == 'evolis-train-pack':
        keys = [request['operation_id'], *request['ordered_source_run_ids']]
        entry = dict(workflow_name=workflow)
        intake = dict(target='develop', operation_id=keys[0], ordered_source_run_ids=keys[1:],
                      queue_revision=int(request['queue_revision']))
    else:
        raise ValueError('invalid_workflow')
    if not all(re.fullmatch('[0-9a-f]{32}', key) for key in (operation, *keys)):
        raise ValueError('invalid_identity')
    return (f'Evolis automatic train operation {operation}. Start exactly one native Run via '
            f'evolis_run with {json.dumps(entry, sort_keys=True)}. For its first task use '
            f'{json.dumps(intake, sort_keys=True)}. Continue through native tasks and stop at every human gate. '
            'Never approve, bypass, change the selection, start another Run or retry an uncertain operation.')
