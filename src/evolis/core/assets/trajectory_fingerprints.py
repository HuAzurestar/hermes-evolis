"""Record resolved asset identities without storing their contents in a Run header."""

from collections.abc import Mapping
from dataclasses import dataclass

from evolis.ports.trajectory import RunHeader, TrajectoryStore

from .github_resolver import AssetObject, ResolvedAsset

__all__ = ['AssetIdentity', 'git_asset_identities', 'write_asset_header']


@dataclass(frozen=True)
class AssetIdentity:
    """A verified reference and its fingerprint (e.g. Git tree or blob OID)."""

    reference: str
    fingerprint: str


def _git_identity(asset: AssetObject) -> AssetIdentity:
    return AssetIdentity(str(asset.reference), f'git-{asset.kind}:{asset.object_sha}')


def git_asset_identities(key: str, resolved: ResolvedAsset) -> dict[str, AssetIdentity]:
    """Capture the verified descriptor tree and, if present, the upstream directory."""
    result = {key: _git_identity(resolved.asset)}
    if resolved.upstream is not None:
        result[f'{key}.upstream'] = _git_identity(resolved.upstream)
    return result


def write_asset_header(
    store: TrajectoryStore, header: RunHeader, assets: Mapping[str, AssetIdentity],
) -> RunHeader:
    """Add verified assets, then persist the immutable v1 header through the port.

    Call before the first event, after resolution. The caller supplies runtime,
    model, versioned baseline and asset provenance; this never infers missing data
    or mutates an existing header. An upstream pin uses a distinct asset key.
    """
    header.validate_v04_execution()
    payload = header.model_dump(by_alias=True)
    refs = header.experiment_vector.asset_refs.copy()
    fingerprints = header.experiment_vector.fingerprints.copy()
    for key, identity in assets.items():
        if ((key in refs and refs[key] != identity.reference)
                or (key in fingerprints and fingerprints[key] != identity.fingerprint)):
            raise ValueError('Asset identity conflicts with the Run header.')
        refs[key] = identity.reference
        fingerprints[key] = identity.fingerprint
    payload['experiment_vector']['asset_refs'] = refs
    payload['experiment_vector']['fingerprints'] = fingerprints
    recorded = RunHeader.model_validate(payload)
    store.write_header(recorded)
    return recorded
