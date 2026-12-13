"""Stage a notice-only candidate from the checked-out production release."""
import base64
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from directory_release import build_bundle, read_json, read_rows, validate_release, write_json
from promote_checked_commit import promote
from venue_owner_intent import NOTICE_CLOSURE, TRADING, body_hash, editorial_binding, load_strict, original, short_command
from venue_owner_transport import BassGitHub
from venue_review_cases import BOT, owner_user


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


def check_editorial(api, issue, state, newest, comments, review_by, today, releases):
    body = issue['body']
    word = short_command(newest['body'])
    if (body.count('<!-- bassbeermap-trading-review:') != 1
            or re.search(r'<!-- (?:bass-venue-review:|bass-maps-audit-case:|bassbeermap-notification-state:)', body)
            or newest.get('performed_via_github_app') or not word or not original(newest)):
        raise ValueError('The editorial reply must belong to one original trading case')
    old = state['notice']
    if NOTICE_CLOSURE.fullmatch(old['text']):
        raise ValueError('A simple closure notice requires a decision with current evidence')
    direct = api.request('GET', f"/comments/{newest['id']}")
    fields = ('id', 'node_id', 'body', 'html_url', 'created_at', 'updated_at')
    if (direct.get('performed_via_github_app')
            or not owner_user(direct.get('user') or {}, api.owner, api.owner_id)
            or any(direct.get(key) != newest.get(key) for key in fields)
            or not api.unedited(direct)):
        raise ValueError('The original editorial reply could not be verified')

    stamp = datetime.strptime(newest['created_at'], '%Y-%m-%dT%H:%M:%SZ')
    day = stamp.date()
    venue = old['venue_id']
    key = body_hash(json.dumps(old, sort_keys=True, separators=(',', ':'), ensure_ascii=False))[:24]
    if not editorial_binding(issue, old, newest, comments):
        raise ValueError('The existing acknowledgement binds a different notice or is ambiguous')
    if (state['key'] != key or state['venue']['venue_id'] != venue
            or stamp < datetime.strptime(issue['created_at'], '%Y-%m-%dT%H:%M:%SZ')
            or not (date.fromisoformat(old['published_at']) <= date.fromisoformat(old['review_by']) <= day
                    <= today < day + timedelta(days=7))):
        raise ValueError('The editorial reply does not bind a current, due trading review')
    keep = word == 'keep'
    next_day = (day + timedelta(days=14)).isoformat() if keep else None
    expected = dict(old, review_by=next_day) if keep else None
    decision = dict(kind='owner-editorial', action='still-accurate' if keep else 'withdraw', expected=expected,
                    id=newest['id'], commentUrl=newest['html_url'], submittedDay=day.isoformat())
    if review_by != next_day or state.get('decision') != decision:
        raise ValueError('The editorial receipt differs from the original reply')
    if releases:
        previous, candidate = releases
        if previous.get(venue) != old or candidate.get(venue) != expected:
            raise ValueError('The staged notice differs from the editorial decision')


def check_decisions(api, guards, today, releases=None):
    if not guards:
        raise ValueError('The candidate requires at least one authorized trading decision')
    for guard in guards:
        number, reply = guard['number'], guard['comment']
        issue = api.request('GET', f'/{number}')
        marker = TRADING.search(issue.get('body') or '')
        if (issue.get('number') != number or issue.get('state') != 'open' or 'pull_request' in issue
                or issue.get('body') != guard['body'] or not marker
                or not all(issue.get('user', {}).get(k) == v for k, v in BOT.items())):
            raise ValueError('A staged trading case changed during validation')
        if guard['reviewBy'] is not None and date.fromisoformat(guard['reviewBy']) <= today:
            raise ValueError('A staged decision has reached its next review date')
        raw = marker[1]
        state = load_strict(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)))
        editorial = (state.get('decision', {}).get('kind') == 'owner-editorial'
                     or (reply and short_command(reply.get('body'))))
        comments = list(api.pages(f'/{number}/comments'))
        newest = max((item for item in comments
                      if owner_user(item.get('user') or {}, api.owner, api.owner_id)
                      and not (editorial and item.get('performed_via_github_app'))),
                     key=lambda item: item['id'], default={})
        if (not reply or newest.get('html_url') != f'{api.url(number)}#issuecomment-{reply["id"]}'
                or newest.get('created_at') != newest.get('updated_at')
                or any(newest.get(key) != reply[key] for key in ('id', 'body', 'created_at', 'updated_at'))):
            raise ValueError('The latest owner decision changed during candidate validation')
        if editorial:
            if sum(item.get('id') == reply['id'] for item in comments) != 1:
                raise ValueError('The original editorial reply is ambiguous')
            check_editorial(api, issue, state, newest, comments, guard['reviewBy'], today, releases)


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
        api = BassGitHub(os.environ['GH_TOKEN'])
        if (not api.token or api.repository != os.environ['GITHUB_REPOSITORY']
                or api.owner != os.environ['GITHUB_REPOSITORY_OWNER']
                or str(api.owner_id) != os.environ['GITHUB_REPOSITORY_OWNER_ID']):
            raise ValueError('Verified repository-owner context is required for trading cases')
        if git('rev-parse', 'HEAD') != request['candidate']:
            raise ValueError('The staged revision does not match the protected candidate')
        execution = os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT']
        releases = tuple(json.loads(git('show', f'{ref}:directory-release.json'))['trading_notices']
                         for ref in ('HEAD^', 'HEAD'))

        def recheck():
            check_decisions(api, request['guards'], datetime.now(timezone.utc).date(), releases)

        recheck()
        promote(api.repository, api.token, execution, before_publish=recheck)
    else:
        raise SystemExit('Use stage or promote')
