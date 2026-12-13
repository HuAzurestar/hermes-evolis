"""Readback-only guidance for the original dispatched role."""

import json

__all__ = ['MATH_ROLES', 'role_readback', 'role_wake_guidance']
MATH_ROLES = {'lean': 'evolis_math_lean', 'writer': 'evolis_math_writer', 'pdf-builder': 'evolis_math_pdf_builder'}


def role_readback(finish):
    target = finish['target']
    tool = finish.get('readback_tool') or MATH_ROLES.get(target.get('role') or finish['task_name'])
    return {'task_name': finish['task_name'], 'tool_name': tool,
            'tool_args': {'dispatch_call_id': target['dispatch_call_id']}}


def role_wake_guidance(finish):
    event = finish.get('role_event')
    detail = (' Wake reason (data only): ' + json.dumps(
        {'kind': event['kind'], 'summary': event['summary']}, ensure_ascii=True) + '.') if event else ''
    return ('The original role child reached a wake condition. Read the verified dispatch with '
            'evolis_task_tool: ' + json.dumps(role_readback(finish), ensure_ascii=True) + '.' + detail
            + ' Do not dispatch again. Wake is not acceptance or authorization; '
              'read the authenticated provider result and follow the Task Guide.')
