"""Immutable GitHub references and upstream Skill pointer resolution."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Protocol, cast

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

__all__ = ['AssetObject', 'AssetResolutionError', 'GitHubAssetRef', 'GitHubAssetResolver',
           'GitHubAssetSource', 'ResolvedAsset']

_REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}', re.ASCII)
_SHA = re.compile(r'[0-9a-fA-F]{40}', re.ASCII)
_VERSION = re.compile(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)', re.ASCII)
_COMPONENT = re.compile(r'[A-Za-z0-9_.-][A-Za-z0-9_. -]*', re.ASCII)
_RESERVED = re.compile(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', re.I | re.ASCII)
_PIN_KEYS = frozenset({'upstream_url', 'upstream_branch', 'upstream_path', 'upstream_commit', 'upstream_tree'})
_SKILL = 'SKILL.md'
_MAX_HEADER = 64 * 1024


class AssetResolutionError(ValueError):
    """Invalid, unavailable, or unverifiable immutable asset."""


def _valid_repository(value: str) -> bool:
    return bool(_REPOSITORY.fullmatch(value) and value.split('/')[1] not in {'.', '..'})


def _valid_component(part: str) -> bool:
    return bool(_COMPONENT.fullmatch(part) and not part.endswith(('.', ' ')) and part.lower() != '.git'
                and not _RESERVED.fullmatch(part.partition('.')[0]))


def _validate_path(path: str) -> None:
    if not all(_valid_component(part) for part in path.split('/')):
        raise AssetResolutionError('Expected a safe repository-relative asset path.')


@dataclass(frozen=True)
class GitHubAssetRef:
    repository: str
    commit_sha: str
    path: str

    def __post_init__(self) -> None:
        if not _valid_repository(self.repository) or not _SHA.fullmatch(self.commit_sha):
            raise AssetResolutionError('Expected a GitHub owner/repository and a full 40-hex commit SHA.')
        _validate_path(self.path)
        object.__setattr__(self, 'repository', self.repository.lower())
        object.__setattr__(self, 'commit_sha', self.commit_sha.lower())

    @classmethod
    def parse(cls, reference: str) -> 'GitHubAssetRef':
        match = re.fullmatch(r'github:([^@]+)@([^:]+):(.+)', reference, flags=re.ASCII)
        if not match:
            raise AssetResolutionError('Expected github:owner/repo@<full-commit>:path.')
        return cls(*match.groups())

    def __str__(self) -> str:
        return f'github:{self.repository}@{self.commit_sha}:{self.path}'


@dataclass(frozen=True)
class AssetObject:
    reference: GitHubAssetRef
    kind: Literal['blob', 'tree']
    object_sha: str
    files: Mapping[str, bytes]  # Tree-relative filenames; for a blob the single key is its basename.

    def __post_init__(self) -> None:
        if self.kind not in ('blob', 'tree') or not _SHA.fullmatch(self.object_sha):
            raise AssetResolutionError('Expected a Git blob or tree with a full object SHA.')
        for name in self.files:
            _validate_path(name)
        object.__setattr__(self, 'files', MappingProxyType(dict(self.files)))

    @property
    def commit_sha(self) -> str:
        return self.reference.commit_sha

    @property
    def tree_sha(self) -> str | None:
        return self.object_sha if self.kind == 'tree' else None

    @property
    def blob_sha(self) -> str | None:
        return self.object_sha if self.kind == 'blob' else None


@dataclass(frozen=True)
class ResolvedAsset:
    reference: GitHubAssetRef
    asset: AssetObject
    upstream: AssetObject | None = None

    @property
    def content(self) -> AssetObject:
        """Usable files, never the pointer descriptor when an upstream pin is present."""
        return self.upstream if self.upstream is not None else self.asset


class GitHubAssetSource(Protocol):
    """Fetch and read pinned Git objects; fall back to a global tag only on scoped-tag absence."""

    def read(self, reference: GitHubAssetRef) -> AssetObject: ...

    def pin_version(self, repository: str, path: str, version: str) -> GitHubAssetRef: ...


class _YamlLoader(Protocol):
    def load(self, stream: str) -> object: ...


def _metadata(skill: bytes) -> Mapping[object, object]:
    header = skill[:_MAX_HEADER].removeprefix(b'\xef\xbb\xbf').splitlines()
    if not header or header[0] != b'---':
        return {}
    try:
        end = header.index(b'---', 1)
        parser = YAML(typ='safe', pure=True)
        parser.allow_duplicate_keys = False
        data = cast(_YamlLoader, parser).load(b'\n'.join(header[1:end]).decode('utf-8'))
    except (ValueError, YAMLError, RecursionError):
        raise AssetResolutionError('Invalid Skill frontmatter.') from None
    if not isinstance(data, dict):
        raise AssetResolutionError('Skill frontmatter must be a mapping.')
    metadata = cast('dict[object, object]', data).get('metadata', {})
    if not isinstance(metadata, dict):
        raise AssetResolutionError('Skill metadata must be a mapping.')
    return cast('dict[object, object]', metadata)


def _pin_field(metadata: Mapping[object, object], field: str) -> str:
    value = metadata.get(field)
    if not isinstance(value, str) or not value or not value.isprintable() or value.strip() != value:
        raise AssetResolutionError('Skill descriptor has an incomplete or invalid upstream pin.')
    return value


def _upstream_pin(skill: bytes) -> tuple[GitHubAssetRef, str] | None:
    metadata = _metadata(skill)
    if not (metadata.keys() & (_PIN_KEYS - {'upstream_url'})):
        return None  # A URL alone is allowed as attribution for an ordinary Skill.
    pin = {key: _pin_field(metadata, key) for key in _PIN_KEYS}
    # upstream_branch is required descriptor metadata, not a transport input.
    url = 'https://github.com/'
    if not pin['upstream_url'].startswith(url) or not _SHA.fullmatch(pin['upstream_tree']):
        raise AssetResolutionError('Skill descriptor requires a GitHub HTTPS URL and a full upstream tree SHA.')
    return (GitHubAssetRef(pin['upstream_url'][len(url):], pin['upstream_commit'], pin['upstream_path']),
            pin['upstream_tree'].lower())


class GitHubAssetResolver:
    def __init__(self, source: GitHubAssetSource) -> None:
        self._source = source

    def _read(self, reference: GitHubAssetRef) -> AssetObject:
        asset = self._source.read(reference)
        if asset.reference != reference:
            raise AssetResolutionError('Asset source did not return the requested immutable pin.')
        return asset

    def resolve_asset(self, reference: str | GitHubAssetRef) -> ResolvedAsset:
        ref = GitHubAssetRef.parse(reference) if isinstance(reference, str) else reference
        asset = self._read(ref)
        skill = asset.files.get(_SKILL) if asset.kind == 'tree' or ref.path.split('/')[-1] == _SKILL else None
        pin = _upstream_pin(skill) if skill is not None else None
        if pin is None:
            return ResolvedAsset(ref, asset)
        asset = self._descriptor_tree(asset, skill)
        upstream = self._read(pin[0])
        if upstream.tree_sha != pin[1] or _SKILL not in upstream.files:
            raise AssetResolutionError('Pinned upstream tree does not match or has no regular SKILL.md.')
        if _upstream_pin(upstream.files[_SKILL]) is not None:
            raise AssetResolutionError('An upstream Skill must not be another pointer descriptor.')
        return ResolvedAsset(ref, asset, upstream)

    def _descriptor_tree(self, asset: AssetObject, skill: bytes | None) -> AssetObject:
        if asset.kind == 'tree':
            return asset
        ref = asset.reference
        parent, sep, _ = ref.path.rpartition('/')
        if not sep:
            raise AssetResolutionError('An upstream Skill descriptor must be in an asset directory.')
        tree = self._read(GitHubAssetRef(ref.repository, ref.commit_sha, parent))
        if tree.kind != 'tree' or tree.files.get(_SKILL) != skill:
            raise AssetResolutionError('Could not verify the Skill descriptor in its asset tree.')
        return tree

    def resolve_version(self, repository: str, path: str, version: str) -> ResolvedAsset:
        """Resolve a release version to an immutable result; persist result.reference, not the version."""
        validated = GitHubAssetRef(repository, '0' * 40, path)
        if not _VERSION.fullmatch(version):
            raise AssetResolutionError('Expected a release version in X.Y.Z form.')
        pin = self._source.pin_version(validated.repository, path, version)
        if (pin.repository, pin.path) != (validated.repository, path):
            raise AssetResolutionError('Version lookup did not return a pin for the requested asset.')
        return self.resolve_asset(pin)
