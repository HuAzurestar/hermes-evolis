"""Evolis PR and release policy (run from a repository checkout)."""
import argparse
from datetime import datetime
from importlib import metadata
import json
from pathlib import Path
import re
import subprocess

REPO = 'HuAzurestar/hermes-evolis'
ORIGIN = f'https://github.com/{REPO}.git'
NUMBER = r'(?:0|[1-9][0-9]*)'
STABLE = rf'{NUMBER}\.{NUMBER}'
PREVIEW = rf'{STABLE}\.[1-9][0-9]*'
BASE_BATCH = rf'{STABLE}\.{NUMBER}'
HEAT_BRANCH = r'release-([0-9]{14})-([0-9a-f]{3})'
HEAT_VERSION = rf'({BASE_BATCH})\.post([1-9][0-9]{{13}})\+g([0-9a-f]{{3}})'


class PolicyError(ValueError):
    pass


def git(*args):
    return subprocess.check_output(['git', *args], text=True).rstrip('\n')


def package_version(text):
    try:
        import tomllib
    except ImportError:  # Python 3.10 release tools use tomli; not an application dependency.
        import tomli as tomllib
    version = tomllib.loads(text).get('project', {}).get('version')
    if not isinstance(version, str):
        raise PolicyError('pyproject.toml must declare [project].version')
    return version


def revision_version(revision):
    return package_version(git('show', f'{revision}:pyproject.toml'))


def release_plan(pr, old, new):
    """Return (fixed tag, alias, GitHub merge method); reject incompatible PRs."""
    base = pr['base']['ref']
    head = pr['head']['ref']
    if base in {'main', 'develop'}:
        if (not head.startswith('release-') or len(head) == len('release-')
                or (pr['head'].get('repo') or {}).get('full_name') != pr['base']['repo']['full_name']):
            raise PolicyError(f'{base} only accepts release-* PRs from this repository')
        if not re.fullmatch(rf'{STABLE}(?:\.{NUMBER})?', old):
            raise PolicyError(f'unexpected package version on {base}: {old}')
        if base == 'main':
            if not re.fullmatch(STABLE, new):
                raise PolicyError('main needs a stable version x.y')
            current = tuple(map(int, old.split('.')))
            current = current if len(current) == 3 else (*current, 0)
            if (*map(int, new.split('.')), 0) <= current:
                raise PolicyError('main needs a new version greater than the current stable version')
            return new, 'latest', 'merge'
        if not re.fullmatch(PREVIEW, new):
            raise PolicyError('develop needs a preview version x.y.N, N starts at 1')
        a, b, n = map(int, new.split('.'))
        previous = tuple(map(int, old.split('.')))
        if ((a, b) < previous[:2]
                or n != (previous[2] + 1 if (a, b) == previous[:2] and len(previous) == 3 else 1)):
            raise PolicyError('develop must take the next preview batch; a new series starts at .1')
        return new, 'preview', 'merge'

    branch = re.fullmatch(HEAT_BRANCH, base)
    if not branch:
        raise PolicyError('release PR target must be release-yyyymmddhhmmss-sha3')
    stamp, anchor = branch.groups()
    datetime.strptime(stamp, '%Y%m%d%H%M%S')
    if re.fullmatch(HEAT_VERSION, old):
        raise PolicyError('this hot-test branch has already taken its squash PR/version')
    version = re.fullmatch(HEAT_VERSION, new)
    if not version or version.groups()[1:] != (stamp, anchor):
        raise PolicyError('hot-test package version must match the release branch timestamp and SHA suffix')
    if not re.fullmatch(rf'{STABLE}(?:\.{NUMBER})?', old):
        raise PolicyError(f'unexpected hot-test base package version: {old}')
    batch = old if re.fullmatch(BASE_BATCH, old) else old + '.0'
    if version[1] != batch:
        raise PolicyError(f'hot-test package version must keep the target base version prefix {batch}')
    return f'{version[1]}.{stamp}.{anchor}', None, 'squash'


def check_pr(event_file, check_installed):
    event = json.loads(Path(event_file).read_text(encoding='utf-8'))
    pr = event['pull_request']
    # A merge preview is tested, not the contributor's checkout or a stale base.
    if git('show', '-s', '--format=%P', 'HEAD').split() != [pr['base']['sha'], pr['head']['sha']]:
        raise PolicyError('checkout is not the test merge of this event base and head')
    new = revision_version('HEAD')
    fixed, alias, method = release_plan(pr, revision_version('HEAD^1'), new)
    if check_installed and metadata.version('hermes-evolis') != new:
        raise PolicyError('installed distribution version does not match the tested merge tree')
    print(json.dumps({'version': new, 'tag': fixed, 'alias': alias, 'merge_method': method}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event', required=True)
    parser.add_argument('--installed', action='store_true')
    args = parser.parse_args()
    try:
        check_pr(args.event, args.installed)
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Release gate: {error}\n')


if __name__ == '__main__':
    main()
