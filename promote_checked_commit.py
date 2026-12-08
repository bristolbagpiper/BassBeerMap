"""Advance main only after GitHub's existing validation job passes on these exact bytes."""
import json
import os
import re
import subprocess
import time

from request_pages_release import GitHubHTTPError, _json_request

# Automation may promote reviewed release data. Code changes use a PR.
DATA_PATHS = {
    'latest-bass-directory.pdf', 'pubs.csv', 'directory-meta.json', 'pub-coordinates.json',
    'venue-coordinates.json', 'coordinate-verification.json', 'venue-registry.json',
    'directory-release.json', 'location-review.json', 'venue-coordinate-overrides.json',
    'audit/manual-place-checks.csv', 'trading-notices.json',
}


class ValidationUnconfirmed(TimeoutError):
    pass


def git(*args):
    return subprocess.check_output(['git', *args]).decode('utf-8').rstrip('\r\n')


def remote_head(ref, run):
    result = run('ls-remote', 'origin', ref)
    return result.split()[0] if result else ''


def _await_validation(url, token, sha, branch, *, request, sleep, monotonic, timeout):
    deadline = monotonic() + timeout
    not_found_delay = 0
    while monotonic() < deadline:
        try:
            check = request(url, token=token)
        except GitHubHTTPError as error:
            if error.status != 404:
                raise
            # A newly dispatched run may not be visible at its exact URL yet.
            not_found_delay = min(max(1, not_found_delay * 2), 10)
            delay = not_found_delay
        else:
            not_found_delay = 0
            if (check.get('head_sha'), check.get('head_branch'), check.get('event')) != (sha, branch, 'workflow_dispatch'):
                raise ValueError('The validation execution is for a different candidate.')
            if check.get('status') == 'completed':
                if check.get('conclusion') != 'success':
                    raise ValueError(f"Candidate validation ended with {check.get('conclusion')}.")
                if monotonic() < deadline:
                    return
                break
            delay = 10
        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(delay, remaining))
    if not_found_delay:
        raise ValidationUnconfirmed('Candidate validation could not be confirmed. '
                                    'The exact GitHub Actions run still returned HTTP 404 at the deadline.')
    raise TimeoutError('Timed out awaiting the candidate validation. main was not advanced.')


def promote(repository, token, execution, *, run=git, request=_json_request,
            sleep=time.sleep, monotonic=time.monotonic, timeout=1200, before_publish=None, owner_venue=False):
    if not re.fullmatch(r'[0-9]+-[0-9]+', execution) or not token:
        raise ValueError('The workflow run, attempt and repository token are required.')
    sha = run('rev-parse', 'HEAD')
    parent = run('rev-parse', 'HEAD^')
    paths = set(run('diff', '--name-only', '-z', parent, sha).rstrip('\0').split('\0'))
    allowed = DATA_PATHS
    if owner_venue:
        if before_publish is None or 'latest-bass-directory.pdf' in paths:
            raise ValueError('Owner venue promotion requires current authority and an unchanged PDF.')
        allowed = DATA_PATHS | {'ingestion-decisions.json'}
    if not paths or not paths <= allowed:
        raise ValueError('Automatic promotion can only publish recognised data files.')
    if 'trading-notices.json' in paths and paths != {'trading-notices.json', 'directory-release.json'}:
        raise ValueError('A reviewed trading candidate must contain only the notice manifest and its public bundle.')
    if 'trading-notices.json' in paths and before_publish is None:
        raise ValueError('Trading candidates require a current owner decision check before publication.')
    main = 'refs/heads/main'
    live = remote_head(main, run)
    if live == sha:
        return sha
    if live != parent:
        raise ValueError('main advanced. Rebuild the candidate against its current parent.')
    branch = 'codex/validated-' + execution
    ref = 'refs/heads/' + branch
    api = f'https://api.github.com/repos/{repository}/actions'
    existing = remote_head(ref, run)
    if existing and existing != sha:
        raise ValueError('The run-specific candidate ref is in use by a different commit.')
    if not existing:
        run('push', f'--force-with-lease={ref}:', 'origin', f'{sha}:{ref}')
    try:
        response = request(api + '/workflows/validate-coordinates.yml/dispatches', token=token,
                           method='POST', data=json.dumps({'ref': branch}).encode())
        run_id = response.get('workflow_run_id')
        if type(run_id) is not int or run_id < 1:
            raise ValueError('GitHub did not identify the validation execution.')
        print(f'Checking {sha} in https://github.com/{repository}/actions/runs/{run_id}', flush=True)
        _await_validation(f'{api}/runs/{run_id}', token, sha, branch,
                          request=request, sleep=sleep, monotonic=monotonic, timeout=timeout)
        if before_publish is not None:
            before_publish()
        if remote_head(main, run) != parent:
            raise ValueError('main advanced while the candidate was being validated.')
        try:
            run('push', 'origin', f'{sha}:{main}')
        except subprocess.CalledProcessError:
            if remote_head(main, run) != sha:
                raise
        if remote_head(main, run) != sha:
            raise RuntimeError('GitHub did not confirm publication of the validated commit.')
        return sha
    finally:
        # Only remove our own ref if it still points to our candidate.
        try:
            run('push', f'--force-with-lease={ref}:{sha}', 'origin', ':' + ref)
        except subprocess.CalledProcessError:
            print('::warning::The run-specific validation branch could not be removed.')


if __name__ == '__main__':
    promote(os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'],
            os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT'])
