"""One scoped pair of ExternalAwait callbacks sharing a single reservation."""

from collections.abc import Callable
from pathlib import Path

from evolis.gateway.client import GatewayClient, Submission

__all__ = ['HermesWake']


class HermesWake:
    """Bind only for the selected operation; never replace a Profile's global injector."""

    def __init__(self, client: GatewayClient, operation_id: str, *, current: Callable[[dict, dict], bool],
                 inject: Callable, resume: Callable):
        self.client = client
        self.key = operation_id
        self.current = current
        self.inject = inject
        self.local = resume

    def deliver(self, message: str, *, session_key: str) -> bool:
        def eligible(run: dict, finish: dict) -> bool:
            return bool(session_key and run['control']['binding']['session_key'] == session_key
                        and self.current(run, finish) is True)

        def submit(binding: dict, token: str) -> Submission:
            result = self.inject(token, session_key=binding['session_key'])
            if result is True:
                return Submission.ADMITTED
            return Submission.REJECTED if result is False else Submission.UNKNOWN

        view = self.client.dispatch(self.key, message, current=eligible, submit=submit)
        return view.state in ('ADMITTED', 'CONSUMED')

    def resume(self, root: Path, session_id: str, message: str) -> dict[str, str]:
        def eligible(run: dict, finish: dict) -> bool:
            return (root.resolve() == self.client.root and run['control']['binding']['session_id'] == session_id
                    and self.current(run, finish) is True)

        def submit(binding: dict, token: str) -> Submission:
            result = self.local(self.client.root, binding['session_id'], token)
            if result.get('status') == 'scheduled' and result.get('reason') == 'gateway_admitted':
                return Submission.ADMITTED
            if result.get('status') in ('refused', 'disabled', 'not_local'):
                return Submission.REJECTED
            return Submission.UNKNOWN

        view = self.client.dispatch(self.key, message, current=eligible, submit=submit)
        if view.state in ('ADMITTED', 'CONSUMED'):
            return {'status': 'scheduled', 'reason': 'gateway_admitted'}
        if view.state == 'OUTCOME_UNKNOWN':
            return {'status': 'uncertain', 'reason': 'gateway_admission_unconfirmed'}
        return {'status': 'refused', 'reason': 'gateway_' + view.state.lower()}
