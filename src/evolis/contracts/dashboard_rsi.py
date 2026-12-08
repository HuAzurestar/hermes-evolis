"""Wire contracts for RSI feedback and benchmark previews."""

from typing import Annotated, Any, Literal

from pydantic import StringConstraints

from .dashboard_mutations import NonEmpty, WireModel

__all__ = ['BenchmarkPreview', 'FeedbackHistory', 'FeedbackReceipt', 'FeedbackRequest', 'rsi_operations']


class FeedbackRequest(WireModel):
    label: Literal['pass', 'ui_quality', 'prompt_drift', 'guide_mismatch', 'env_failure']
    note: Annotated[str, StringConstraints(max_length=240)] = ''
    task: NonEmpty | None = None


class FeedbackReceipt(WireModel):
    event_id: Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{32}$')]


class BenchmarkPreview(WireModel):
    artifact: dict[str, Any]


class FeedbackEntry(FeedbackReceipt):
    label: str
    note: str | None


class FeedbackHistory(WireModel):
    entries: list[FeedbackEntry]


def rsi_operations(operation, parameter, run_id):
    task = parameter('task', NonEmpty, description='Optional frozen Task identifier.')
    operation('/runs/{run_id}/rsi/benchmark', 'getBenchmark', 'Read the structure-only RSI benchmark.',
              BenchmarkPreview, [run_id, parameter('selection', Literal['failed', 'rework', 'run'], default='failed',
                                                   description='Benchmark selection.'), task])
    operation('/runs/{run_id}/rsi/feedback', 'getFeedbackHistory',
              'Read the latest ten entries for the exact target. Operator proxy required.',
              FeedbackHistory, [run_id, task])
    operation('/runs/{run_id}/rsi/feedback', 'recordFeedback',
              'Append an RSI observation without changing the Run revision. Operator proxy and CSRF required.',
              FeedbackReceipt, [run_id], body=FeedbackRequest)
