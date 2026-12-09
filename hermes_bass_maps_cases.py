"""Reconcile one installed audit into the fixed issue-only Actions workflow."""

import argparse
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid
from zipfile import BadZipFile, ZipFile

from bass_maps_cases import (APP_ACTOR, APP_LOGIN, DISPATCH_LIMIT, PAYLOAD_VERSION, RECEIPT_VERSION, REPO, UUID,
                             WORKFLOW, case_key, digest, encode, load_strict, matches, parse_utc, payloads, project_live, read_bytes,
                             sha256, utc_now, validate_payload)
from github_owner_app import AppInstallationError, OwnerReplyApp, check_key_path, checked_site_packages
from hermes_file_lock import acquire_file_lock, release_file_lock
from hermes_google_runner import atomic_json


API = f'https://api.github.com/repos/{REPO}'
RUNS = '/actions/runs'
DISPATCH = f'/actions/workflows/{WORKFLOW}'
RUN_NAME = 'Bass Maps audit '
ARTIFACT = 'bass-maps-receipt'
RECEIPT = ARTIFACT + '.json'
MAX_BYTES = 1_000_000
RETRY_DELAY = timedelta(minutes=10)
STALLED = timedelta(hours=2)
MAX_ATTEMPTS = 5
TERMINAL = {'complete', 'attempts_exhausted', 'superseded'}
DISPOSITIONS = {'created', 'reused', 'changed', 'recovered', 'closed_identical', 'changed_closed_for_review',
                'case_identity_conflict', 'duplicate_trusted_cases', 'separate_trading_review', 'failed'}
