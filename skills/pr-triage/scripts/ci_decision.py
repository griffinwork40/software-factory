"""One read-only CI observation. CLEAR is not review, freshness or merge authority."""
import argparse
import json
import re
import subprocess
from urllib.parse import quote


def get(path):
    proc = subprocess.run(['gh', 'api', '--method', 'GET', path], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True, timeout=30)
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise ValueError('invalid response')
    return data


def checks(prefix, sha):
    # A partial or shifting page must not conceal an outstanding job.
    seen = set()
    total = None
    for page in range(1, 11):
        data = get(f'{prefix}/check-runs?filter=latest&per_page=100&page={page}')
        rows = data['check_runs']
        if total is None:
            total = data['total_count']
        if (type(total) is not int or total != data['total_count'] or
                not isinstance(rows, list) or len(rows) > 100):
            raise ValueError('inconsistent checks')
        for row in rows:
            if row['head_sha'] != sha or row['id'] in seen:
                raise ValueError('wrong or duplicate check')
            seen.add(row['id'])
            yield row
        if len(seen) == total:
            return
        if len(rows) != 100:
            break
    raise ValueError('incomplete checks')


def check_state(row):
    if row['status'] in ('queued', 'requested', 'waiting', 'pending', 'in_progress'):
        return 'pending'
    if row['status'] != 'completed':
        raise ValueError('unknown check status')
    result = row['conclusion']
    if result in ('success', 'skipped', 'neutral'):
        return result
    if result in ('failure', 'timed_out', 'action_required', 'startup_failure'):
        return 'failure'
    # Cancelled, stale and new conclusions are not proof of success.
    raise ValueError('unverified conclusion')


def observe(repo, sha, side, wait, allow_empty=False):
    prefix = f'repos/{repo}/commits/{sha}'
    states = [check_state(row) for row in checks(prefix, sha)]
    # GitHub combines the latest status per context across pages. Its empty
    # combined state is pending even when check runs exist and all passed.
    status = get(prefix + '/status')
    count = status['total_count']
    if status['sha'] != sha or type(count) is not int or count < 0:
        raise ValueError('invalid combined status')
    if count:
        if status['state'] not in ('success', 'failure', 'error', 'pending'):
            raise ValueError('unknown status')
        states.append(status['state'])
    if 'failure' in states or 'error' in states:
        return ('BLOCKED_BASE' if side == 'BASE' else 'FIX_REQUIRED', side + ' CI failed')
    if not states and side == 'BASE' and allow_empty:
        return 'CLEAR', 'explicit no-CI base exception'
    if not states or 'pending' in states:
        action = 'WAIT' if wait else 'DEFER'
        return f'{action}_{side}_CI', side + (' CI pending' if states else ' checks not registered')
    if 'success' not in states:
        return 'BLOCKED_UNKNOWN', side + ' no positive check result'
    return 'CLEAR', side + ' observed checks passed'


def live_tip(repo, branch):
    if not isinstance(branch, str) or not branch:
        raise ValueError('invalid base branch')
    data = get(f"repos/{repo}/git/ref/heads/{quote(branch, safe='/')}")
    sha = data['object']['sha']
    if (data['ref'] != 'refs/heads/' + branch or data['object']['type'] != 'commit' or
            not re.fullmatch('[0-9a-f]{40}', sha)):
        raise ValueError('invalid base ref')
    return sha


def decide(args):
    if args.base:
        result = observe(args.repo, args.base, 'BASE', args.wait_ci, args.allow_empty_base)
        if not args.head:
            return result
    if not args.base or result[0] == 'CLEAR':
        result = observe(args.repo, args.head, 'HEAD', args.wait_ci)
    # Read metadata last so a push during the check reads invalidates the result.
    pr = get(f'repos/{args.repo}/pulls/{args.pr}')
    if pr['number'] != args.pr or pr['state'] != 'open':
        return 'BLOCKED_UNKNOWN', 'PR not open or mismatched'
    if pr['head']['sha'] != args.head:
        return 'REVIEW_REQUIRED', 'PR head changed'
    # Not pr['base']['sha']: it can be an older commit while the branch moves on.
    if args.base and live_tip(args.repo, pr['base']['ref']) != args.base:
        return 'BASE_MOVED', 'base branch tip is not --base'
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--pr', type=int)
    parser.add_argument('--head')
    parser.add_argument('--base')
    parser.add_argument('--wait-ci', action='store_true')
    parser.add_argument('--allow-empty-base', action='store_true')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*', args.repo):
        parser.error('expected owner/repo')
    if ((args.pr is None) != (args.head is None) or (args.pr is not None and args.pr <= 0)
            or not (args.base or args.head) or (args.allow_empty_base and args.head)):
        parser.error('use --pr and --head together or --base; empty exception is base-only')
    for sha in (args.head, args.base):
        if sha is not None and not re.fullmatch('[0-9a-f]{40}', sha):
            parser.error('expected full lowercase GitHub SHA')
    try:
        decision, reason = decide(args)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        decision, reason = 'BLOCKED_UNKNOWN', 'CI evidence unavailable: ' + type(error).__name__
    print(json.dumps(dict(repo=args.repo, head=args.head, base=args.base, pr=args.pr,
                          decision=decision, reason=reason)))
    return int(decision == 'BLOCKED_UNKNOWN')


if __name__ == '__main__':
    raise SystemExit(main())
