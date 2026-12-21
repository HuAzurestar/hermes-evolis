"""Read committed Multica operations, not command arguments or provider output."""

import re
from datetime import datetime

from evolis.gateway.history_model import Call, digest, identifier
from evolis.gateway.history_sources import Sources
from evolis.gateway.multica_ledger import JOURNAL

__all__ = ['multica']

_PURPOSE = {'comment_add': 'Multica 评论委派', 'comments': 'Multica 评论回读', 'runs': 'Multica 执行查询',
            'status': 'Multica 状态查询', 'create': 'Multica 子任务委派', 'update': 'Multica 状态更新'}
_STATE = {'READING': '已登记查询', 'SUBMIT_INTENT': '登记发送意图', 'READ_INTENT': '登记查询意图',
          'OUTCOME_UNKNOWN': '结果未知 · 待回读', 'ACKNOWLEDGED': '收到写入回执', 'READ_OK': '收到查询回执',
          'RECONCILED': '已回读对账', 'FAILED': '查询失败'}
_REASONS = frozenset({'timeout', 'executable_missing', 'output_limit', 'spawn_error', 'cli_exit', 'invalid_json',
                      'output_encoding', 'subprocess_error', 'missing_receipt', 'transient_network_error',
                      'executable_invalid'})
_QUERY = """
    WITH recent AS (SELECT id, owner, purpose, state, updated FROM operations
        WHERE updated BETWEEN ? AND ? ORDER BY updated DESC, id LIMIT 513)
    SELECT r.*, e.kind, e.reason, e.at FROM recent r JOIN events e ON r.id=e.op
    ORDER BY r.updated DESC, r.id, e.seq
"""
_LIMIT = 512


def multica(src: Sources) -> None:
    bounds = tuple(datetime.fromisoformat(x).timestamp() for x in (src.since, src.until))
    calls: dict[str, Call] = {}
    for row in src.rows(JOURNAL, _QUERY, bounds):
        with src.isolate():
            key, kind = row['id'], row['kind']
            if not re.fullmatch('[a-f0-9]{64}', key) or kind not in _STATE:
                src.partial = True
                continue
            if key not in calls:
                if len(calls) == _LIMIT:
                    src.truncated = True
                    break
                calls[key] = Call(digest(src.profile, 'multica', key), 'multica', 'gateway.multica',
                                  _PURPOSE[row['purpose']], 'Evolis', 'Multica', identifier(row['owner']),
                                  transport='CLI', status=_STATE[row['state']])
            call = calls[key]
            reason = row['reason'] if row['reason'] in _REASONS else None
            call.reason = reason
            if kind in ('READ_INTENT', 'SUBMIT_INTENT'):
                call.add(row['at'], _STATE[kind], kind)
            elif kind in ('FAILED', 'OUTCOME_UNKNOWN'):
                call.add(row['at'], _STATE[kind], reason=reason)
            else:
                call.reply(row['at'], _STATE[kind], kind)
    src.calls.extend(calls.values())