CASE_GAPS = {'case_identity_conflict', 'duplicate_trusted_cases'}
MAIL_GAPS = {'delivery_failed', 'delivery_held'}
TICKETED = {'created', 'reused', 'changed', 'recovered', 'closed_identical', 'changed_closed_for_review'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


open_exact = build_opener(ProxyHandler({}), NoRedirect()).open


class Actions:
    def __init__(self, token='', *, opener=open_exact):
        self.token, self.opener = token, opener

    def request(self, url, payload=None, *, auth=True, raw=False):
        path = url.removeprefix(API)
        supported = (path.startswith(DISPATCH + '/runs?') or re.fullmatch(
            r'/actions/(?:runs/[1-9]\d*(?:/artifacts\?per_page=100)?|artifacts/[1-9]\d*/zip)', path))
        if auth and (not url.startswith(API) or (path != DISPATCH + '/dispatches' if payload is not None else not supported)):
            raise ValueError('wrong_actions_destination')
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10',
                   'User-Agent': 'BassBeerMap-audit-intake', 'Cache-Control': 'no-cache'}
        if auth and self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            data = encode(payload).encode('ascii')
        with self.opener(Request(url, data=data, headers=headers), timeout=20) as response:
            body = response.read(MAX_BYTES + 1)
            if response.status != 200 or response.geturl() != url or len(body) > MAX_BYTES:
                raise ValueError('unexpected_actions_response')
            return body if raw else load_strict(body)

    def dispatch(self, payload, correlation):
        if not self.token or not matches(correlation, UUID):
            raise ValueError('dispatch_requires_app')
        request = {'ref': 'main', 'inputs': {'audit_cases': encode(validate_payload(payload)), 'correlation': correlation}}
        if len(encode(request)) > DISPATCH_LIMIT:
            raise ValueError('oversize_dispatch_request')
        result = self.request(API + DISPATCH + '/dispatches', request)
        run_id = result['workflow_run_id']
        if (type(run_id) is not int or run_id <= 0 or result.get('run_url') != f'{API}{RUNS}/{run_id}'
                or result.get('html_url') != f'https://github.com/{REPO}{RUNS}/{run_id}'):
            raise ValueError('invalid_dispatch_run_id')
        return run_id

    def find(self, correlation, started):
        lower_bound = (started - timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        for page in range(1, 5):
            result = self.request(API + DISPATCH + f'/runs?branch=main&event=workflow_dispatch&'
                                                   f'created=%3E%3D{lower_bound}&per_page=50&page={page}')
            runs = result['workflow_runs']
            found = [run for run in runs if run.get('display_title') == RUN_NAME + correlation
                     and (run.get('actor') or {}).get('id') == APP_ACTOR]
            if found:
                if len(found) != 1:
                    raise ValueError('multiple_correlated_runs')
                return found[0]
            if len(runs) < 50:
                return None
        raise ValueError('workflow_run_search_exceeded_bound')

    def run(self, run_id):
        if type(run_id) is not int or run_id <= 0:
            raise ValueError('invalid_actions_run_id')
        return self.request(f'{API}{RUNS}/{run_id}')

    def artifact(self, run_id):
        result = self.request(f'{API}{RUNS}/{run_id}/artifacts?per_page=100')
        items = result['artifacts']
        if result['total_count'] != len(items):
            raise ValueError('unexpected_artifact_inventory')
        items = [item for item in items if item.get('name') == ARTIFACT and item.get('expired') is False]
        if not items:
            return None
        if len(items) != 1:
            raise ValueError('duplicate_intake_artifact')
        item = items[0]
        artifact_id, size = item['id'], item['size_in_bytes']
        if type(artifact_id) is not int or artifact_id <= 0 or type(size) is not int or not 0 < size <= MAX_BYTES:
            raise ValueError('invalid_artifact_metadata')
        # The API redirects to a short-lived signed blob URL. Never forward the App token.
        try:
            archive = self.request(f'{API}/actions/artifacts/{artifact_id}/zip', raw=True)
        except HTTPError as error:
            if error.code != 302:
                raise
            location = error.headers.get('Location', '')
            target = urlsplit(location)
            if (target.scheme != 'https' or not re.fullmatch(
                    r'[a-z0-9-]+\.(?:blob\.core\.windows\.net|actions\.githubusercontent\.com|actions\.githubassets\.com)',
                    target.netloc) or not target.path or target.fragment):
                raise ValueError('invalid_artifact_redirect') from None
            archive = self.request(location, auth=False, raw=True)
        if item.get('digest') != 'sha256:' + sha256(archive):
            raise ValueError('artifact_archive_digest_mismatch')
        with ZipFile(BytesIO(archive)) as package:
            if package.namelist() != [RECEIPT] or package.getinfo(RECEIPT).file_size > MAX_BYTES:
                raise ValueError('invalid_artifact_zip')
            return load_strict(package.read(RECEIPT))


def verify_run(run, correlation, run_id):
    actor = run['actor']
    if (type(run_id) is not int or run_id <= 0 or run['id'] != run_id
            or run['path'] != f'.github/workflows/{WORKFLOW}' or run['head_branch'] != 'main'
            or run['event'] != 'workflow_dispatch' or run['run_attempt'] != 1
            or run['display_title'] != RUN_NAME + correlation or run['repository']['full_name'] != REPO
            or (actor.get('id'), actor.get('login'), actor.get('type')) != (APP_ACTOR, APP_LOGIN, 'Bot')):
        raise ValueError('wrong_actions_run')


def verify_receipt(receipt, payload, run_id, correlation):
    if (receipt['v'] != RECEIPT_VERSION or receipt['run_id'] != run_id or receipt['correlation'] != correlation
            or receipt['audit'] != payload['audit'] or receipt['browser'] != payload['browser']
            or receipt['part'] != payload['part'] or receipt['payload_sha256'] != digest(payload)
            or receipt['state'] not in ('complete', 'partial', 'blocked')):
        raise ValueError('wrong_actions_receipt')
    expected = {case_key(case): case[2] for case in payload['cases']}
    observed = set()
    for item in receipt['cases']:
        key = item['venue_id'], item['kind']
        issue, record = item.get('issue'), item.get('issue_id')
        if (key in observed or expected.get(key) != item['evidence'] or item['disposition'] not in DISPOSITIONS
                or (issue is not None and (type(issue) is not int or issue <= 0))
                or (record is not None and (type(record) is not int or not 0 < record < 10**20))
                or ((issue is None or record is None) and item['disposition'] in TICKETED)):
            raise ValueError('wrong_per_venue_receipt')
        observed.add(key)
    if receipt['state'] == 'complete' and (observed != set(expected) or any(
            item['disposition'] == 'failed' or item.get('reminder') == 'failed_pre_send' for item in receipt['cases'])):
        raise ValueError('incomplete_per_venue_receipt')
    return receipt


def reconcile(record, actions, now, save, *, current):
    if record['state'] in TERMINAL:
        return
    payload, attempts = record['payload'], record['attempts']
    if attempts:
        attempt = attempts[-1]
        started = parse_utc(attempt['started'])
        if not attempt.get('terminal'):
            found = actions.run(attempt['run_id']) if attempt.get('run_id') else actions.find(attempt['correlation'], started)
            if found:
                run_id = found['id']
                verify_run(found, attempt['correlation'], attempt.get('run_id') or run_id)
                attempt['run_id'] = run_id
                if found['status'] == 'completed':
                    try:
                        receipt = actions.artifact(run_id)
                    except (OSError, ValueError, KeyError, TypeError, BadZipFile):
                        if now < parse_utc(found['updated_at']) + RETRY_DELAY:
                            raise
                        receipt = None
                        attempt['receipt_error'] = 'artifact_unavailable_or_invalid'
                    if receipt:
                        try:
                            attempt['receipt'] = verify_receipt(receipt, payload, run_id, attempt['correlation'])
                        except (ValueError, KeyError, TypeError):
                            attempt['receipt_error'] = 'invalid_receipt'
                        else:
                            if found['conclusion'] == 'success' and receipt['state'] == 'complete':
                                record['state'] = 'complete'
                                save()
                                return
                    elif now < parse_utc(found['updated_at']) + RETRY_DELAY:
                        save()
                        return
                    attempt['terminal'] = found['conclusion'] or 'completed_without_conclusion'
                elif now - started < STALLED:
                    save()
                    return
                else:
                    attempt['terminal'] = 'stalled'
            elif now - started < RETRY_DELAY:
                return
            else:
                attempt['terminal'] = 'run_not_found'
            save()
        if now - started < RETRY_DELAY:
            return
    if not current:
        record['state'] = 'superseded'
    elif len(attempts) >= MAX_ATTEMPTS:
        record['state'] = 'attempts_exhausted'
    else:
        attempt = dict(correlation=uuid.uuid4().hex, started=now.isoformat())
        attempts.append(attempt)
        save()  # A timeout may occur after GitHub accepted the dispatch.
        attempt['run_id'] = actions.dispatch(payload, attempt['correlation'])
    save()


def consume(audit_state, state, get_actions, *, now=None, lookup=project_live):
    now = now or utc_now()
    lock = acquire_file_lock(state / 'consumer.lock')
    if lock is None:
        return {'state': 'already_running'}
    try:
        error = None
        try:
            current, status, cases = lookup(audit_state, now=now)
            plans = {digest(payload): payload for payload in payloads(current, status, cases)}
        except (OSError, ValueError, KeyError, TypeError) as failure:
            plans, error = {}, str(failure) if re.fullmatch(r'[a-z_]{1,80}', str(failure)) else type(failure).__name__
        active = {}
        candidates = list(state.glob('receipt-*.json'))
        for path in candidates:
            if path.stat().st_mtime < (now - timedelta(days=3)).timestamp() and path.stem.removeprefix('receipt-') not in plans:
                continue
            if path.is_symlink():
                raise ValueError('invalid_local_receipt_path')
            record = load_strict(read_bytes(path))
            if record['payload'].get('v') != PAYLOAD_VERSION:
                # Keep the historical receipt and its evidence. The new
                # wire version gets its own plan even for this same audit ID.
                continue
            key = digest(validate_payload(record['payload']))
            if path.name != f'receipt-{key}.json':
                raise ValueError('invalid_local_receipt_path')
            if key in plans or record['state'] not in TERMINAL:
                active[key] = record
        for key, payload in plans.items():
            active.setdefault(key, dict(payload=payload, attempts=[], state='pending'))
        actions = None
        for key, record in active.items():
            if record['state'] in TERMINAL:
                continue
            if actions is None:
                actions = get_actions()
            path = state / f'receipt-{key}.json'
            save = lambda: atomic_json(path, record)
            try:
                reconcile(record, actions, now, save, current=key in plans)
                record.pop('last_error', None)
            except (OSError, ValueError, KeyError, TypeError, BadZipFile) as failure:
                record['last_error'] = type(failure).__name__
                if record['attempts']:
                    last = record['attempts'][-1]
                    if now - parse_utc(last['started']) >= STALLED and not last.get('terminal'):
                        last['terminal'] = 'readback_unavailable'
            save()
        gaps = []
        outside = {}
        projected = {case_key(case) for plan in plans.values() for case in plan['cases']}
        for record in active.values():
            if record['attempts']:
                receipt = record['attempts'][-1].get('receipt', {})
                gaps.extend({'run_id': receipt['run_id'], **{
                    field: item.get(field) for field in ('venue_id', 'kind', 'issue', 'issue_id', 'issues',
                                                         'disposition', 'reminder')
                }} for item in receipt.get('cases', [])
                            if item['disposition'] in CASE_GAPS or item.get('reminder') in MAIL_GAPS)
                if digest(record['payload']) in plans:
                    for item in receipt.get('known_outside_part', []):
                        key = item['venue_id'], item['kind']
                        if key not in projected:
                            outside[key] = item
        return {'state': 'blocked' if error else 'complete' if all(
            active[key]['state'] == 'complete' for key in plans) else 'pending',
                'snapshot_error': error, 'needs_attention': gaps, 'unmatched_cases': list(outside.values()),
                'receipts': [{
                    'audit': record['payload']['audit'], 'part': record['payload']['part'], 'state': record['state'],
                    'run_id': record['attempts'][-1].get('run_id') if record['attempts'] else None,
                    'error': record.get('last_error'), 'path': f'receipt-{key}.json',
                } for key, record in active.items()]}
    finally:
        release_file_lock(lock)


def scheduled(audit_state, state, home, identifier, key_file, packages, repo):
    def app():
        key = check_key_path(key_file, repo=repo, home=home, state=state)
        if key.is_relative_to(audit_state.parent):
            raise AppInstallationError('The App key must be outside the audit installation')
        crypto = checked_site_packages(packages, home)
        auth = OwnerReplyApp(identifier, key, crypto)
        if auth.readback()['github_actor_id'] != APP_ACTOR:
            raise AppInstallationError('Unexpected GitHub App actor')
        return Actions(auth.installation_token())

    try:
        result = consume(audit_state, state, app)
    except (OSError, ValueError, KeyError, TypeError, AppInstallationError) as error:
        result = dict(state='blocked', reason=type(error).__name__)
    print(encode(result))
    return int(result['state'] == 'blocked' or any(
        part['state'] == 'attempts_exhausted' or part['error'] for part in result.get('receipts', [])))


def inspect(audit_state):
    current, status, cases = project_live(audit_state, inspect=True)
    print(encode({'audit': current['audit_id'], 'browser': current.get('browser_execution_id'),
                  'release': current['release_id'], 'findings': len(status['findings']), 'cases': cases}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inspect', required=True, type=Path, metavar='AUDIT_STATE',
                        help='Read-only projection and live release verification without App authentication')
    args = parser.parse_args()
    inspect(args.inspect)
