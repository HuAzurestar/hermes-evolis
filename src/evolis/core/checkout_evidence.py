"""Validate and fingerprint locally staged Checkout evidence."""

import json
import re
import stat
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, TypeGuard, cast
from urllib.parse import urlsplit

from .workflow_registry import ContextVerifier, WorkflowRegistry

__all__ = ['file_digests', 'has_success_payload', 'is_text', 'nonzero_exit', 'self_test_verifier', 'validate',
           'validate_file', 'validate_url', 'verification_passed']

Row = dict[str, Any]
Value = Path | str
_CONTROL_LIMIT = 32
_REPORT_LIMIT = 65536
_METADATA_TYPES = {'string': str, 'integer': int, 'boolean': bool, 'object': dict, 'array': list}
_WINDOWS_DEVICE = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.I)
_INVALID_URL_ESCAPE = re.compile(r'%(?![0-9A-Fa-f]{2})')


def is_text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def validate_url(ref: str) -> str:
    if any(c.isspace() or ord(c) < _CONTROL_LIMIT for c in ref) or '\\' in ref:
        raise ValueError('expected an HTTP(S) URL without credentials')
    # urlsplit separates components but does not validate percent escapes.
    if _INVALID_URL_ESCAPE.search(ref):
        raise ValueError('URL has an invalid percent escape (expected % followed by two hexadecimal digits)')
    try:
        url = urlsplit(ref)
        port = url.port  # Check malformed port syntax too.
        if (url.scheme in ('http', 'https') and url.hostname and url.username is None
                and url.password is None and port != 0):
            return ref
    except ValueError:
        pass
    raise ValueError('expected an HTTP(S) URL without credentials')


def validate_file(root: Path, ref: str) -> Path:
    relative = PurePosixPath(ref)
    win = PureWindowsPath(ref)
    if (relative.as_posix() != ref or relative.is_absolute() or win.drive or win.root
            or any(p == '..' or p.endswith(('.', ' ')) or _WINDOWS_DEVICE.fullmatch(p.split('.')[0].rstrip())
                   for p in relative.parts) or re.search(r'[\x00-\x1f\\:<>"|?*]', ref)):
        raise ValueError('expected a portable path relative to the Run evidence directory')
    try:
        candidate = root.joinpath(*relative.parts)
        resolved = candidate.resolve(strict=True)
        if resolved != candidate or not resolved.is_relative_to(root):
            raise ValueError('redirected or outside the Run evidence directory')
        if not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError('not a regular file')
        with resolved.open('rb') as stream:
            stream.read(1)
        return resolved
    except (OSError, RuntimeError) as exc:
        raise ValueError('file has not been staged or is not readable') from exc


def _missing_metadata(rule: Row, metadata: Row) -> list[str]:
    missing: list[str] = []
    required_metadata: dict[str, str] = dict(rule.get('metadata', ()))
    for name, kind in required_metadata.items():
        value: object = metadata.get(name)
        if (kind == 'string' and not is_text(value)) or type(value) is not _METADATA_TYPES[kind]:
            missing.append(f'metadata.{name}: expected {kind}')
    return missing


def has_success_payload(rule: Row, metadata: Row, verified: Row) -> bool:
    """Check the shape of already verified references without touching live files or URLs."""
    return (bool(verified) and not _missing_metadata(rule, metadata)
            and all(verified.get(name, {}).get('kind') == kind for name, kind in rule.get('evidence', ())))


def file_digests(values: dict[str, Value], missing: list[str]) -> dict[str, str]:
    """Snapshot file bytes at submission; URL contents are never fetched."""
    digests: dict[str, str] = {}
    for name, value in values.items():
        if not isinstance(value, Path):
            continue
        digest = sha256()
        try:
            with value.open('rb') as stream:
                for chunk in iter(lambda: stream.read(_REPORT_LIMIT), b''):
                    digest.update(chunk)
        except OSError:
            missing.append(f'evidence.{name}: could not read file for its content digest')
        else:
            digests[name] = digest.hexdigest()
    return digests


def validate(rule: Row, metadata: Row, evidence: Row, root: Path) -> tuple[list[str], Row, dict[str, Value]]:
    missing = _missing_metadata(rule, metadata)
    verified: Row = {}
    values: dict[str, Value] = {}
    required_evidence: dict[str, str] = dict(rule.get('evidence', ()))
    for name in dict.fromkeys([*required_evidence, *evidence]):
        item: Any = evidence.get(name)
        expected = required_evidence.get(name)
        reference = cast('Row', item) if isinstance(item, dict) else {}
        kind, ref = reference.get('kind'), reference.get('ref')
        if (reference.keys() != {'kind', 'ref'} or kind not in ('file', 'url')
                or not is_text(ref) or (expected and kind != expected)):
            missing.append(f'evidence.{name}: expected {expected or "file or url"} reference')
            continue

        try:
            values[name] = validate_file(root, ref) if kind == 'file' else validate_url(ref)
        except ValueError as exc:
            missing.append(f'evidence.{name}: {exc}')
            continue
        verified[name] = reference
    return missing, verified, values


def nonzero_exit(_metadata: Row, values: dict[str, Value]) -> list[str]:
    """Example failure predicate for a task-produced structured test report."""
    report = values.get('failure_report')
    if isinstance(report, Path):
        with report.open('rb') as stream:
            data = stream.read(_REPORT_LIMIT + 1)
        if len(data) <= _REPORT_LIMIT:
            try:
                parsed = json.loads(data)
            except (ValueError, RecursionError):
                parsed = None
            code = cast('Row', parsed).get('exit_code') if isinstance(parsed, dict) else None
            if type(code) is int and code > 0:
                return []
    return ['evidence.failure_report: expected a JSON file with a positive integer exit_code']


def self_test_verifier(registry: WorkflowRegistry) -> ContextVerifier:
    """Bind report validation to the registry of the current Checkout instance."""
    def verify(snapshot: Row, _task: str, _claim: str, _metadata: Row,
               values: dict[str, Value]) -> list[str]:
        check = registry.hooks(snapshot['definition']['id']).self_test
        return verification_passed(values, lambda report: check(snapshot, report) if check is not None else [])

    return ContextVerifier(verify)


def verification_passed(values: dict[str, Value], check: Callable[[Row], list[str]]) -> list[str]:
    report = values.get('verification_report')
    if isinstance(report, Path):
        try:
            with report.open('rb') as stream:
                data = stream.read(_REPORT_LIMIT + 1)
            raw = json.loads(data) if len(data) <= _REPORT_LIMIT else None
        except (OSError, ValueError, RecursionError):
            raw = None
        if isinstance(raw, dict) and is_text(cast('Row', raw).get('command')):
            report_data = cast('Row', raw)
            code = report_data.get('exit_code')
            if type(code) is int and code == 0:
                return check(report_data)
    return ['evidence.verification_report: expected a JSON file with command and integer exit_code 0']
