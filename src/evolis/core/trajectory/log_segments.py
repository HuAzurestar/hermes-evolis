"""Physical trajectory log segments, addressed by stable uncompressed byte offsets."""

import gzip
import os
import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import BinaryIO

__all__ = ['LogSegment', 'compact_segments', 'create_segment', 'list_segments', 'records_at']

_SEGMENT = re.compile(r'([1-9][0-9]{0,18})\.jsonl(?:\.gz)?')


@dataclass(frozen=True)
class LogSegment:
    start: int
    raw: Path

    @property
    def compressed(self) -> Path:
        return self.raw.with_suffix('.jsonl.gz')

    def open(self) -> BinaryIO | gzip.GzipFile:
        try:
            return self.raw.open('rb')
        except FileNotFoundError:
            # Compaction may have published gzip and removed the raw name since discovery.
            return gzip.open(self.compressed, 'rb')


def list_segments(log: Path) -> list[LogSegment]:
    initial = LogSegment(0, log)
    segments = {0: initial} if log.is_file() or initial.compressed.is_file() else {}
    directory = log.parent / 'segments'
    if directory.is_dir():
        for path in directory.iterdir():
            if match := _SEGMENT.fullmatch(path.name):
                start = int(match[1])
                segments[start] = LogSegment(start, directory / f'{start}.jsonl')
    if segments and 0 not in segments:
        raise ValueError('trajectory log is missing its first segment')
    return [segments[start] for start in sorted(segments)]


def create_segment(log: Path, start: int) -> LogSegment:
    directory = log.parent / 'segments'
    directory.mkdir(mode=0o700, exist_ok=True)
    segment = LogSegment(start, directory / f'{start}.jsonl')
    # Exclusive creation verifies that rotation cannot overwrite persisted history.
    with segment.raw.open('xb'):
        pass
    _sync_directory(directory)
    _sync_directory(log.parent)
    return segment


def records_at(segments: list[LogSegment], offsets: Iterable[int]) -> Iterator[bytes]:
    starts = [segment.start for segment in segments]
    for index, group in groupby(offsets, lambda offset: bisect_right(starts, offset) - 1):
        if index < 0:
            raise ValueError('trajectory record offset is outside the log')
        segment = segments[index]
        with segment.open() as stream:
            for offset in group:
                stream.seek(offset - segment.start)
                data = stream.readline()
                if not data.endswith(b'\n'):
                    raise ValueError('trajectory index references an incomplete record')
                yield data


def _sync_directory(path: Path) -> None:
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _compress(segment: LogSegment) -> int:
    original = segment.raw.stat().st_size
    with NamedTemporaryFile(dir=segment.raw.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            with segment.raw.open('rb') as source, gzip.GzipFile(fileobj=temporary, mode='wb', mtime=0,
                                                                filename='') as destination:
                copyfileobj(source, destination)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            os.replace(staged, segment.compressed)
            _sync_directory(segment.raw.parent)
            segment.raw.unlink()
            _sync_directory(segment.raw.parent)
        finally:
            staged.unlink(missing_ok=True)
    return original - segment.compressed.stat().st_size


def compact_segments(segments: Iterable[LogSegment]) -> tuple[int, int]:
    count = saved = 0
    for segment in segments:
        if segment.raw.is_file():
            saved += _compress(segment)
            count += 1
    return count, saved
