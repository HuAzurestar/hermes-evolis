"""Capture promotion intent only at admission of the original interactive submission."""

import re
from dataclasses import dataclass
from typing import Any

__all__ = ['IssueIntent']

_PROMOTE = re.compile(
    r'(?:(?:请\s*)?(?:发布|晋级)(?:到|至)?\s*|(?:please\s+)?(?:promote|release)(?:\s+to)?\s+)'
    r'(?:develop|main)[.!。！]?', re.IGNORECASE,
)
_SOURCE = re.compile(r'(?<![\w/-])[a-f0-9]{32}(?![\w/-])')
_COMMAND_LIMIT = 128


@dataclass(frozen=True)
class IssueIntent:
    source_runs: frozenset[str]
    turn: str
    run_id: str | None = None
    ticket: Any = None

    @classmethod
    def capture(cls, text, service, caller, turn, previous):
        explicit = cls(frozenset(_SOURCE.findall(text)), turn)
        if len(text) > _COMMAND_LIMIT or not _PROMOTE.fullmatch(text.strip()):
            return explicit
        try:
            ticket = service.reopen_candidate(caller, turn)
            if ticket:
                if previous and previous.turn == ticket.logout_turn and previous.route == caller.session_key:
                    return cls(explicit.source_runs, turn, ticket.run_id, ticket)
                return explicit
            # A logout in this very turn is allowed only for the Run already observed complete.
            runs = service.list(caller, 'workflow_run')['runs']
            if len(runs) == 1 and runs[0].get('state') == 'S' and runs[0].get('multica_issue'):
                return cls(explicit.source_runs, turn, runs[0]['run_id'])
        except (OSError, ValueError, KeyError, TypeError):
            return explicit
        return explicit

    def allows(self, entry, args):
        return (self.run_id is not None and args.get('workflow_name') == 'evolis-release-promote'
                and not entry.refs and not entry.pending and entry.candidates is None)

    def start(self, service, caller, args, capabilities, *, expected):
        if self.run_id and expected is None and args.get('workflow_name') == 'evolis-release-promote':
            return service.reopen(caller, capabilities, turn_id=self.turn, candidate=self.ticket,
                                  promotion=(self.run_id, args))
        return service.run(caller, args, capabilities, expected_issue=expected, human_issue=True)
