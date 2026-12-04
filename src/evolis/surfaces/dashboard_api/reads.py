"""HTTP-independent Dashboard v1 read projections for one authorized Profile."""

from .read_insights import insights
from .read_runs import get_run, list_runs
from .read_system import system
from .read_trajectory import trajectory_events, trajectory_tree

__all__ = ['list_runs', 'get_run', 'trajectory_tree', 'trajectory_events', 'insights', 'system']
