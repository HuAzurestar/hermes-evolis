"""Shared transport diagnostics and backoff for connector reads."""

import re
import subprocess

__all__ = ['READ_BACKOFF', 'transient_diagnostic', 'transient_remote']

READ_BACKOFF = (0.25, 0.5)
_PERMANENT = re.compile(r'\b(?:401|403|404|407|422)\b|unauthorized|forbidden|permission denied|'
                        r'bad credentials|authentication failed|certificate verify failed|'
                        r'x509: certificate|protected branch|resource not accessible', re.I)
_TRANSIENT = re.compile(r'(?:HTTP\s+|status(?: code)?[=: ]+|\()(?:500|502|503|504)\b|'
                        r'connection (?:reset|closed|refused)|timed out|timeout|\bEOF\b|'
                        r'TLS handshake|SSL_ERROR_SYSCALL|temporary failure|could not resolve|'
                        r'no such host|network is unreachable|internal server error|bad gateway|'
                        r'service unavailable|gateway timeout|something went wrong while executing your query', re.I)


def transient_diagnostic(text: str) -> bool:
    return not _PERMANENT.search(text) and bool(_TRANSIENT.search(text))


def transient_remote(exc: BaseException) -> bool:
    if isinstance(exc, (subprocess.TimeoutExpired, ConnectionError)):
        return True
    text = getattr(exc, 'stderr', '') or ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    return transient_diagnostic(text)
