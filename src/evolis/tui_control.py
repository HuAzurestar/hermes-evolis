"""Operator control of a live bound TUI, using an already authenticated RPC client."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
from uuid import uuid4

from .run_events import record_tui_control


def _binding(snapshot):
    return (snapshot.get('control') or {}).get('binding') or {}


async def control_tui(store, run_id, tui_session, action, rpc, *, text=None):
    """Attach to an existing runtime ID and verify its stored route before delivery.

    `rpc` must be connected to the same profile as `store`. No resume, session
    creation, fuzzy matching or fallback to the active console is permitted.
    Stop always commits revocation before contacting the host.
    """
    if action not in ('steer', 'stop'):
        raise ValueError('Expected steer or stop.')
    if not isinstance(tui_session, str) or not tui_session or tui_session != tui_session.strip():
        raise ValueError('An exact live TUI session ID is required.')
    if action == 'steer' and (not isinstance(text, str) or not text.strip()):
        raise ValueError('Steer text is required.')
    with store.binding_lock():
        snapshot = store.read(run_id)
        binding = _binding(snapshot)
        if action == 'steer' and (snapshot.get('control') or {}).get('execution_allowed') is not True:
            raise ValueError('Run execution is not permitted.')
        stop = store.set_execution(run_id, allowed=False) if action == 'stop' else None
        if stop:
            snapshot = store.read(run_id)
        result = {
            'operation_id': uuid4().hex, 'run_id': run_id, 'revision': snapshot['revision'],
            'binding_id': binding.get('binding_id'), 'tui_session_id': tui_session, 'action': action,
            'route': 'unknown', 'host_status': 'unknown', 'consumption': 'unknown',
            'execution_allowed': (snapshot.get('control') or {}).get('execution_allowed'),
            'host_interrupt': 'unknown', 'tool_outcome': 'unknown',
        }
        if stop:
            result['changed'] = stop['changed']
        if action == 'steer' and not binding.get('binding_id'):
            raise ValueError('The Run has no main Session binding.')
        record_tui_control(store, result, kind='tui_control_requested')
        try:
            if not binding.get('binding_id'):
                result['route'] = 'unbound'
                return result
            if stop and not stop['changed']:
                result['route'] = 'already_stopped'
                return result
            live = await rpc('session.activate', session_id=tui_session, omit_messages=True)
            # 647db4dd exposes the current durable conversation ID as
            # session_key, not stored_session_id (the session.create field).
            target = binding.get('session_id')
            if (not target or not isinstance(live, dict)
                    or live.get('session_id') != tui_session or live.get('session_key') != target):
                result['route'] = 'mismatch'
            elif live.get('running') is not True:
                result['route'] = 'not_running'
            else:
                result['route'] = 'matched'
                if action == 'steer':
                    reply = await rpc('session.steer', session_id=tui_session, text=text)
                    statuses = ('queued', 'rejected')
                else:
                    reply = await rpc('session.interrupt', session_id=tui_session)
                    statuses = ('interrupted', 'not_interrupted')
                status = reply.get('status') if isinstance(reply, dict) else None
                if status in statuses:
                    result['host_status'] = status
                    if action == 'stop':
                        result['host_interrupt'] = 'confirmed' if status == 'interrupted' else 'not_interrupted'
        except (OSError, TimeoutError):
            # A lost reply may have followed delivery. Never resend automatically.
            pass
        finally:
            record_tui_control(store, result, kind='tui_control_receipt')
    return result


async def hermes_control(store, profile, run_id, tui_session, action, *, text=None):
    """Use the profile's native local ticket and an existing owner only."""
    async with AsyncExitStack() as resources:
        client = None

        async def rpc(method, **params):
            nonlocal client
            try:
                from hermes_cli.gateway_client import GatewayClientError, connect_gateway
                from hermes_cli.gateway_runtime import discover_gateway_endpoint
                from hermes_constants import reset_hermes_home_override, set_hermes_home_override
            except ImportError as exc:
                raise OSError('Native Hermes gateway client unavailable') from exc
            try:
                if client is None:
                    resolved = await asyncio.to_thread(discover_gateway_endpoint, profile)
                    endpoint = resolved.endpoint
                    if (resolved.state != 'ready' or endpoint is None
                            or Path(endpoint.profile_id).resolve() != profile):
                        raise OSError('No matching live profile owner')
                    token = set_hermes_home_override(profile)
                    resources.callback(reset_hermes_home_override, token)
                    client = await resources.enter_async_context(connect_gateway(endpoint=endpoint))
                return await client.rpc(method, _timeout=3, **params)
            except GatewayClientError as exc:
                raise OSError('No confirmed reply from the Hermes owner') from exc

        return await control_tui(store, run_id, tui_session, action, rpc, text=text)


def main(argv=None):
    from .run_store import RunStore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-root', required=True, type=Path)
    parser.add_argument('--tui-session', required=True, help='Exact live runtime session ID')
    parser.add_argument('action', choices=('steer', 'stop'))
    parser.add_argument('run_id')
    parser.add_argument('--text', help='User correction, required for steer')
    args = parser.parse_args(argv)
    if ((args.action == 'steer' and not (args.text or '').strip())
            or (args.action == 'stop' and args.text is not None)):
        parser.error('Supply non-empty --text for steer only.')
    profile = args.profile_root.resolve()
    try:
        result = asyncio.run(hermes_control(RunStore(profile), profile, args.run_id,
                                            args.tui_session, args.action, text=args.text))
    except (OSError, ValueError) as exc:
        parser.exit(1, f'evolis TUI control: {exc}\n')
    print(json.dumps(result))
    if args.action == 'steer' and result['host_status'] != 'queued':
        return 1
    return 0  # A stop's success only asserts persisted Evolis revocation.


if __name__ == '__main__':
    raise SystemExit(main())
