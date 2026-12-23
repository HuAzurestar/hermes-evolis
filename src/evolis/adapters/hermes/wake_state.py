"""Profile lease, durable requests, and transport-specific wake state."""
import argparse
import json
import logging
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from copy import copy
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

from ...core import run_events  # noqa: TID252 - relocatable Hermes payload
from ...core.session_binding import is_local_route, terminal_state  # noqa: TID252 - relocatable Hermes payload
from .wake_lease import heartbeat_versions, lease_status, version_warning

try:
    import fcntl
except ImportError:
    fcntl = None

__all__ = ['LEASE_SECONDS', 'WAKE_MAX_SECONDS', 'WAKE_RETRY_SECONDS', 'WakeLease', 'WakeState',
           'deliver_to_host', 'wake_request_scope']

LOG = logging.getLogger(__name__)
LEASE_SECONDS = 8
_MAX_TIMESTAMP = 253402300799  # Last representable UTC second.
_PROCESS_WAKE_ID = uuid4().hex
WAKE_RETRY_SECONDS = 120
WAKE_MAX_SECONDS = 3600


def deliver_to_host(ctx, text: str, route: str) -> bool:
    """Last-hop transport; callers must already hold the wake reservation."""
    if not route or not text or ctx._gateway_injection_allowed() is not True:
        return False
    return ctx.inject_message(text, session_key=route) is True


class WakeLease:
    """Keep one kernel fence during delivery, with an expiring owner between ticks.

    A stale heartbeat never overrides a kernel lock held by a live dispatcher.
    In particular, a stalled provider call cannot cause overlapping sends.
    """

    def __init__(self, root):
        self.path = Path(root) / 'evolis' / 'wake.lease'
        self._last_mismatch = None
        self.refresh = None

    @property
    def owner(self):
        return f'{os.getpid()}:{_PROCESS_WAKE_ID}'

    @contextmanager
    def tick(self, *, handoff=None, resident=False):
        # Hermes production supervisors currently run on POSIX. On an
        # unsupported host, fail closed instead of running without exclusion.
        if fcntl is None:
            yield False
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+', encoding='ascii') as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                state = json.loads(lease.read(1024))
                live = 0 <= monotonic() - state['heartbeat'] < LEASE_SECONDS
            except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
                state, live = {}, False
            if live and state.get('owner') != self.owner and not (resident and state.get('daemon') is True):
                yield False
                return

            versions = {'daemon': True} if resident else heartbeat_versions(self.path.parent.parent)
            mismatch = version_warning(versions) == 'plugin_version_mismatch'
            if mismatch and versions != self._last_mismatch:
                LOG.warning('plugin_version_mismatch: running=%s installed=%s; restart the host Gateway',
                            versions['running_plugin_version'], versions['installed_plugin_version'])
            self._last_mismatch = versions if mismatch else None

            def heartbeat(owner, pid):
                # A grant is not evidence about the peer's loaded code.
                fields = versions if owner == self.owner else {'handoff': True}
                lease.seek(0)
                json.dump({'owner': owner, 'pid': pid, 'heartbeat': monotonic(), **fields}, lease)
                lease.truncate()
                lease.flush()

            heartbeat(self.owner, os.getpid())
            if not live:
                LOG.info('Profile wake lease acquired (pid=%s)', os.getpid())
            if resident:
                self.refresh = lambda: heartbeat(self.owner, os.getpid())
            try:
                yield True
            finally:
                if resident:
                    self.refresh = None
                    lease.seek(0)
                    lease.truncate()
                else:
                    peer = handoff() if handoff else None
                    heartbeat(*(peer or (self.owner, os.getpid())))


