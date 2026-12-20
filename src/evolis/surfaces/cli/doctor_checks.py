"""Read-only diagnostics for the selected managed Profile."""

import os
import re
import stat
import sys
from io import StringIO
from pathlib import Path
from sqlite3 import Error as SQLiteError

from dotenv.parser import parse_stream

from evolis.adapters.hermes.wake_lease import lease_status
from evolis.adapters.hermes.wake_state import LEASE_SECONDS
from evolis.core.config.environment import MASTER_KEY_ENV, environment_value, github_token_reference
from evolis.core.config.migrate import legacy_dotenv_names
from evolis.core.config.profile import is_managed
from evolis.core.run_store import RunStore
from evolis.core.secrets.env_secrets import vault_health
from evolis.core.secrets.grants import ClaimRef, outstanding_claims
from evolis.core.session_binding import terminal_state

__all__ = ['report']

_MAX_DOTENV_BYTES = 1024 * 1024
_TOKEN_NAMES = frozenset({
    MASTER_KEY_ENV, 'MULTICA_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN',
    'GITHUB_ENTERPRISE_TOKEN', 'EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN',
})
_REFERENCE = re.compile(r'\$\{[A-Za-z_][A-Za-z_0-9]*\}', re.ASCII)


def _dotenv_text(path: Path) -> str:
    if path.is_symlink():
        raise ValueError('Unsafe dotenv path.')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Invalid dotenv file.')
        text = stream.read(_MAX_DOTENV_BYTES + 1)
    if len(text) > _MAX_DOTENV_BYTES:
        raise ValueError('Dotenv file exceeds the diagnostic limit.')
    return text.decode('utf-8-sig')


def _dotenv_checks(profile: Path, name: str) -> list[str]:
    try:
        text = _dotenv_text(profile / '.env')
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return ['WARNING: Profile .env was not inspected; check that it is a readable regular file under 1 MiB.']
    settings = set()
    has_tokens = False
    malformed = False
    legacy_names = legacy_dotenv_names()
    for entry in parse_stream(StringIO(text)):
        malformed |= entry.error
        if entry.key is not None and entry.value is not None and entry.key in legacy_names:
            settings.add(entry.key)
        if entry.value and (entry.key in _TOKEN_NAMES or github_token_reference(entry.key)):
            has_tokens |= not bool(_REFERENCE.fullmatch(entry.value))
    lines = []
    if settings:
        lines.append(f'WARNING: Deprecated Profile .env settings: {", ".join(sorted(settings))}. '
                     f'Run `evolis config migrate --profile {name}` and review the migrated configuration.')
    if has_tokens:
        lines.append('WARNING: Plaintext Evolis credential settings in Profile .env. Review and rotate exposed '
                     'credentials with their issuer; remove legacy entries only after verifying replacement access.')
    if malformed:
        lines.append('WARNING: Profile .env contains invalid assignments; review it locally and rerun doctor.')
    return lines


def _claim_current(snapshot: dict, claim: ClaimRef) -> bool:
    control = snapshot.get('control') or {}
    current = (control.get('claims') or {}).get(claim.task) or {}
    return (not terminal_state(snapshot) and snapshot['task_states'].get(claim.task) in ('R', 'B', 'Q')
            and current.get('claim_id') == claim.claim_id)


def _committed_run(profile: Path, store: RunStore, run_id: str) -> dict | None:
    path = profile / 'evolis' / 'runs' / run_id / 'run.json'
    try:
        if path.resolve() == path and path.is_file():
            return store.read(run_id)
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _grant_checks(profile: Path) -> list[str]:
    try:
        outstanding = outstanding_claims(profile)
    except (OSError, RuntimeError, SQLiteError, ValueError):
        return ['WARNING: Grant journal was not verified; check the Profile database before revoking anything.']
    store = RunStore(profile)
    snapshots = {run_id: _committed_run(profile, store, run_id)
                 for run_id in {claim.run_id for claim in outstanding}}
    stale = unknown = 0
    for claim in outstanding:
        snapshot = snapshots[claim.run_id]
        try:
            if snapshot is None:
                unknown += 1
            elif not _claim_current(snapshot, claim):
                stale += 1
        except (AttributeError, TypeError):
            unknown += 1
    lines = []
    if stale:
        lines.append(f'WARNING: {stale} residual Grant(s) for ended or superseded claims. '
                     'Ask the Profile operator to revoke the affected grants through the trusted Grant workflow; '
                     'do not edit the audit journal.')
    if unknown:
        lines.append(f'WARNING: {unknown} outstanding Grant(s) lack a verifiable Run snapshot. '
                     'Check the Profile Run history before deciding whether to revoke them.')
    return lines or ['OK        grant_journal: no outstanding Grants for ended or superseded claims']


def _checks(profile: Path, name: str) -> list[str]:
    """Return operator guidance without rendering dotenv values or Grant metadata."""
    vault = {
        'absent': 'SKIPPED   secret_vault: no encrypted vault configured',
        'healthy': 'OK        secret_vault: encrypted index authenticated',
        'unavailable': 'WARNING: Secret vault could not be verified. Check the original key source, file permissions '
                       'and interrupted transactions before attempting recovery; do not delete the vault.',
    }[vault_health(profile)]
    lines = [vault, *_grant_checks(profile), *_dotenv_checks(profile, name)]
    lease = lease_status(profile, LEASE_SECONDS)
    if warning := lease.get('warning'):
        lines.append(f"WARNING: {warning}: wake.lease pid={lease['pid']} "
                     f"running={lease['running_plugin_version'] or 'unknown'} "
                     f"installed={lease['installed_plugin_version'] or 'unknown'}. "
                     f"External CI monitoring may be incomplete. {lease['action']}")
    if environment_value('EVOLIS_ALLOW_LOCAL_CLI_WAKE') is not None:
        lines.append('WARNING: EVOLIS_ALLOW_LOCAL_CLI_WAKE is deprecated. '
                     'Set allow_local_cli_wake in the Profile evolis.yaml instead.')
    return lines


def report(profile: Path, name: str) -> None:
    if is_managed(profile):
        for line in _checks(profile, name):
            sys.stderr.write(line + '\n')
