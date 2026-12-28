"""Translate HTTP encodings to the frozen Dashboard wire types."""

import json
import re
from datetime import datetime

from fastapi import Request
from pydantic import AwareDatetime, TypeAdapter

from evolis.contracts.dashboard import WireModel, openapi_document

from .access import APIError

__all__ = ['read_body', 'read_parameters']

_MAX_BODY_BYTES = 64 * 1024
_OPERATIONS = openapi_document()['paths']
_INTEGER = re.compile(r'[0-9]{1,19}')
_RFC3339 = re.compile(r'\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)', re.ASCII)


class _Date(WireModel):
    value: AwareDatetime


def _integer(value: str, schema: dict) -> int:
    if not _INTEGER.fullmatch(value):
        raise APIError(400)
    number = int(value)
    if not schema.get('minimum', 0) <= number <= schema.get('maximum', 2**63 - 1):
        raise APIError(400)
    return number


def _parameter(value: str, schema: dict) -> str | int | datetime:
    if schema.get('type') == 'boolean':
        if value not in ('true', 'false'):
            raise APIError(400)
        return value == 'true'
    if schema.get('type') == 'integer':
        return _integer(value, schema)
    if (len(value) < schema.get('minLength', 0) or ('pattern' in schema and not re.fullmatch(schema['pattern'], value))
            or ('enum' in schema and value not in schema['enum'])):
        raise APIError(400)
    if schema.get('format') == 'date-time':
        if not _RFC3339.fullmatch(value):
            raise APIError(400)
        return _Date.model_validate_json(json.dumps({'value': value})).value
    return value


def read_parameters(request: Request, path: str, method: str) -> dict:
    operation = _OPERATIONS[path][method]
    query = request.query_params
    allowed = {parameter['name'] for parameter in operation['parameters'] if parameter['in'] == 'query'}
    if query.keys() - allowed or len(query.multi_items()) != len(query):
        raise APIError(400)
    result = {}
    for parameter in operation['parameters']:
        name, schema = parameter['name'], parameter['schema']
        values = request.path_params if parameter['in'] == 'path' else query
        if name in values:
            result[name] = _parameter(values[name], schema)
        elif parameter['required']:
            raise APIError(400)
        elif 'default' in schema:
            result[name] = schema['default']
    return result


def _content_length(request: Request) -> int:
    values = request.headers.getlist('content-length')
    if 'transfer-encoding' in request.headers or len(values) != 1 or not re.fullmatch(r'[0-9]+', values[0]):
        raise APIError(400)
    digits = values[0].lstrip('0') or '0'
    if len(digits) > len(str(_MAX_BODY_BYTES)) or int(digits) > _MAX_BODY_BYTES:
        raise APIError(413)
    return int(digits)


async def read_body(request: Request, adapter: TypeAdapter) -> WireModel:
    types = request.headers.getlist('content-type')
    if len(types) != 1 or types[0].lower().split(';', 1)[0].strip() != 'application/json':
        raise APIError(415)
    length = _content_length(request)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_BODY_BYTES:
            raise APIError(413)
        data.extend(chunk)
    if len(data) != length:
        raise APIError(400)
    return adapter.validate_json(data)
