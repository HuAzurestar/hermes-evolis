"""Request-local evidence. No host text, target, routing key or payload crosses this boundary."""

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from hashlib import sha256

from evolis.contracts.dashboard_gateway import GatewayOperation, GatewayStep

__all__ = ["Call", "code", "digest", "identifier", "issue_key", "stamp", "task_name"]

_CODES = frozenset(
    [
        "external_identity_changed",
        "ci_failed",
        "cd_failed",
        "ci_passed",
        "cd_passed",
        "ci_not_triggered",
        "cd_not_triggered",
        "await_timeout",
        "github_rate_limited",
        "github_unreachable",
        "provider_unavailable",
        "external_failure",
        "not_started",
        "stopped",
        "timeout",
        "cancelled",
        "denied",
        "interrupted",
        "notify_failed",
        "human_rejected",
        "timeout_or_hang",
        "control_denied",
        "native_refused",
        "native_injection_error",
        "session_not_local",
        "session_closed",
        "session_not_found",
        "invalid_profile",
        "session_identity_changed",
        "invalid_session_id",
        "desktop_origin_mismatch",
        "profile_mismatch",
        "gateway_admitted",
        "cli_resume_refused",
        "gateway_unavailable",
        "gateway_timeout",
        "gateway_approval_unconfirmed",
        "detached_local_session",
        "gateway_refused",
        "gateway_unconfirmed",
        "stale_approval",
        "disabled",
        "binding_superseded",
        "target_or_scope_changed",
        "provider_eof",
        "provider_failed",
        "provider_timed_out",
        "provider_cancelled",
        "provider_interrupted",
    ]
)


def code(value) -> str | None:
    return value if isinstance(value, str) and value in _CODES else None


def identifier(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) else None


def task_name(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value) else None


def issue_key(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch("[A-Z0-9]{1,64}-[0-9]{1,20}", value) else None


def digest(*key) -> str:
    return sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


def stamp(value) -> str | None:
    try:
        if type(value) in (float, int):
            when = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str):
            when = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        else:
            return None
        if when.tzinfo:
            return when.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError, OSError):
        return None
    return None


@dataclass
class Call:
    key: str
    endpoint: str
    source: str
    purpose: str
    caller: str
    executor: str
    run_id: str | None = None
    task: str | None = None
    issue: str | None = None
    transport: str | None = None
    status: str = "未知"
    reason: str | None = None
    steps: list[GatewayStep] = field(default_factory=list)

    def local(self, at, action: str, receipt: str | None = None, *, source=None) -> None:
        replace(self, executor=self.caller).add(at, action, receipt, source=source)

    def reply(self, at, action: str, receipt: str, *, reason=None, source=None) -> None:
        reverse = replace(self, caller=self.executor, executor=self.caller)
        reverse.add(at, action, receipt, reason=reason, source=source)

    def add(self, at, action: str, receipt: str | None = None, *, reason=None, source=None) -> None:
        self.steps.append(
            GatewayStep(
                timestamp=stamp(at),
                action=action,
                receipt=receipt,
                reason=reason,
                source=source or self.source,
                caller=self.caller,
                executor=self.executor,
            )
        )

    def summary(self) -> GatewayOperation:
        # Source order is retained for tied clocks. Undated receipts are never assigned a synthetic time.
        self.steps.sort(key=lambda step: (step.timestamp is None, step.timestamp or ""))
        last = max((step.timestamp for step in self.steps if step.timestamp), default=None)
        return GatewayOperation(
            operation_id=self.key,
            endpoint=self.endpoint,
            source=self.source,
            purpose=self.purpose,
            caller=self.caller,
            executor=self.executor,
            run_id=identifier(self.run_id),
            task=task_name(self.task),
            issue=issue_key(self.issue),
            transport=self.transport,
            status=self.status,
            reason=self.reason,
            updated_at=last,
            step_count=len(self.steps),
        )
