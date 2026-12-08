"""Read-only Profile index for the same scope used by Dashboard pages."""

from evolis.contracts.dashboard import ProfileList
from evolis.core.config.profile import dashboard_profiles, valid_name
from evolis.core.query import QueryNotFound
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews, RunViews

__all__ = ['list_profiles']


def list_profiles(_views, dashboard, params):
    views = dashboard.run_views
    if isinstance(views, ProfileViews):
        profiles = sorted(dashboard_profiles(views.data_root))
        default = 'default'
        initial = views.initial_profile if views.initial_profile in profiles else default
    elif isinstance(views, RunViews) and not views.platform_preview:
        default = initial = views.profile or views.queries.root.name
        if not valid_name(default):
            raise QueryNotFound('Unknown Dashboard Profile')
        profiles = [default]
    else:
        raise QueryNotFound('No Profile index is available in this mode')
    current = params.get('current', initial)
    if current not in profiles:
        raise QueryNotFound('Unknown Dashboard Profile')
    return ProfileList(profiles=profiles, default_profile=default, current_profile=current)
