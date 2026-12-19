"""Safe Profile YAML decoding shared by snapshots and legacy policy readers."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.nodes import MappingNode, Node

__all__ = ['load_document', 'parse_yaml', 'read_optional', 'split_projects']


def _member(obj: object, name: str) -> object:
    return getattr(obj, name)


class _ConfigConstructor(SafeConstructor):
    def flatten_mapping(self, node: MappingNode) -> None:
        entries = cast(list[tuple[Node, Node]], _member(node, 'value'))
        if any(_member(key, 'tag') == 'tag:yaml.org,2002:merge' for key, _ in entries):
            raise ValueError('YAML merge keys are not supported.')
        flatten = cast(Callable[[MappingNode], None], _member(super(), 'flatten_mapping'))
        flatten(node)


def read_optional(path: Path) -> str | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        raise ValueError('Expected a regular config file.')
    return path.read_text(encoding='utf-8')


def parse_yaml(raw: str) -> object:
    parser = YAML(typ='safe', pure=True)
    parser.allow_duplicate_keys = False
    parser.Constructor = _ConfigConstructor
    # Aliases are unnecessary for these documents and can form cyclic graphs.
    parse = cast(Callable[[str], Iterator[object]], _member(parser, 'parse'))
    if any(isinstance(event, AliasEvent) for event in parse(raw)):
        raise ValueError('YAML aliases are not supported.')
    load = cast(Callable[[str], object], _member(parser, 'load'))
    return load(raw)


def load_document(root: Path) -> dict[str, object]:
    """Return an independent document. Missing is distinct from empty or malformed."""
    path = root / 'evolis.yaml'
    try:
        raw = read_optional(path)
        if raw is None:
            return {}
        payload = parse_yaml(raw)
        if isinstance(payload, dict):
            document = cast(dict[str, object], payload)
            if path.is_symlink() and document.keys() & {'projects', 'workflow_configs'}:
                raise ValueError('Redirected policy document.')
            return document
    except (OSError, ValueError, TypeError, YAMLError, RecursionError, OverflowError):
        payload = None
    raise ValueError('Invalid evolis.yaml.') from None


def split_projects(document: dict[str, object]) -> dict[str, object]:
    """Extract one complete ProjectsConfig, never merge routing or auth across files."""
    return {key: document.pop(key) for key in ('global', 'projects', 'default_project') if key in document}
