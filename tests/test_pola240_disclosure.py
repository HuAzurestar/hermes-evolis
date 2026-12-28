"""Run disclosure verifies actual object I/O, scope and serialized byte limits."""

import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError
from starlette.responses import JSONResponse

from evolis.contracts.dashboard import openapi_document
from evolis.contracts.dashboard_disclosure import (
    BLOB_CONTENT_PATH,
    MAX_MILESTONE_BYTES,
    MAX_STREAM_BYTES,
    BlobRef,
    disclosure_stream_operation,
)
from evolis.core.query import QueryNotFound
from evolis.storage.blob_store import ProfileBlobStore
from evolis.storage.blobs import BlobStore
from evolis.storage.database import Database
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews, RunViews
from evolis.surfaces.dashboard_api.blobs import download
from evolis.surfaces.dashboard_api.read_disclosure import get_blob_preview, get_run_milestones, get_run_summary

_RUN = '1' * 32
_OTHER_RUN = '2' * 32
_URL = 'http://127.0.0.1:8765'
_HOST = b'127.0.0.1:8765'
_TASK = 'verify-' + 'x' * 119
_SESSION = '20261208_123456_abcdef'
_MARKER = (b'x-evolis-blob-action', b'download')
_PAYLOAD = bytes(range(251)) * 45000  # >10 MiB, distinguishable offsets.


def _committed(root, run_id, *, decisions=(), control=None, state='R'):
    path = root / 'evolis' / 'runs' / run_id / 'run.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = dict(schema='evolis.run/v1', run_id=run_id, revision=len(decisions),
                    definition=dict(schema='evolis.workflow/v1', id='demo', tasks=[dict(id=_TASK, rely=[])]),
                    task_states={_TASK: state}, decisions=decisions, control=control)
    path.write_text(json.dumps(snapshot), encoding='utf-8')
    return path


def _attach(root, run_id, payload):
    with Database.for_profile(root).connect() as conn:
        digest = BlobStore(root / 'evolis' / 'blobs').put(conn, payload)
        conn.execute('INSERT INTO trajectory_run_headers (run_id, header_json) VALUES (?, ?)', (run_id, '{}'))
        conn.execute('INSERT INTO trajectory_events (run_id, event_json, payload_sha) VALUES (?, ?, ?)',
                     (run_id, '{}', digest))
    return digest


def _checkout(index):
    return dict(kind='checkout', task_name=_TASK, action='attempt' if index % 2 else 'claim',
                **{'from': 'R', 'to': 'R'}, observed_at='2026-12-08T12:34:00Z',
                metadata={'internal': 'excluded-metadata'}, evidence={'internal': 'excluded-evidence'})


def _download_paths():
    paths = openapi_document()['paths']
    if BLOB_CONTENT_PATH not in paths:
        # Test the adapter with the real shared validator even before the
        # parent wires the disclosure contract into the complete API.
        profile, run_id, *_ = paths['/api/v1/profiles/{profile}/runs/{run_id}']['get']['parameters']

        def parameter(name, wire_type, *, location='query', description):
            return {'name': name, 'in': location, 'required': location == 'path', 'description': description,
                    'schema': TypeAdapter(wire_type).json_schema()}

        disclosure_stream_operation(paths, parameter, profile, run_id)
    return paths


class DisclosureTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.other = self.root / 'profiles' / 'other'
        self.other.mkdir(parents=True)
        for root in (self.root, self.other):
            (root / 'config.yaml').write_text('dashboard:\n  public_url: https://hermes.example/agent\n',
                                              encoding='utf-8')
        self.decisions = [_checkout(i) for i in range(640)]
        _committed(self.root, _RUN, decisions=self.decisions, control={'binding': {
            'session_id': _SESSION, 'session_key': 'agent:default:local:dm:fixture',
        }})
        _committed(self.root, _OTHER_RUN)
        _committed(self.other, _RUN)
        self.views = RunViews(self.root, profile='default')
        self.digest = _attach(self.root, _RUN, _PAYLOAD)
        self.other_digest = _attach(self.other, _RUN, b'other Profile payload')
        self.object_path = self.root / 'evolis' / 'blobs' / self.digest[:2] / self.digest
        self.app = FastAPI()
        self.app.state.dashboard = SimpleNamespace(
            authority=_HOST.decode(), url=_URL, public_action_origin='', operator_proxy_token='',
            run_views=ProfileViews(self.root, 'default'),
        )
        self.app.add_api_route(BLOB_CONTENT_PATH, download, methods=['GET'])
        operation_patch = patch('evolis.surfaces.dashboard_api.validation._OPERATIONS', _download_paths())
        operation_patch.start()
        self.addCleanup(operation_patch.stop)

    async def _request(self, *, headers=(_MARKER,), profile='default', run_id=_RUN, blob_id=None, query=''):
        messages = []
        path = BLOB_CONTENT_PATH.format(profile=profile, run_id=run_id, blob_id=blob_id or self.digest)
        scope = dict(type='http', asgi={'version': '3.0', 'spec_version': '2.4'}, method='GET', scheme='http',
                     path=path, root_path='', query_string=query.encode(), server=('127.0.0.1', 8765),
                     client=('127.0.0.1', 51000), headers=[(b'host', _HOST), *headers])

        async def receive():
            return {'type': 'http.request', 'body': b''}

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        status = messages[0]['status']
        response_headers = dict(messages[0]['headers'])
        return status, response_headers, [m['body'] for m in messages[1:] if m.get('body')]

    def test_l1_l2_no_original_io_and_timing(self):
        self.assertGreater(self.object_path.stat().st_size, 10 * 1024 * 1024)
        self.object_path.unlink()  # Metadata already committed; absence cannot affect L1 or L2.
        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original opened')):
            # A single descheduled sample should not dominate the shared-runner budget.
            summaries, milestones = [], []
            for _ in range(5):
                start = perf_counter()
                summary = get_run_summary(self.views, _RUN, {})
                summaries.append(perf_counter() - start)
                start = perf_counter()
                page = get_run_milestones(self.views, _RUN, {'stage': 'attempt'})
                milestones.append(perf_counter() - start)
            l1, l2 = median(summaries), median(milestones)
            preview = get_blob_preview(self.views, _RUN, {'blob_id': self.digest})
        self.assertLess(l1, 0.030)
        self.assertLess(l2, 0.100)
        self.assertEqual(summary.checkout_steps[0].stage, 'attempt')
        self.assertEqual(summary.checkout_steps[0].checkout_revision, len(self.decisions))
        self.assertIsNotNone(summary.session)
        assert summary.session is not None
        self.assertEqual(summary.session.session_url, f'https://hermes.example/agent/chat?profile=default&resume={_SESSION}')
        self.assertEqual(len(summary.blobs), 1)
        ref = summary.blobs[0]
        self.assertEqual((ref.blob_id, ref.uri, ref.byte_size), (self.digest, f'local://{self.digest}', len(_PAYLOAD)))
        self.assertIsNone(ref.preview_head)
        self.assertTrue(ref.truncated)
        self.assertFalse(preview.available)
        body = JSONResponse(page.model_dump(mode='json')).body
        self.assertLessEqual(len(body), MAX_MILESTONE_BYTES)
        self.assertNotIn(b'excluded-', body)
        self.assertNotIn(b'local://', body)
        self.assertTrue(page.truncated)
        self.assertTrue(all(item.stage == 'attempt' for item in page.items))
        next_page = get_run_milestones(self.views, _RUN, {'stage': 'attempt',
                                                        'before_revision': page.next_before_revision})
        self.assertEqual(page.items[-1].revision - 2, next_page.items[0].revision)

    def test_preview_sidecar_is_optional_bounded_and_redacted(self):
        sidecar = self.root / 'evolis' / 'blob-previews' / self.digest[:2] / self.digest
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text('é' * 256, encoding='utf-8')
        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original opened')):
            preview = get_blob_preview(self.views, _RUN, {'blob_id': self.digest})
            self.assertTrue(preview.available)
            self.assertEqual(preview.preview_head, 'é' * 256)
            for text in ('é' * 257, 'secret: hidden'):
                sidecar.write_text(text, encoding='utf-8')
                unavailable = get_blob_preview(self.views, _RUN, {'blob_id': self.digest})
                self.assertFalse(unavailable.available)
                self.assertTrue(unavailable.truncated)
        with self.assertRaises(ValidationError):
            BlobRef.model_validate(preview.model_dump(exclude={'available'}) | {'preview_head': 'é' * 257})
        s3 = BlobRef.model_validate(preview.model_dump(exclude={'available'}) | {'uri': 's3://opaque-key'})
        self.assertEqual(s3.uri, 's3://opaque-key')

    def test_summary_only_exposes_safe_session_and_approval_facts(self):
        candidate = dict(kind='task_tool_finished', task_name=_TASK, call_id='candidate', claim_id='claim',
                         binding_id='binding', result={'head_sha': 'a' * 40, 'authorization': {'expires': 1},
                                                       'private_candidate': 'never included'})
        wait = dict(kind='interaction_wait', task_name=_TASK, claim_id='claim', binding_id='binding', to='B',
                    development_approval_call='candidate', private_wait='never included')
        binding = dict(session_id='unsafe-session-id', binding_id='binding', session_key='excluded')
        control = dict(binding=binding, execution_allowed=True,
                       claims={_TASK: dict(claim_id='claim', binding_id='binding')})
        _committed(self.root, _RUN, decisions=[candidate, wait], control=control, state='B')
        summary = get_run_summary(self.views, _RUN, {})
        self.assertIsNone(summary.session)
        self.assertIsNotNone(summary.approval)
        assert summary.approval is not None
        self.assertEqual((summary.approval.status, summary.approval.candidate_head), ('expired', 'a' * 40))
        self.assertNotIn('never included', summary.model_dump_json())
        self.assertNotIn('excluded', summary.model_dump_json())

    async def test_l3_requires_explicit_local_access_to_original(self):
        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original opened')):
            for headers in ((), (_MARKER, _MARKER), (_MARKER, (b'origin', b'https://unrelated.example'))):
                status, _, _ = await self._request(headers=headers)
                self.assertEqual(status, 403)
            for params in ({'profile': 'other'}, {'run_id': _OTHER_RUN}, {'blob_id': self.other_digest}):
                status, _, _ = await self._request(**params)
                self.assertEqual(status, 404)
        with self.assertRaises(QueryNotFound):
            get_blob_preview(RunViews(self.other), _RUN, {'blob_id': self.digest})
        status, _, data = await self._request(profile='other', blob_id=self.other_digest)
        self.assertEqual(status, 200)
        self.assertEqual(data, [b'other Profile payload'])

    async def test_range_and_offset_return_exact_bounded_chunks(self):
        with patch('evolis.storage.blob_store.os.pread', wraps=os.pread) as reads:
            offset = 10 * 1024 * 1024 + 105
            status, headers, chunks = await self._request(headers=(_MARKER, (b'range', f'bytes={offset}-'.encode())))
            self.assertEqual(status, 206)
            self.assertEqual(headers[b'content-range'], f'bytes {offset}-{len(_PAYLOAD) - 1}/{len(_PAYLOAD)}'.encode())
            self.assertEqual(b''.join(chunks), _PAYLOAD[offset:])
            self.assertGreater(len(chunks), 1)
            self.assertLessEqual(max(map(len, chunks)), 64 * 1024)
            self.assertEqual(sum(call.args[1] for call in reads.call_args_list), len(_PAYLOAD) - offset)
            self.assertEqual(reads.call_args_list[0].args[2], offset)
        status, headers, chunks = await self._request(query='offset=13&limit=42')
        self.assertEqual((status, headers[b'content-length'], b''.join(chunks)), (206, b'42', _PAYLOAD[13:55]))
        self.assertEqual(headers[b'content-disposition'], b'attachment')
        status, _, chunks = await self._request()
        self.assertEqual((status, sum(map(len, chunks))), (206, MAX_STREAM_BYTES))

    async def test_invalid_window_rejected_without_opening_original(self):
        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original opened')):
            status, headers, _ = await self._request(query=f'offset={len(_PAYLOAD)}')
            self.assertEqual((status, headers[b'content-range']), (416, f'bytes */{len(_PAYLOAD)}'.encode()))
            for query, headers in (
                ('limit=1&limit=2', ()), ('limit=1048577', ()), ('offset=1', ((b'range', b'bytes=0-1'),)),
                ('', ((b'range', b'bytes=1-0'),)), ('', ((b'range', b'bytes=0-1048576'),)),
                ('', ((b'range', b'bytes=0-1,8-9'),)), ('X-Evolis-Blob-Action=download', ()),
            ):
                status, _, _ = await self._request(query=query, headers=(_MARKER, *headers))
                self.assertEqual(status, 400)

    async def test_size_and_non_redirected_storage_required(self):
        self.object_path.write_bytes(b'wrong size')
        status, _, _ = await self._request()
        self.assertEqual(status, 503)
        other_object = self.other / 'evolis' / 'blobs' / self.other_digest[:2] / self.other_digest
        self.object_path.unlink()
        self.object_path.symlink_to(other_object)
        status, _, _ = await self._request()
        self.assertEqual(status, 404)
        self.object_path.unlink()
        self.object_path.parent.rmdir()
        self.object_path.parent.symlink_to(other_object.parent, target_is_directory=True)
        status, _, _ = await self._request()
        self.assertEqual(status, 404)
