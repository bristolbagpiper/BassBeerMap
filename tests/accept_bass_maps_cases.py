"""Replay the real, digest-verified audit projection against a local GitHub mock."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from bass_maps_case_intake import API_ISSUES, ISSUES, case_identity, issue_number
from bass_maps_cases import REPO, SHA, baseline, case_key, digest, parse_utc, payloads, project, snapshot, utc_now
from hermes_google_audit import public_json
from hermes_google_runner import validate_inputs
from tests.test_bass_maps_cases import MemoryIssues, run
from venue_owner_intent import bot


COMPARE = re.compile(rf'/compare/({SHA})\.\.\.({SHA})')
EXAMPLE_VENUES = frozenset(('Waveney', 'Amber Hotel', '1852 Brewery Co'))


def checked_comparison(path, head):
    route = COMPARE.fullmatch(path)
    if not route or route[2] != head:
        raise ValueError('Comparison must target the exact checked release commit')
    return route[1]


def offline_checkout(root, git):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')

    def read(*arguments):
        return subprocess.check_output([git, '-C', str(root), *arguments], env=env, stderr=subprocess.PIPE,
                                       timeout=25)

    head = read('rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
    bundle, registry = (json.loads(read('show', f'{head}:{name}')) for name in
                        ('directory-release.json', 'venue-registry.json'))
    public = (dict(source_commit=head, release_id=bundle['release_id'],
                   directory_edition=bundle['metadata']['directory_month_year']), bundle, registry)
    validate_inputs(bundle, registry)

    def compare(path):
        source = checked_comparison(path, head)
        merge_base = read('merge-base', source, head).decode('ascii').strip()
        return {'merge_base_commit': {'sha': merge_base}, 'status': 'ahead' if merge_base == source else 'diverged'}

    return public, compare


def live_comparison(head, *, lookup=public_json):
    def compare(path):
        checked_comparison(path, head)
        return lookup(f'https://api.github.com/repos/{REPO}{path}')

    return compare


def replay(current, status, cases, public, compare=None, *, now=None):
    api = MemoryIssues(public[0]['source_commit'], compare=compare)
    now = now or parse_utc(status['source_execution_finished_at'])
    expected = {case_key(case) for case in cases}

    def project_mock(execution, audit):
        receipts = [dict(run(api, payload, public, now=now), audit=payload['audit'], part=payload['part'])
                    for payload in payloads(dict(current, audit_id=audit), status, cases)]
        rows = {(row['venue_id'], row['kind']): row for receipt in receipts for row in receipt['cases']}
        if (set(rows) != expected or sum(len(value['cases']) for value in receipts) != len(expected)
                or any(value['state'] != 'complete' for value in receipts)):
            raise ValueError(f'{execution} did not account for each audited venue and case type')
        return receipts, rows

    original = current['audit_id']
    next_audit = digest(['mock-next-audit', original])[:32]
    first, created = project_mock('Creation', original)
    due = public[1]['trading_notices']
    ticketed = {key for key in expected if key[1] != 'trading-observation' or not due.get(key[0], {}).get('review_by')}
    if not ticketed or len(api.issues) != len(ticketed):
        raise ValueError('The current audit did not produce the expected new mock issues')
    for key, row in created.items():
        result = 'created' if key in ticketed else 'separate_trading_review'
        if row['disposition'] != result or (key in ticketed and api.issues[row['issue']]['id'] != row['issue_id']):
            raise ValueError('First intake did not create or route the expected case')

    writes_after_first = len(api.writes)
    repeat, repeated = project_mock('Same-audit repeat', original)
    next_run, next_rows = project_mock('New-audit repeat', next_audit)
    if len(api.writes) != writes_after_first:
        raise ValueError('An unchanged repeat wrote to the mock')
    for rows in (repeated, next_rows):
        for key, row in rows.items():
            if key not in ticketed:
                if row != created[key]:
                    raise ValueError('Trading notice routing changed on repeat')
            elif (row['disposition'], row['issue'], row['issue_id'], row['evidence']) != (
                    'closed_identical' if created[key].get('followup', {}).get('status') == 'complete' else 'reused',
                    created[key]['issue'], created[key]['issue_id'], created[key]['evidence']):
                raise ValueError('An unchanged repeat failed to reuse the same issue record')
    published = {row['venue_id']: row['pub_name'] for row in public[1]['rows']}
    rendered = {published[key[0]]: {field: api.issues[row['issue']][field] for field in ('title', 'body')}
                for key, row in created.items()
                if key[1] == 'named-listing' and key in ticketed and published[key[0]] in EXAMPLE_VENUES}
    return {'first': first, 'repeat': repeat, 'new_audit_repeat': next_run, 'mock_new_audit_id': next_audit,
            'mock_issues_created': len(ticketed), 'mock_writes_once': writes_after_first,
            'rendered_examples': rendered}


def public_inventory(path, lookup=public_json):
    """Match captured bodies to current issues and authenticate their bot anchors by GET."""
    baseline = json.loads(path.read_bytes().decode('utf-8-sig'))
    if isinstance(baseline, dict):
        baseline = baseline.get('issues', baseline)
    if isinstance(baseline, dict):
        baseline = [dict(value, number=int(key)) if isinstance(value, dict)
                    else dict(number=int(key), body=value) for key, value in baseline.items()]
    expected = {entry.get('number', entry.get('issue_number')): entry for entry in baseline}
    if len(expected) != len(baseline) or not expected:
        raise ValueError('Missing or duplicate issues in baseline inventory')
    issues, comments = [], []
    for number, entry in sorted(expected.items()):
        issue = lookup(f'{API_ISSUES}/{number}')
        if (issue_number(issue) != number or not bot(issue.get('user')) or 'body' not in entry
                or issue['body'] != entry['body'] or ('id' in entry and entry['id'] != issue['id'])):
            raise ValueError(f'Current issue #{number} does not match its captured record and body')
        thread = lookup(f'{API_ISSUES}/{number}/comments?per_page=100')
        if len(thread) != issue['comments'] or len(thread) >= 100:
            raise ValueError(f'Incomplete comment inventory for #{number}')
        issues.append(issue)
        comments.extend(thread)
    return issues, comments


def replay_inventory(current, status, cases, public, inventory, compare, now):
    api = MemoryIssues(public[0]['source_commit'], compare=compare)
    issues, comments = inventory
    api.issues = {issue['number']: dict(issue) for issue in issues}
    api.comments = list(comments)
    keys = {}
    for issue in issues:
        thread = [comment for comment in comments if comment['issue_url'] == f'{API_ISSUES}/{issue["number"]}']
        tags, valid, anchored, _ = case_identity(issue, thread)
        if not valid or not anchored:
            raise ValueError(f'Current issue #{issue["number"]} lacks verified identity')
        key = next(iter(tags))
        if key in keys:
            raise ValueError(f'Duplicate issue binding for {key}')
        keys[key] = (issue['number'], issue['id'])
    inventory_cases = [case for case in cases if case_key(case) in keys]
    if {case_key(case) for case in inventory_cases} != keys.keys():
        raise ValueError('Original observations do not cover the complete requested case inventory')
    projected = inventory_cases + [case for case in cases if case_key(case)[1] == 'trading-observation'
                                    and (public[1]['trading_notices'].get(case[0]) or {}).get('review_by')]
    projected.sort(key=case_key)
    plans = list(payloads(current, status, projected))
    first = [run(api, plan, public, now=now) for plan in plans]
    rows = [item for receipt in first for item in receipt['cases']]
    if any(receipt['state'] != 'complete' for receipt in first):
        raise ValueError('Inventory replay failed to reconcile a case')
    if any(keys[(row['venue_id'], row['kind'])] != (row['issue'], row['issue_id'])
           or ('followup' not in row and api.issues[row['issue']]['state'] == 'open')
           for row in rows if row['kind'] == 'named-listing'):
        raise ValueError('An existing issue was replaced or left without a disposition')
    writes = list(api.writes)
    for plan in plans:
        if run(api, plan, public, now=now)['state'] != 'complete':
            raise ValueError('Duplicate replay was incomplete')
    if writes != api.writes or set(api.issues) != {issue['number'] for issue in issues}:
        raise ValueError('Duplicate replay wrote to the mock inventory')
    names = {row['venue_id']: row['pub_name'] for row in public[1]['rows']}
    for row in rows:
        row['venue_name'] = names[row['venue_id']]
        if row.get('issue'):
            row['url'] = f'{ISSUES}/{row["issue"]}'
    return {'inventory_cases': sorted(rows, key=lambda row: row.get('issue') or 0),
            'mock_writes_once': len(writes), 'mock_writes_repeat': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-state', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--release-root', type=Path, help='Git checkout containing the matching release and source history')
    source.add_argument('--live', action='store_true', help='Check public main and Pages by anonymous GET')
    parser.add_argument('--git', default='git', help='Git executable for the offline checkout')
    parser.add_argument('--inventory', type=Path, help='Original issue bodies to verify against public issue and comment GETs')
    parser.add_argument('--expected-count', type=int, help='Require this many captured and matched issues')
    parser.add_argument('--as-of', type=parse_utc, help='UTC replay clock for an older retained snapshot')
    args = parser.parse_args()
    if args.expected_count is not None and (not args.inventory or args.expected_count < 1):
        parser.error('--expected-count requires an inventory and a positive count')
    now = args.as_of or utc_now()
    current, observations, status = snapshot(args.audit_state, now, inspect=True)
    if current['mode'] != 'scheduled_audit':
        raise ValueError('Acceptance requires a normal scheduled browser execution')
    if args.live:
        public = baseline()
        compare = live_comparison(public[0]['source_commit'])
    else:
        public, compare = offline_checkout(args.release_root, args.git)
    cases = project(current, observations, status, public)
    if not cases:
        raise ValueError('The current real audit has no review cases to replay')
    if args.inventory:
        inventory = public_inventory(args.inventory)
        if args.expected_count is not None and len(inventory[0]) != args.expected_count:
            raise ValueError('Baseline does not contain the required number of cases')
        creation = replay_inventory(current, status, cases, public, inventory, compare, now)
    else:
        creation = replay(current, status, cases, public, compare, now=now)
    print(json.dumps({'audit_id': current['audit_id'], 'browser_run_id': current['browser_execution_id'],
                      'scheduler_execution_id': current['scheduler_execution_id'],
                      'release_id': current['release_id'], 'findings': len(status['findings']),
                      'audit_source_commit': current['source_commit'],
                      'checked_release_commit': public[0]['source_commit'], **creation}, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