class WakeState:
    """A separate Profile database: no Run revision is spent on transport state."""

    def __init__(self, root, *, clock=time):
        self.path = Path(root) / 'evolis' / 'wake.sqlite3'
        self.clock = clock
        self.needs_peer = False

    @contextmanager
    def connect(self, *, readonly=False):
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            if readonly:
                db.execute('PRAGMA query_only=ON')
                db.execute('PRAGMA busy_timeout=25')
                yield db
                return
            db.execute('CREATE TABLE IF NOT EXISTS wake_requests (run_id TEXT, delivery_id TEXT, '
                       'transport_scope TEXT, revision INTEGER NOT NULL, '
                       'PRIMARY KEY (run_id, delivery_id, transport_scope))')
            db.execute('CREATE TABLE IF NOT EXISTS wake_attempts (run_id TEXT, delivery_id TEXT, '
                       'transport_scope TEXT, facts TEXT NOT NULL, '
                       'PRIMARY KEY (run_id, delivery_id, transport_scope))')
            db.execute('CREATE TABLE IF NOT EXISTS wake_peers (owner TEXT PRIMARY KEY, pid INTEGER NOT NULL, '
                       'seen REAL NOT NULL, last_grant REAL NOT NULL)')
            yield db

    def participate(self, owner):
        """Advertise a live host without touching the Run store or scanning."""
        now = monotonic()
        with self.connect() as db:
            # A concurrent heartbeat may commit just after this sample.
            db.execute('DELETE FROM wake_peers WHERE seen < ? OR seen > ?',
                       (now - LEASE_SECONDS, now + LEASE_SECONDS))
            db.execute('INSERT INTO wake_peers VALUES (?, ?, ?, 0) '
                       'ON CONFLICT (owner) DO UPDATE SET seen=excluded.seen', (owner, os.getpid(), now))

    def grant(self, owner):
        with self.connect() as db:
            db.execute('UPDATE wake_peers SET last_grant=? WHERE owner=?', (monotonic(), owner))

    def handoff(self):
        """Find the least recently scheduled live peer after native refusal."""
        return self.peer() if self.needs_peer else None

    def peer(self):
        now = monotonic()
        with self.connect() as db:
            return db.execute('SELECT owner, pid FROM wake_peers WHERE pid != ? AND seen BETWEEN ? AND ? '
                              'ORDER BY last_grant, owner LIMIT 1',
                              (os.getpid(), now - LEASE_SECONDS, now + LEASE_SECONDS)).fetchone()

    def enqueue(self, snapshot, delivery_id, transport_scope):
        with self.connect() as db:
            db.execute('INSERT INTO wake_requests VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING',
                       (snapshot['run_id'], delivery_id, transport_scope, snapshot['revision']))

    def requests(self):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            return db.execute('SELECT run_id, delivery_id, transport_scope FROM wake_requests '
                              'ORDER BY rowid').fetchall()

    def acknowledge(self, run_id, delivery_id, scope):
        with self.connect() as db:
            db.execute('DELETE FROM wake_requests WHERE run_id=? AND delivery_id=? AND transport_scope=?',
                       (run_id, delivery_id, scope))

    def drain(self, store, handlers, stopped):
        """Try durable requests in order; the caller holds the lease."""
        for run_id, delivery_id, scope in self.requests():
            if stopped.is_set():
                return
            try:
                snapshot = store.read(run_id)
            except FileNotFoundError:
                self.acknowledge(run_id, delivery_id, scope)
                continue
            current = scope == wake_request_scope(snapshot) and not terminal_state(snapshot)
            if not current or not any(handler(snapshot, delivery_id) for handler in handlers.values()):
                self.acknowledge(run_id, delivery_id, scope)

    def attempt(self, run_id, delivery_id, scope):
        if not self.path.is_file():
            return {}
        with self.connect() as db:
            row = db.execute('SELECT facts FROM wake_attempts WHERE run_id=? AND delivery_id=? AND transport_scope=?',
                             (run_id, delivery_id, scope)).fetchone()
        facts = json.loads(row[0]) if row else {}
        if scope != 'cli_resume' and facts.get('status') == 'refused':
            self.needs_peer = True
        return facts

    def record(self, run_id, delivery_id, scope, facts):
        with self.connect() as db:
            db.execute('INSERT INTO wake_attempts VALUES (?, ?, ?, ?) '
                       'ON CONFLICT (run_id, delivery_id, transport_scope) DO UPDATE SET facts=excluded.facts',
                       (run_id, delivery_id, scope, json.dumps(facts)))
        if scope != 'cli_resume' and facts.get('status') == 'refused':
            self.needs_peer = True

    def clear_stale(self, now):
        with self.connect() as db:
            return db.execute("DELETE FROM wake_attempts WHERE json_extract(facts, '$.next_retry_at') <= ?",
                              (now,)).rowcount

    def attempts(self, run_id):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            rows = db.execute('SELECT facts FROM wake_attempts WHERE run_id=? ORDER BY rowid', (run_id,)).fetchall()
        return sorted((json.loads(row[0]) for row in rows), key=lambda row: row['at'])


    def current_attempt(self, snapshot, offer):
        """Bounded read for the current delivery only. Never create/migrate a DB from a GET."""
        if self.path.is_symlink() or not self.path.is_file():
            return None
        route = wake_request_scope(snapshot)
        try:
            with self.connect(readonly=True) as db:
                rows = db.execute('SELECT transport_scope, facts FROM wake_attempts WHERE run_id=? AND delivery_id=?',
                                  (snapshot['run_id'], offer['delivery_id']))
                eligible = (json.loads(raw) for scope, raw in rows if isinstance(scope, str)
                            and scope.partition(':')[0] == route and isinstance(raw, str))
                return max((item for item in eligible if _matches_attempt(item, snapshot, offer)),
                           key=lambda item: item['at'], default=None)
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            return None

    def retry_clarify(self, retry, snapshot, scope, delivery_id=None):
        """Run legacy offer/consumption fences inside the lease, with scoped state."""
        target = retry._target(snapshot)
        if not target or (delivery_id is not None and target[0]['delivery_id'] != delivery_id):
            return False
        offer, _binding, _offline = target
        did = offer['delivery_id']
        rid = snapshot['run_id']
        now = self.clock()
        if _admitted(retry, snapshot, offer):
            return True  # Stay pending until the consumer or a superseding decision settles it.
        previous = self.attempt(rid, did, scope)
        if now < previous.get('next_retry_at', 0) <= now + WAKE_MAX_SECONDS:
            return True
        before = previous.get('backoff_seconds', 0) if previous.get('status') == 'refused' else 0
        delay = min(WAKE_MAX_SECONDS, max(WAKE_RETRY_SECONDS, before * 2))
        status, channel, reason, native_reason = self._deliver_clarify(retry, snapshot, target, did)
        if status == 'scheduled' and (channel == 'native' or reason == 'gateway_admitted'):
            run_events.record_delivery(retry.store, snapshot, offer, 'delivery_accepted', offer['origin_turn_id'])
        if status == 'skipped':
            return True
        now = self.clock()
        delay = WAKE_RETRY_SECONDS if status == 'scheduled' else delay
        facts = dict(kind='clarify_wake_attempt', attempt_id=uuid4().hex, delivery_id=did,
                     task_name=offer['candidate']['task_name'], status=status, channel=channel, reason=reason,
                     native_reason=native_reason, at=now, backoff_seconds=delay, next_retry_at=now + delay,
                     transport_scope=scope, revision=snapshot['revision'], binding_id=offer['candidate']['binding_id'],
                     claim_id=offer['candidate']['claim_id'])
        self.record(rid, did, scope, facts)
        return True

    def _deliver_clarify(self, retry, snapshot, target, did):
        # Don't start a second CLI against a live TUI while a peer can try.
        defer_cli = wake_request_scope(snapshot) == 'tui' and self.peer() is not None
        if defer_cli:
            retry = copy(retry)
            retry.resume = lambda *_: {'status': 'disabled', 'reason': 'native_refused'}
        status, channel, reason, native_reason = retry._deliver_wake(snapshot, target, f'[Evolis continuation:{did}]')
        if defer_cli and native_reason == 'native_refused':
            return status, 'native', 'native_refused', None
        return status, channel, reason, native_reason


