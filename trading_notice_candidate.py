"""Stage a notice-only candidate from the checked-out production release."""
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from directory_release import build_bundle, read_json, read_rows, validate_release, write_json
from promote_checked_commit import promote
from venue_review_cases import BOT, VenueIssues, owner_user


CASE_MARKER = re.compile(r'\n\n<!-- bassbeermap-trading-review:v1:[A-Za-z0-9_-]+ -->\Z')


def stage(root, changes, today):
    manifest_path = root / 'trading-notices.json'
    bundle_path = root / 'directory-release.json'
    manifest = read_json(manifest_path)
    previous = read_json(bundle_path)
    notices = {notice['venue_id']: notice for notice in manifest['notices']}
    if len(notices) != len(manifest['notices']) or not changes:
        raise ValueError('A unique set of existing notice decisions is required')
    selected = set()
    for change in changes:
        old, expected = change['old'], change['expected']
        venue = old['venue_id']
        if (venue in selected or venue in manifest['manual_hides'] or venue not in previous['locations']
                or notices.get(venue) != old or previous['trading_notices'].get(venue) != old):
            raise ValueError('The approved notice is no longer the current visible notice')
        selected.add(venue)
        if expected is None:
            del notices[venue]
        elif (expected['venue_id'] != venue or expected == old or
              not date.fromisoformat(expected['published_at']) <= today < date.fromisoformat(expected['review_by'])):
            raise ValueError('The replacement notice is invalid or its next review date has arrived')
        else:
            notices[venue] = expected

    manifest['notices'] = list(notices.values())
    bundle = build_bundle(read_rows(root / 'pubs.csv'), read_json(root / 'directory-meta.json'),
                          read_json(root / 'pub-coordinates.json')['coordinates'],
                          read_json(root / 'coordinate-verification.json'), manifest,
                          read_json(root / 'venue-registry.json'))
    release_fields = {'trading_notices', 'release_id'}
    if ({k: v for k, v in bundle.items() if k not in release_fields} !=
            {k: v for k, v in previous.items() if k not in release_fields}):
        raise ValueError('A trading review may only change trading notices in the public bundle')
    write_json(manifest_path, manifest)
    write_json(bundle_path, bundle)
    errors = validate_release(root)
    if errors:
        raise ValueError('\n'.join(errors))


def git(*args):
    return subprocess.check_output(['git', *args]).decode('utf-8').strip()


def check_decisions(api, guards, today):
    if not guards:
        raise ValueError('The candidate requires at least one authorized trading decision')
    for guard in guards:
        number, original = guard['number'], guard['comment']
        issue = api.request('GET', f'/{number}')
        if (issue.get('number') != number or issue.get('state') != 'open' or 'pull_request' in issue
                or issue.get('body') != guard['body'] or not CASE_MARKER.search(issue.get('body') or '')
                or not all(issue.get('user', {}).get(k) == v for k, v in BOT.items())):
            raise ValueError('A staged trading case changed during validation')
        if guard['reviewBy'] is not None and date.fromisoformat(guard['reviewBy']) <= today:
            raise ValueError('A staged decision has reached its next review date')
        newest = max((item for item in api.pages(f'/{number}/comments')
                      if owner_user(item.get('user') or {}, api.owner, api.owner_id)),
                     key=lambda item: item['id'], default={})
        if (not original or newest.get('html_url') != f'{api.url(number)}#issuecomment-{original["id"]}'
                or newest.get('created_at') != newest.get('updated_at')
                or any(newest.get(key) != original[key] for key in ('id', 'body', 'created_at', 'updated_at'))):
            raise ValueError('The latest owner decision changed during candidate validation')


if __name__ == '__main__':
    request = json.load(sys.stdin)
    if sys.argv[1:] == ['stage']:
        if git('rev-parse', 'HEAD') != request['base'] or git('status', '--porcelain', '--untracked-files=no'):
            raise ValueError('Staging requires a clean checkout of the expected main revision')
        stage(Path('.'), request['changes'], date.fromisoformat(request['day']))
        paths = ('trading-notices.json', 'directory-release.json')
        git('add', '--', *paths)
        git('-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
            'commit', '-m', 'Publish owner-reviewed trading notices', '--', *paths)
        print(git('rev-parse', 'HEAD'))
    elif sys.argv[1:] == ['promote']:
        api = VenueIssues.from_env(os.environ)
        if git('rev-parse', 'HEAD') != request['candidate']:
            raise ValueError('The staged revision does not match the protected candidate')
        execution = os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT']

        def recheck():
            check_decisions(api, request['guards'], datetime.now(timezone.utc).date())

        recheck()
        promote(api.repository, api.token, execution, before_publish=recheck)
    else:
        raise SystemExit('Use stage or promote')
