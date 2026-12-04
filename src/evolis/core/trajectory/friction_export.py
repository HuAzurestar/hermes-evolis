"""Project v1 trajectory observations into a redacted, offline Dataset."""

from collections.abc import Iterable, Iterator
from datetime import timedelta
from io import StringIO
from operator import attrgetter
from typing import Protocol, cast, get_args

from ruamel.yaml import YAML

from evolis.ports.trajectory import DATASET_SCHEMA, DiagnosticEventType, FrictionDataset, RunHeader, TrajectoryEvent

__all__ = ['FrictionExportSource', 'build_friction_dataset', 'export_friction_yaml']

_DIAGNOSTICS: frozenset[str] = frozenset(get_args(DiagnosticEventType))
_MILLISECOND = timedelta(milliseconds=1)
_Observation = dict[str, str | int | None]


class FrictionExportSource(Protocol):
    """Read-only subset of a v1 store with Run enumeration."""

    def iter_headers(self) -> Iterator[RunHeader]: ...

    def iter_events(self, run_id: str) -> Iterator[TrajectoryEvent]: ...


class _YamlDumper(Protocol):
    # ruamel does not annotate its representer interface.
    default_flow_style: bool
    sort_base_mapping_type_on_output: bool

    def dump(self, data: object, stream: StringIO) -> None: ...


def _case_events(events: Iterable[TrajectoryEvent]) -> list[_Observation]:
    # Stable sort preserves append order for ties, including timezone-equivalent timestamps.
    observations = sorted((event for event in events if event.event_type in _DIAGNOSTICS), key=attrgetter('ts'))
    if not observations:
        return []
    origin = observations[0].ts
    return [
        {
            'event_type': event.event_type,
            'offset_ms': (event.ts - origin) // _MILLISECOND,
            'duration_ms': event.duration_ms,
            'error_class': event.error_class,
            'friction_code': event.friction_code,
        }
        for event in observations
    ]


def build_friction_dataset(source: FrictionExportSource) -> FrictionDataset:
    """Make one case per Run with diagnostics, in source header order.

    Each case starts at its earliest diagnostic. Relative offsets are floored
    to integer milliseconds; ordinary events neither appear nor set the origin.
    """
    cases: list[dict[str, list[_Observation]]] = []
    for header in source.iter_headers():
        events = _case_events(source.iter_events(header.run_id))
        if events:
            cases.append({'events': events})
    return FrictionDataset.model_validate({'schema': DATASET_SCHEMA, 'cases': cases})


def export_friction_yaml(source: FrictionExportSource) -> str:
    """Serialize only the validated Dataset; timing still merits review before sharing."""
    dataset = build_friction_dataset(source)
    yaml = cast(_YamlDumper, YAML(typ='safe', pure=True))
    yaml.default_flow_style = False
    yaml.sort_base_mapping_type_on_output = False
    output = StringIO()
    yaml.dump(dataset.model_dump(mode='json', exclude_none=True), output)
    return output.getvalue()