def _matches_attempt(item, snapshot, offer):
    if not isinstance(item, dict) or item.get('kind') != 'clarify_wake_attempt':
        return False
    candidate = offer['candidate']
    revision = item.get('revision', snapshot['revision'])
    return (item.get('delivery_id') == offer['delivery_id'] and item.get('task_name') == candidate['task_name']
            and type(item.get('at')) in (int, float) and 0 < item['at'] < _MAX_TIMESTAMP
            and isinstance(item.get('attempt_id'), str)
            and type(revision) is int and 0 < revision <= snapshot['revision']
            and all(item.get(key, candidate[key]) == candidate[key] for key in ('binding_id', 'claim_id')))


def _admitted(retry, snapshot, offer):
    rows = run_events.read_delivery_observations(retry.binding.profile_root, snapshot['run_id'],
                                                 snapshot['revision'], offer['delivery_id'])
    candidate = offer['candidate']
    return any(row['kind'] == 'delivery_accepted' and row['binding_id'] == candidate['binding_id']
               and row['task_name'] == candidate['task_name'] for row in rows)


def wake_request_scope(snapshot):
    """Derive a transport family from the committed route, not HTTP input."""
    control = snapshot.get('control') or {}
    binding = control.get('binding') or {}
    if (control.get('session_ended') or {}).get('local_wake') is True and not binding.get('session_key'):
        return 'cli_resume'
    return 'tui' if is_local_route(binding.get('session_key') or '') else 'gateway'


def _main():
    parser = argparse.ArgumentParser(description='Inspect or maintain Profile wake state')
    parser.add_argument('action', choices=('status', 'clear-stale'))
    parser.add_argument('--profile-root', type=Path, required=True)
    args = parser.parse_args()
    root = args.profile_root.expanduser().resolve()
    if not (root / 'evolis').is_dir():
        parser.error('Expected an existing Evolis Profile')
    if args.action == 'clear-stale':
        sys.stdout.write(json.dumps({'cleared': WakeState(root).clear_stale(time())}) + '\n')
        return
    report = lease_status(root, LEASE_SECONDS)
    sys.stdout.write(json.dumps(report) + '\n')


if __name__ == '__main__':
    _main()
