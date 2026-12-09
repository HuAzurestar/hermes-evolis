"""Gate inputs stay tied to the exact merge train candidate and repository."""

import re
from dataclasses import dataclass

from ...ports import (  # noqa: TID252 - relocatable Hermes payload
    PRIMARY_REPO_KEY,
    NodeContext,
    NodeDefinition,
    NodeExecutor,
)

__all__ = ['Candidate', 'GateUnavailable', 'verify']

_OID = re.compile('[0-9a-f]{40}')


class GateUnavailable(RuntimeError):
    """Pending or mismatched verification is not a failed code check."""


@dataclass(frozen=True)
class Candidate:
    target: str
    base: str
    head: str

    def __post_init__(self) -> None:
        if self.target not in {'develop', 'main'} or not all(_OID.fullmatch(oid) for oid in (self.base, self.head)):
            raise ValueError('Invalid merge train candidate')


def verify(executor: NodeExecutor, train_id: str, phase: str, candidate: Candidate,
           *, evidence: dict[str, object] | None = None) -> bool:
    if executor.kind != 'gate' or phase not in {'pre_merge', 'post_merge'}:
        raise GateUnavailable('Merge train requires a recognized gate executor')
    operation_id = f'{train_id}:{phase}:{candidate.target}:{candidate.base}:{candidate.head}'
    inputs = {'repo_key': PRIMARY_REPO_KEY, 'target': candidate.target, 'base_sha': candidate.base,
              'head_sha': candidate.head}
    node = NodeDefinition(f'merge_train.{phase}', 'gate')
    result = executor.execute(node, NodeContext(train_id, operation_id, inputs))
    if any(result.output.get(key) != val for key, val in inputs.items()):
        raise GateUnavailable('Gate did not return a terminal verdict for the exact merge train candidate')
    report = result.output.get('report')
    if evidence is not None and isinstance(report, str) and re.fullmatch(r'probe-[a-f0-9]{32}/report\.json', report):
        evidence['report'] = report
    if result.state not in {'succeeded', 'failed'}:
        raise GateUnavailable('Gate did not return a terminal verdict for the exact merge train candidate')
    return result.state == 'succeeded'
