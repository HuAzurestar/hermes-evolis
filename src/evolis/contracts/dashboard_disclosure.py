"""Wire models for the progressively disclosed Run views."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, field_validator

from .dashboard_mutations import Count, RunId, WireModel

__all__ = [
    'BLOB_CONTENT_PATH', 'MAX_MILESTONE_BYTES', 'MAX_PREVIEW_BYTES', 'MAX_STREAM_BYTES',
    'BlobId', 'BlobPreview', 'BlobRef',
    'CheckoutStage', 'CheckoutStep', 'MilestonePage', 'RunApproval', 'RunDisclosureSummary',
    'RunSessionLink', 'disclosure_operations', 'disclosure_stream_operation',
]

MAX_PREVIEW_BYTES = 512
MAX_MILESTONE_BYTES = 16_384
MAX_STREAM_BYTES = 1024 * 1024
BLOB_CONTENT_PATH = '/api/v1/profiles/{profile}/runs/{run_id}/blobs/{blob_id}/content'

BlobId = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
PreviewText = Annotated[str, StringConstraints(min_length=1, max_length=MAX_PREVIEW_BYTES)]
CheckoutStage = Literal['claim', 'attempt', 'success', 'fail', 'revise', 'blocked']
TaskState = Literal['C', 'P', 'R', 'Q', 'B', 'E', 'F', 'S']


class BlobRef(WireModel):
    blob_id: BlobId
    uri: Annotated[str, StringConstraints(pattern=r'^(local|s3)://[A-Za-z0-9_-]{1,128}$')]
    byte_size: Annotated[int, Field(ge=0, le=2**63 - 1)]
    mime: Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$')]
    preview_head: PreviewText | None
    truncated: bool

    @field_validator('preview_head')
    @classmethod
    def bound_preview(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode('utf-8')) > MAX_PREVIEW_BYTES:
            raise ValueError('Preview exceeds the UTF-8 byte limit.')
        return value


class CheckoutStep(WireModel):
    task_name: Identifier
    state: TaskState
    stage: CheckoutStage | None
    checkout_revision: Count | None


class RunApproval(WireModel):
    status: Literal['pending', 'expired']
    task_name: Identifier
    candidate_head: Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{40}$')]
    expires_at: AwareDatetime | None


class RunSessionLink(WireModel):
    session_id: Identifier
    session_url: str | None
    resume_command: str


class RunDisclosureSummary(WireModel):
    run_id: RunId
    workflow_id: Identifier
    revision: Count
    checkout_steps: list[CheckoutStep]
    approval: RunApproval | None
    session: RunSessionLink | None
    blobs: list[BlobRef]
    blobs_truncated: bool


class CheckoutMilestone(WireModel):
    revision: Count
    task_name: Identifier
    stage: CheckoutStage
    state_before: TaskState
    state_after: TaskState
    accepted: bool
    observed_at: AwareDatetime | None


class MilestonePage(WireModel):
    run_id: RunId
    revision: Count
    stage: CheckoutStage | None
    items: list[CheckoutMilestone]
    next_before_revision: Count | None
    truncated: bool


class BlobPreview(BlobRef):
    available: bool


def disclosure_operations(operation, parameter, run_id):
    path = '/runs/{run_id}'
    blob_id = parameter('blob_id', BlobId, location='path', description='Opaque Run-scoped blob identifier.')
    operation(path + '/summary', 'getRunSummary', 'Read checkout steps and lightweight metadata only.',
              RunDisclosureSummary, [run_id])
    operation(path + '/milestones', 'getRunMilestones', 'Read newest-first checkout milestones (at most 16 KiB).',
              MilestonePage, [run_id, parameter('stage', CheckoutStage, description='Exact checkout stage.'),
                              parameter('before_revision', Count, description='Exclusive revision cursor.')])
    operation(path + '/blobs/{blob_id}/preview', 'getRunBlobPreview',
              'Read only an independently stored preview, when available.', BlobPreview, [run_id, blob_id])


def disclosure_stream_operation(paths, parameter, profile, run_id):
    """The binary operation is not a JSON DTO or the existing SSE stream."""
    blob_id = parameter('blob_id', BlobId, location='path', description='Opaque Run-scoped blob identifier.')
    limit_type = Annotated[int, Field(ge=1, le=MAX_STREAM_BYTES)]
    offset = parameter('offset', Count, description='Zero-based byte offset; cannot be combined with Range.')
    limit = parameter('limit', limit_type, description='Maximum bytes (defaults to 1 MiB); excludes Range.')
    response_headers = {
        'Accept-Ranges': {'schema': {'type': 'string', 'const': 'bytes'}},
        'Content-Length': {'schema': {'type': 'integer', 'minimum': 0, 'maximum': MAX_STREAM_BYTES}},
        'Content-Disposition': {'schema': {'type': 'string', 'const': 'attachment'}},
        'Cache-Control': {'schema': {'type': 'string', 'const': 'no-store'}},
    }
    content_range = {'schema': {'type': 'string'}, 'description': 'Returned byte span and full object size.'}
    binary = {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}},
              'headers': response_headers}
    # The Dashboard shared parser consumes path/query parameters only; the
    # binary adapter owns header validation and does not accept query aliases.
    paths[BLOB_CONTENT_PATH] = {'get': {
        'operationId': 'openRunBlob',
        'description': 'Explicit, bounded attachment download. Never prefetch. Requires the header '
                       '`X-Evolis-Blob-Action: download`. Optional `Range: bytes=start-end` or `bytes=start-` '
                       'selects one byte window instead of offset/limit.',
        'parameters': [profile, run_id, blob_id, offset, limit],
        'x-evolis-request-headers': {'X-Evolis-Blob-Action': {'required': True, 'value': 'download'},
                                    'Range': {'required': False, 'format': 'bytes=start-end or bytes=start-'}},
        'responses': {
            '200': {'description': 'Complete object within the transfer limit.', **binary},
            '206': {'description': 'Partial object, with Content-Range.', **binary,
                    'headers': {**response_headers, 'Content-Range': content_range}},
            '400': {'description': 'Invalid query, header or duplicate parameter.'},
            '403': {'description': 'Explicit marker or operator scope missing.'},
            '404': {'description': 'Run or scoped blob not found.'},
            '416': {'description': 'Unsatisfiable range, with Content-Range: bytes */size.',
                    'headers': {'Content-Range': content_range, 'Accept-Ranges': response_headers['Accept-Ranges']}},
            '503': {'description': 'Blob storage unavailable.'},
        },
    }}
