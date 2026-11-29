"""Evolis PR and release policy (run from a repository checkout)."""
import argparse
from importlib import metadata
import json
from pathlib import Path
import subprocess

# CI calls this script before installing the candidate wheel.
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from evolis.release_policy import (HEAT_BRANCH, HEAT_VERSION, ORIGIN, PREVIEW, REPO, STABLE,
                                   PolicyError, release_plan)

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
