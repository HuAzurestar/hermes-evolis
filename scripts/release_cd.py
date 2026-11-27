"""Plan, create and verify a fixed tag after a PR lands on a release target."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

from publish_release import plan, publish_fixed, remote_tag_commit, smoke
from release_gate import HEAT_BRANCH, HEAT_VERSION, ORIGIN, PREVIEW, REPO, STABLE, PolicyError, git, revision_version

SHA = re.compile(r'[a-f0-9]{40}')


def target_from_ref(ref):
    prefix = 'refs/heads/'
    if ref.startswith(prefix):
        branch = ref[len(prefix):]
        if branch in {'main', 'develop'} or re.fullmatch(HEAT_BRANCH, branch):
            return branch
    return None


def matching_pr(pages, target, sha):
    found = set()
    for page in pages:
        for pr in page:
            base = pr['base']
            if (pr.get('merged_at') and pr.get('merge_commit_sha') == sha
                    and base.get('ref') == target and (base.get('repo') or {}).get('full_name') == REPO):
                found.add(pr['number'])
    if len(found) > 1:
        raise PolicyError('push is associated with multiple merged PRs for the same target')
    return next(iter(found), None)


def read_associated_prs(sha):
    return json.loads(subprocess.check_output([
        'gh', 'api', '--paginate', '--slurp', f'repos/{REPO}/commits/{sha}/pulls?per_page=100',
    ], text=True))


def plan_push(ref, sha, pr_reader=read_associated_prs, pr_plan=plan, delay=time.sleep):
    target = target_from_ref(ref)
    if not target:
        return None
    if not SHA.fullmatch(sha):
        raise PolicyError('push must identify an exact commit SHA')
    for attempt in range(4):
        number = matching_pr(pr_reader(sha), target, sha)
        if number is not None:
            break
        if attempt < 3:
            delay(5)
    else:
        return None  # A direct push or a branch without an associated merge must not publish.
    base, actual_sha, version, tag, _alias = pr_plan(number)
    if (base, actual_sha) != (target, sha):
        raise PolicyError('merged PR no longer matches the event target and landing commit')
    if tag != fixed_tag(target, version):
        raise PolicyError('PR release plan does not match the fixed tag for this event')
    return {'pr': number, 'tag': tag, 'version': version}


def fixed_tag(target, version):
    if target == 'main' and re.fullmatch(STABLE, version):
        return version
    if target == 'develop' and re.fullmatch(PREVIEW, version):
        return version
    branch = re.fullmatch(HEAT_BRANCH, target)
    label = re.fullmatch(HEAT_VERSION, version)
    if branch and label and branch.groups() == label.groups()[1:]:
        return '.'.join(label.groups())
    raise PolicyError('landed package version is not valid for the target')


def emit_outputs(data):
    if name := os.environ.get('GITHUB_OUTPUT'):
        with Path(name).open('a', encoding='utf-8') as stream:
            for key, value in data.items():
                stream.write(f'{key}={value}\n')
    print(json.dumps(data, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('plan', 'tag', 'verify'))
    parser.add_argument('--ref', required=True)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--tag')
    args = parser.parse_args()
    try:
        if args.stage == 'plan':
            planned = plan_push(args.ref, args.sha)
            emit_outputs({'eligible': 'true', **planned} if planned else {'eligible': 'false'})
            return
        target = target_from_ref(args.ref)
        if not target or not SHA.fullmatch(args.sha) or git('rev-parse', 'HEAD') != args.sha:
            raise PolicyError('checkout does not match the planned branch push and commit')
        version = revision_version(args.sha)
        tag = fixed_tag(target, version)
        if tag != args.tag:
            raise PolicyError('planned tag does not match the landed package')
        if args.stage == 'tag':
            publish_fixed(ORIGIN, args.sha, tag)
        else:
            if remote_tag_commit(ORIGIN, tag) != args.sha:
                raise PolicyError('fixed tag does not point to the planned commit')
            smoke(ORIGIN, tag, args.sha, version)
        print(f'{args.stage}: {tag} -> {args.sha} ({version})')
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Release CD: {error}\n')


if __name__ == '__main__':
    main()
