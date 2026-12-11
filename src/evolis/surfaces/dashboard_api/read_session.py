"""Session targets derived from the selected Profile and committed binding."""

import re
from urllib.parse import urlencode, urlsplit

from ruamel.yaml import YAML, YAMLError

from evolis.core.config.profile import valid_name
from evolis.surfaces.dashboard.dashboard_interaction import secure_origin

from .read_common import safe_identifier

__all__ = ['session_fields', 'session_context']

_HERMES_SESSION = re.compile(r'(?:local-[0-9a-f]{64}|[0-9]{8}_[0-9]{6}_[0-9a-f]{6,12})')
_MOUNT = re.compile(r'(?:/[A-Za-z0-9_-][A-Za-z0-9._~-]*)*/?')
_VISIBLE_ASCII = re.compile(r'[!-~]+')


def _public_url(path):
    try:
        with path.open(encoding='utf-8') as config:
            text = config.read(256 * 1024 + 1)
        if len(text) > 256 * 1024:
            return None
        source = YAML(typ='safe').load(text)
        dashboard = source.get('dashboard') if isinstance(source, dict) else None
        url = dashboard.get('public_url') if isinstance(dashboard, dict) else None
        if not isinstance(url, str) or not _VISIBLE_ASCII.fullmatch(url):
            return None
        parts = urlsplit(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        if (url == origin + parts.path and _MOUNT.fullmatch(parts.path) and secure_origin(origin)
                and re.fullmatch(r'[A-Za-z0-9.-]+|::1', parts.hostname or '')):
            return url.rstrip('/')
    except (OSError, ValueError, YAMLError):
        return None
    return None


def session_context(views):
    root = views.queries.root
    scoped = root.parent.name == 'profiles'
    name = views.profile or (root.name if scoped else 'default')
    public_url = _public_url(root / 'config.yaml')
    if public_url is None and scoped:
        public_url = _public_url(root.parent.parent / 'config.yaml')
    return name, public_url


def session_fields(binding, context):
    session_id = safe_identifier(binding.get('session_id'))
    profile, public_url = context
    if not session_id or not _HERMES_SESSION.fullmatch(session_id) or not valid_name(profile):
        return {'session_id': session_id}
    key = binding.get('session_key')
    if not isinstance(key, str) or not key.startswith(f'agent:{profile}:'):
        return {'session_id': session_id}
    query = urlencode({'profile': profile, 'resume': session_id})
    return {'session_id': session_id, 'host_kind': 'hermes',
            'session_url': f'{public_url}/chat?{query}' if public_url else None,
            'resume_command': f'hermes --profile {profile} --tui --resume {session_id}'}
