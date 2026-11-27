"""Publish an approved, merged Evolis PR as a uv-installable Git tag."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from release_gate import ORIGIN, REPO, PolicyError, git, release_plan, revision_version


def command(*argv, **kwargs):
    subprocess.run(argv, check=True, **kwargs)


def remote_oid(remote, ref):
    value = git('ls-remote', remote, ref)
    if not value:
        return None
    oid, actual_ref = value.split('\t', 1)
    if actual_ref != ref:
        raise PolicyError(f'unexpected remote ref: {actual_ref}')
    return oid


def remote_tag_commit(remote, tag):
    ref = f'refs/tags/{tag}'
    return remote_oid(remote, f'{ref}^{{}}') or remote_oid(remote, ref)


def smoke(remote, ref, sha, version):
    with tempfile.TemporaryDirectory(prefix='evolis-release-') as tmp:
        root = Path(tmp)
        env = os.environ | {'UV_TOOL_DIR': str(root / 'tools'), 'UV_TOOL_BIN_DIR': str(root / 'bin'),
                            'UV_CACHE_DIR': str(root / 'cache'), 'GIT_TERMINAL_PROMPT': '0'}
        command('uv', 'tool', 'install', f'git+{remote}@{ref}', env=env, cwd=root)
        windows = os.name == 'nt'
        tool_python = root / 'tools' / 'hermes-evolis' / ('Scripts/python.exe' if windows else 'bin/python')
        source, built_version = json.loads(subprocess.check_output([str(tool_python), '-c',
            'from importlib.metadata import distribution; import json; d=distribution("hermes-evolis"); '
            'print(json.dumps([json.loads(d.read_text("direct_url.json")), d.version]))'], text=True))
        vcs = source.get('vcs_info', {})
        if (source.get('url') != remote or vcs.get('requested_revision') != ref
                or vcs.get('commit_id') != sha or built_version != version):
            raise PolicyError(f'uv resolved the wrong version or commit for {ref}: {built_version}, {vcs}')
        command(str(root / 'bin' / ('evolis.exe' if windows else 'evolis')), '--help', env=env, cwd=root)


def publish(remote, base, sha, version, fixed, alias):
    existing = remote_tag_commit(remote, fixed)
    if existing not in {None, sha}:
        raise PolicyError(f'fixed tag {fixed} is already used by {existing}; will not move it')
    if existing is None:
        git('push', remote, f'{sha}:refs/tags/{fixed}')
    if remote_tag_commit(remote, fixed) != sha:
        raise PolicyError(f'fixed tag {fixed} did not resolve to {sha}')
    smoke(remote, fixed, sha, version)
    if not alias:
        return
    if alias not in {'preview', 'latest'}:
        raise PolicyError(f'not a channel alias: {alias}')
    channel_ref = f'refs/tags/{alias}'
    prior = remote_oid(remote, channel_ref)
    if prior != sha:
        if remote_oid(remote, f'refs/heads/{base}') != sha:
            print(f'Fixed tag {fixed} passed; {base} has moved, leaving {alias} unchanged.')
            return
        if prior:
            git('fetch', '--no-tags', remote, channel_ref)
            if git('rev-parse', 'FETCH_HEAD') != prior:
                raise PolicyError(f'{alias} changed during verification')
            git('merge-base', '--is-ancestor', f'{prior}^{{commit}}', sha)
        git('push', f'--force-with-lease={channel_ref}:{prior or ""}', remote, f'{sha}:{channel_ref}')
    if remote_oid(remote, channel_ref) != sha:
        raise PolicyError(f'{alias} did not resolve to {sha}')
    smoke(remote, alias, sha, version)


def plan(pr_number):
    pr = json.loads(subprocess.check_output(['gh', 'api', f'repos/{REPO}/pulls/{pr_number}'], text=True))
    if pr.get('merged') is not True or pr['base']['repo']['full_name'] != REPO:
        raise PolicyError('publication requires a merged PR in the Evolis repository')
    base, sha = pr['base']['ref'], pr['merge_commit_sha']
    if not sha or not isinstance(sha, str):
        raise PolicyError('no merged commit returned')
    git('fetch', '--no-tags', ORIGIN, f'refs/heads/{base}')
    git('merge-base', '--is-ancestor', sha, 'FETCH_HEAD')
    parents = git('show', '-s', '--format=%P', sha).split()
    if not parents:
        raise PolicyError('merge commit parents unavailable; use a full clone')
    title = git('show', '-s', '--format=%s', sha)
    pr = pr | {'title': title}
    version = revision_version(sha)
    fixed, alias, method = release_plan(pr, revision_version(parents[0]), version)
    if method == 'squash' and (len(parents) != 1 or not git('show', '-s', '--format=%b', sha).strip()):
        raise PolicyError('hot-test release requires a one-parent squash commit with a body')
    if method == 'merge' and (len(parents) != 2 or parents[1] != pr['head']['sha']):
        raise PolicyError('promotion requires a merge commit with the PR head as the second parent')
    return base, sha, version, fixed, alias


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pr', required=True, type=int)
    parser.add_argument('--apply', action='store_true', help='publish tags; without this, only print the plan')
    args = parser.parse_args()
    try:
        release = plan(args.pr)
        print(dict(zip(('base', 'sha', 'version', 'fixed_tag', 'channel'), release)), flush=True)
        if args.apply:
            publish(ORIGIN, *release)
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Release: {error}\n')


if __name__ == '__main__':
    main()
