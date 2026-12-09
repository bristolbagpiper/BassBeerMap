"""Replay the real, digest-verified audit projection against a local GitHub mock."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from bass_maps_cases import REPO, SHA, baseline, case_key, digest, payloads, project, snapshot, utc_now
from hermes_google_audit import public_json
from hermes_google_runner import validate_inputs
from tests.test_bass_maps_cases import MemoryIssues, run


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


def replay(current, status, cases, public, compare=None):
    api = MemoryIssues(public[0]['source_commit'], compare=compare)
    sent = []
    expected = {case_key(case) for case in cases}

    def send(note):
        sent.append(note)
        return 'accepted'

    def project_mock(execution, audit):
        receipts = [dict(run(api, payload, public, send), audit=payload['audit'], part=payload['part'])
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

    writes_after_first, mail_after_first = len(api.writes), len(sent)
    repeat, repeated = project_mock('Same-audit repeat', original)
    next_run, next_rows = project_mock('New-audit repeat', next_audit)
    if len(api.writes) != writes_after_first or len(sent) != mail_after_first:
        raise ValueError('An unchanged repeat wrote to the mock or sent a second reminder')
    for rows in (repeated, next_rows):
        for key, row in rows.items():
            if key not in ticketed:
                if row != created[key]:
                    raise ValueError('Trading notice routing changed on repeat')
            elif (row['disposition'], row['issue'], row['issue_id'], row['evidence']) != (
                    'reused', created[key]['issue'], created[key]['issue_id'], created[key]['evidence']):
                raise ValueError('An unchanged repeat failed to reuse the same issue record')
    published = {row['venue_id']: row['pub_name'] for row in public[1]['rows']}
    rendered = {published[key[0]]: {field: api.issues[row['issue']][field] for field in ('title', 'body')}
                for key, row in created.items()
                if key[1] == 'named-listing' and key in ticketed and published[key[0]] in EXAMPLE_VENUES}
    return {'first': first, 'repeat': repeat, 'new_audit_repeat': next_run, 'mock_new_audit_id': next_audit,
            'mock_issues_created': len(ticketed), 'mock_writes_once': writes_after_first,
            'mock_mail_once': mail_after_first, 'rendered_examples': rendered}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-state', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--release-root', type=Path, help='Git checkout containing the matching release and source history')
    source.add_argument('--live', action='store_true', help='Check public main and Pages by anonymous GET')
    parser.add_argument('--git', default='git', help='Git executable for the offline checkout')
    args = parser.parse_args()
    current, observations, status = snapshot(args.audit_state, utc_now(), inspect=True)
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
    creation = replay(current, status, cases, public, compare)
    print(json.dumps({'audit_id': current['audit_id'], 'browser_run_id': current['browser_execution_id'],
                      'scheduler_execution_id': current['scheduler_execution_id'],
                      'release_id': current['release_id'], 'findings': len(status['findings']),
                      'audit_source_commit': current['source_commit'],
                      'checked_release_commit': public[0]['source_commit'], **creation}, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
