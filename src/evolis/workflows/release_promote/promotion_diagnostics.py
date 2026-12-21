"""Extract bounded, safe identifiers, not candidate-controlled tracebacks or environment data."""

import re

__all__ = ['failure_summary']

_CASE = r'(test\w{0,80}) \(([A-Za-z_]\w{0,80}\.[\w.]{1,160})\)'
_FAILURE = re.compile(r'(?:FAIL|ERROR): ' + _CASE, re.ASCII)
_PROGRESS = re.compile(_CASE + r'(?: \.\.\.(?: |$)|$)', re.ASCII)
# Python 3.11+ repeats the module name as the synthetic test method.
_IMPORT = re.compile(r'ERROR: ([\w.]{1,160}) \(unittest\.loader\._FailedTest(?:\.\1)?\)', re.ASCII)
_HOOK = re.compile(r'ERROR: ((?:setUp|tearDown)(?:Class|Module)) \(([\w.]{1,160})\)', re.ASCII)
_LIMIT = 5


def _label(line: str) -> str:
    if loader := _IMPORT.fullmatch(line):
        return 'import ' + loader[1]
    if hook := _HOOK.fullmatch(line):
        return f'{hook[1]} {hook[2]}'
    if match := _FAILURE.fullmatch(line):
        return _case_id(match)
    return ''


def _case_id(match: re.Match[str]) -> str:
    method, name = match.groups()
    return name if name.endswith('.' + method) else name + '.' + method


def _category(stderr: bytes) -> str:
    data = stderr.lower()
    if b'tls handshake' in data:
        return ' Diagnostic category: TLS handshake.'
    if any(marker in data for marker in
           (b'failed to build', b'no solution found', b'failed to download', b'failed to fetch')):
        return ' Diagnostic category: dependency preparation.'
    return ''


def _tail(stderr: bytes | str | None) -> str:
    data = stderr.encode() if isinstance(stderr, str) else stderr or b''
    data = data[-65536:]
    failures: list[str] = []
    last = ''
    for line in data.decode(errors='replace').splitlines():
        if progress := _PROGRESS.match(line):
            last = _case_id(progress)
        elif len(failures) < _LIMIT and (name := _label(line)) and name not in failures:
            failures.append(name)
    failed = ' Failing tests: ' + ', '.join(failures) + '.' if failures else ''
    previous = ' Last test reported: ' + last + '.' if last else ''
    return failed + previous or _category(data)


def failure_summary(exc, rows: list[tuple[str, str, bytes]], timeout: int) -> str:
    running = [name for name, status, _ in rows if status == 'running']
    if running or not hasattr(exc, 'returncode'):
        summary = f'Full promotion test suite timed out ({timeout}s).'
        if running:
            summary += ' Running shards: ' + ', '.join(running) + '.'
    else:
        summary = f'Full promotion test suite failed (exit {exc.returncode}).'
    summary += _tail(exc.stderr)
    for name, status, stderr in rows:
        summary += f' {name} {status}.' + _tail(stderr)
    return summary
