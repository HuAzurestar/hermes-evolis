"""Redacted Dashboard trajectory wire models."""
from pydantic import AwareDatetime, Field

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = ['TrajectoryNode', 'TrajectoryTreePage', 'TrajectoryEvent', 'TrajectoryEventPage']


class TrajectoryNode(WireModel):
    node_id: NonEmpty
    parent_id: NonEmpty | None
    task_name: NonEmpty | None
    label: NonEmpty
    narration: str | None = Field(description='Redacted display text, never original prompt or tool payload.')
    occurred_at: AwareDatetime


class TrajectoryTreePage(WireModel):
    items: list[TrajectoryNode]
    next_cursor: NonEmpty | None


class TrajectoryEvent(WireModel):
    event_id: NonEmpty
    node_id: NonEmpty | None
    task_name: NonEmpty | None
    track: NonEmpty
    kind: NonEmpty
    occurred_at: AwareDatetime
    turn_group: NonEmpty | None = None
    provider: NonEmpty | None = None
    model: NonEmpty | None = None
    tool: NonEmpty | None = None
    duration_ms: Count | None = None
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    outcome: str | None
    summary: str | None = Field(description='Redacted event summary. No original payload or payload reference.')


class TrajectoryEventPage(WireModel):
    items: list[TrajectoryEvent]
    next_cursor: NonEmpty | None
