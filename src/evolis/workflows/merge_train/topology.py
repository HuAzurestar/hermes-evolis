"""Fixed single-repository merge-train topology, not an operator config."""

import re
from collections.abc import Sequence

from ...ports import PRIMARY_REPO_KEY, validate_repo_key  # noqa: TID252 - relocatable Hermes payload
from .planning import Car

__all__ = ['Topology']

_RELEASE_REF = re.compile(r'release-[0-9]{14}-[0-9a-f]{3}')
_OID = re.compile(r'[0-9a-f]{40}')
_TAG = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]{14}\.[0-9a-f]{3})?')


class Topology:
    @staticmethod
    def validate(target: str, cars: Sequence[Car], *, repo_key: str = PRIMARY_REPO_KEY) -> None:
        validate_repo_key(repo_key)
        if target == 'develop':
            valid = bool(cars) and all(_RELEASE_REF.fullmatch(car.branch) for car in cars)
        elif target == 'main':
            valid = len(cars) == 1 and all(car.branch == 'develop' for car in cars)
        else:
            valid = False
        if not valid:
            raise ValueError('Merge train requires release-* → develop → main')
        if not all(_OID.fullmatch(car.head) for car in cars):
            raise ValueError('Every merge train car needs a full pinned commit SHA')
        for car in cars:
            if car.fixed_tag is not None and not _valid_tag(target, car.branch, car.fixed_tag):
                raise ValueError('Merge train tag does not match the source topology')


def _valid_tag(target: str, branch: str, tag: str) -> bool:
    if not _TAG.fullmatch(tag):
        return False
    parts = tag.split('.')
    return parts[-2:] == branch.split('-')[1:] if target == 'develop' else parts[3:] == []
