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

from bass_maps_cases import (AMBIGUOUS, APP_ACTOR, APP_LOGIN, DISPATCH_LIMIT, HEX, MAX_RECHECKS, MAX_RECHECK_AGE, PAYLOAD_VERSION,
                             RECEIPT_VERSION, REPO, UUID, VENUE, WORKFLOW, case_key, digest, encode, google_result, load_strict,
                             matches, parse_utc, payloads, project_live, read_bytes, sha256, utc_now, validate_payload)
from bass_maps_recheck import MAX_QUEUE, REQUESTS, claimed_tokens, demand_runs, on_demand_start, outcome_file, target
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
                'case_identity_conflict', 'duplicate_trusted_cases', 'separate_trading_review', 'failed',
                'rechecked', 'recheck_held'}
CASE_GAPS = {'case_identity_conflict', 'duplicate_trusted_cases', 'recheck_held', 'changed_closed_for_review'}
TICKETED = {'created', 'reused', 'changed', 'recovered', 'closed_identical', 'changed_closed_for_review', 'rechecked'}
FOLLOWUPS = 'maps-followups.json'
FOLLOWUP_STATES = {'scheduled', 'complete', 'exhausted', 'postal_evidence_held', 'owner_reply_preserved',
                   'closed_externally', 'publisher_review', 'owner_question', 'retained_readback'}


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
    expected = {case_key(case): case for case in payload['cases']}
    observed = set()
    for item in receipt['cases']:
        key = item['venue_id'], item['kind']
        issue, record = item.get('issue'), item.get('issue_id')
        if (key in observed or key not in expected or expected[key][2] != item['evidence']
                or item['disposition'] not in DISPOSITIONS
                or (issue is not None and (type(issue) is not int or issue <= 0))
                or (record is not None and (type(record) is not int or not 0 < record < 10**20))
                or ((issue is None or record is None) and item['disposition'] in TICKETED)):
            raise ValueError('wrong_per_venue_receipt')
        if followup := item.get('followup'):
            if (key[1] != 'named-listing' or issue != followup['issue'] or record != followup['issue_id']
                    or followup['venue'] != key[0] or followup['binding'] != expected[key][1]
                    or type(followup['revision']) is not int or followup['revision'] <= 0
                    or followup['status'] not in FOLLOWUP_STATES
                    or type(followup['attempts']) is not int or not 0 <= followup['attempts'] <= MAX_RECHECKS
                    or type(followup['visits']) is not int or not 0 <= followup['visits'] <= followup['attempts']):
                raise ValueError('wrong_followup_receipt')
            if request := item.get('recheck'):
                wanted = {field: followup[field] for field in ('issue', 'issue_id', 'generation', 'due')}
                wanted.update(attempt=followup['attempts'] + 1, token=request['token'])
                if followup['status'] != 'scheduled' or request != target(wanted, key[0], expected[key][1]):
                    raise ValueError('wrong_recheck_request_receipt')
            elif followup['status'] == 'scheduled' and item['disposition'] != 'recheck_held':
                raise ValueError('missing_recheck_request_receipt')
        elif item.get('recheck'):
            raise ValueError('unexpected_recheck_request_receipt')
        check = payload.get('recheck', {})
        if 'on_demand' in check and item['disposition'] == 'rechecked':
            result = (followup or {}).get('result') or {}
            if (issue != check['issue'] or record != check['issue_id'] or not followup
                    or followup.get('event') != check['token'] or result.get('on_demand') != check['on_demand']['issued_at']
                    or result.get('digest') != check['on_demand']['digest'] or result.get('original_due') != check['due']
                    or result.get('at') != check['observed'] or result.get('observations') != check['results']):
                raise ValueError('wrong_on_demand_receipt')
        observed.add(key)
    if receipt['state'] == 'complete' and (observed != set(expected) or any(
            item['disposition'] == 'failed' for item in receipt['cases'])):
        raise ValueError('incomplete_per_venue_receipt')
    completed = receipt.get('completed_followups', [])
    seen = set()
    if type(completed) is not list or (completed and ('recheck' in payload or payload['part'] != 1)):
        raise ValueError('wrong_completed_followups')
    outside = {(item['venue_id'], item['issues'][0]) for item in receipt.get('known_outside_part', [])
               if completed and item['kind'] == 'named-listing' and item['in_release'] and not item['identity_conflict']
               and len(item['issues']) == 1}
    for item in completed:
        if (not matches(item['venue'], VENUE) or not matches(item['binding'], HEX)
                or (item['venue'], 'named-listing') in expected or (item['venue'], item['issue']) not in outside
                or type(item['issue']) is not int or item['issue'] <= 0
                or type(item['issue_id']) is not int or not 0 < item['issue_id'] < 10**20 or item['issue_id'] in seen
                or type(item['revision']) is not int or item['revision'] <= 0
                or item['status'] != 'complete' or item['due'] is not None
                or type(item['attempts']) is not int or not 0 <= item['attempts'] <= MAX_RECHECKS
                or type(item['visits']) is not int or not 0 <= item['visits'] <= item['attempts']):
            raise ValueError('wrong_completed_followup')
        seen.add(item['issue_id'])
    return receipt


def read_followups(state):
    path = state / FOLLOWUPS
    if path.is_symlink():
        raise ValueError('linked_followup_store')
    return load_strict(read_bytes(path)) if path.exists() else {}


def keep_followups(store, payload, receipt):
    cases = {case_key(case): case for case in payload['cases']}
    for item in receipt['cases']:
        latest = item.get('followup')
        if not latest or item['disposition'] == 'recheck_held':
            continue
        identifier = str(item['issue_id'])
        previous = store.get(identifier)
        if previous and (previous['revision'] > latest['revision'] or
                         previous['revision'] == latest['revision'] and latest['status'] != 'closed_externally'):
            continue
        store[identifier] = dict(revision=latest['revision'], status=latest['status'],
                                 case=cases[(item['venue_id'], item['kind'])], request=item.get('recheck'),
                                 issue=item['issue'], due=latest['due'], attempts=latest['attempts'],
                                 visits=latest['visits'], result=latest['result'])
    for latest in receipt.get('completed_followups', []):
        previous = store.get(str(latest['issue_id']))
        if (previous and previous['revision'] < latest['revision'] and previous['issue'] == latest['issue']
                and previous['case'][:2] == [latest['venue'], latest['binding']]):
            previous.update({key: latest[key] for key in ('revision', 'status', 'due', 'attempts', 'visits', 'result')},
                            request=None)


def recheck_payload(proof, item, now):
    request = item['request']
    if proof['request'] != request:
        raise ValueError('recheck_outcome_request_mismatch')
    finished, due = parse_utc(proof['finished']), parse_utc(request['due'])
    if finished < now - MAX_RECHECK_AGE:
        raise ValueError('recheck_outcome_expired')
    grant = proof.get('on_demand')
    earliest = on_demand_start(grant, request['token'], due, finished) if grant is not None else due
    rows = proof['rows']
    if (not earliest <= finished <= now or not isinstance(rows, list) or len(rows) > 2
            or (grant is not None and not rows)
            or any(row['provider'] != 'hermes-browser' or row['venue_id'] != request['venue']
                   or row['binding_signature'] != request['binding']
                   or not earliest <= parse_utc(row['attempted_at']) <= finished
                   or bool(row['checked_at']) == (row['category'] == 'unavailable')
                   or row['checked_at'] and not parse_utc(row['attempted_at']) <= parse_utc(row['checked_at']) <= finished
                   for row in rows)
            or len({row['attempted_at'] for row in rows}) > 1):
        raise ValueError('invalid_local_recheck_outcome')
    results = sorted([row['category'], google_result(row['result_url'])] for row in rows)
    check = {key: request[key] for key in ('issue', 'issue_id', 'token', 'due')}
    check.update(observed=max((row['checked_at'] or row['attempted_at'] for row in rows),
                              key=parse_utc, default=proof['finished']),
                 results=results or [['not_reached', 'unavailable']])
    if grant is not None:
        check['on_demand'] = grant
    return validate_payload(dict(v=PAYLOAD_VERSION, audit=proof['audit'], browser=proof['browser'],
                                 source=proof['source'], release=proof['release'], finished=proof['finished'],
                                 part=1, parts=1, cases=[item['case']], recheck=check))


def demand_outcomes(audit_state, authorized):
    runs = demand_runs(audit_state, lambda path: load_strict(read_bytes(path)))
    if authorized is not None:
        if authorized not in runs or not runs[authorized].get('results'):
            raise ValueError('on_demand_run_has_no_verified_results')
        runs = {authorized: runs[authorized]}
    outcomes = {}
    for key, run in runs.items():
        if 'results' not in run:
            continue
        grant = run['grant']
        requests = {item['token']: item for item in run['requests']}
        if (key != grant['digest'] or key != run['digest'] or sorted(requests) != grant['tokens']
                or grant['issued_at'] != run['issued_at'] or set(run['results']) - requests.keys()):
            raise ValueError('on_demand_proof_scope_mismatch')
        for token, rows in run['results'].items():
            if token in outcomes:
                raise ValueError('duplicate_on_demand_outcome')
            outcomes[token] = dict(request=requests[token], rows=rows, finished=run['finished'],
                                   audit=run['audit'], browser=run['browser'], source=run['source_commit'],
                                   release=run['release_id'], on_demand=grant)
    return outcomes, claimed_tokens(runs)


def recheck_plans(audit_state, followups, now, gaps, outcomes, *, demand_only):
    for item in followups.values():
        request = item['request']
        if request is None:
            continue
        try:
            path = outcome_file(audit_state, request['token'])
            if path.is_symlink():
                raise ValueError('linked_recheck_outcome')
            if request['token'] in outcomes:
                if path.exists():
                    raise ValueError('conflicting_recheck_outcomes')
                yield recheck_payload(outcomes[request['token']], item, now)
            elif not demand_only and path.exists():
                proof = load_strict(read_bytes(path))
                if 'on_demand' in proof:
                    raise ValueError('unexpected_on_demand_proof')
                yield recheck_payload(proof, item, now)
        except (OSError, ValueError, KeyError, TypeError) as error:
            reason = str(error) if type(error) is ValueError and matches(str(error), r'[a-z_]{1,80}') else type(error).__name__
            gaps.append({'issue': request['issue'], 'disposition': 'recheck_outcome_held', 'reason': reason})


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


def audit_admission(current, status, cases):
    # Validate every projected row with the existing V4 rules before omitting
    # anything. A URL (even a named place or marker) can still be ambiguous.
    original = list(payloads(current, status, cases))
    ignored = [case[0] for case in cases if case[3] == AMBIGUOUS]
    return original, [case for case in cases if case[3] != AMBIGUOUS], dict(
        count=len(ignored), venue_ids=ignored, reason='ambiguous_only')


def consume(audit_state, state, get_actions, *, now=None, lookup=project_live, authorized=None,
            discrepancies_only=False):
    now = now or utc_now()
    lock = acquire_file_lock(state / 'consumer.lock')
    if lock is None:
        return {'state': 'already_running'}
    try:
        followups, gaps = read_followups(state), []
        plans, legacy, error, audit_only = {}, {}, None, None
        if authorized is None:
            try:
                current, status, cases = lookup(audit_state, now=now)
                if discrepancies_only:
                    original, cases, audit_only = audit_admission(current, status, cases)
                    if audit_only['count']:
                        legacy = {digest(payload): payload for payload in original}
                    batches = payloads(current, status, cases) if legacy else original
                else:
                    batches = payloads(current, status, cases)
                plans = {digest(payload): payload for payload in batches}
            except (OSError, ValueError, KeyError, TypeError) as failure:
                error = str(failure) if re.fullmatch(r'[a-z_]{1,80}', str(failure)) else type(failure).__name__
        # Targeted receipts are independent of the rotating snapshot. An
        # already completed audit or a fully unavailable batch cannot mask them.
        try:
            outcomes, claimed = demand_outcomes(audit_state, authorized)
        except (OSError, ValueError, KeyError, TypeError) as failure:
            if authorized is not None:
                raise
            outcomes, claimed = {}, set()
            gaps.append(dict(disposition='on_demand_store_held', reason=type(failure).__name__))
        follow_plans = {digest(payload): payload for payload in recheck_plans(
            audit_state, followups, now, gaps, outcomes, demand_only=authorized is not None)}
        plans = {**follow_plans, **plans}
        active = {}
        candidates = list(state.glob('receipt-*.json'))
        known = plans.keys() | legacy.keys()
        for path in candidates:
            if (authorized is None and path.stat().st_mtime < (now - timedelta(days=3)).timestamp()
                    and path.stem.removeprefix('receipt-') not in known):
                continue
            if path.is_symlink():
                raise ValueError('invalid_local_receipt_path')
            record = load_strict(read_bytes(path))
            if record['payload'].get('v') != PAYLOAD_VERSION:
                # V2/V3 intake completion did not evaluate the follow-up
                # lifecycle. Keep the original bytes and reconcile the V4
                # projection under its own content-addressed receipt.
                continue
            if (authorized is not None
                    and record['payload'].get('recheck', {}).get('on_demand', {}).get('digest') != authorized):
                continue
            key = digest(validate_payload(record['payload']))
            if path.name != f'receipt-{key}.json':
                raise ValueError('invalid_local_receipt_path')
            if key in plans or key in legacy or record['state'] not in TERMINAL or authorized is not None:
                active[key] = record
        actions = None

        def advance(key, record, *, current):
            nonlocal actions
            if record['state'] in TERMINAL:
                return
            if actions is None:
                actions = get_actions()
            path = state / f'receipt-{key}.json'

            def save():
                latest = record['attempts'][-1].get('receipt') if record['attempts'] else None
                if latest:
                    keep_followups(followups, record['payload'], latest)
                    atomic_json(state / FOLLOWUPS, followups)
                atomic_json(path, record)
            try:
                reconcile(record, actions, now, save, current=current)
                record.pop('last_error', None)
            except (OSError, ValueError, KeyError, TypeError, BadZipFile) as failure:
                record['last_error'] = type(failure).__name__
                if record['attempts']:
                    last = record['attempts'][-1]
                    if now - parse_utc(last['started']) >= STALLED and not last.get('terminal'):
                        last['terminal'] = 'readback_unavailable'
            save()

        read_back = set()
        if any(key in active and key not in plans for key in legacy):
            # This exact snapshot already used the old partitioning. Keep its
            # completed parts and read back dispatched parts without retrying
            # their ambiguity. Replace only unfinished work, in the same parts.
            plans = dict(follow_plans)
            for key, payload in legacy.items():
                kept = [row for row in payload['cases'] if row[3] != AMBIGUOUS]
                if len(kept) != len(payload['cases']) and key in active:
                    record = active[key]
                    if record['attempts']:
                        advance(key, record, current=False)
                        read_back.add(key)
                    if record['state'] == 'complete' or (key in read_back and record['state'] == 'pending'):
                        plans[key] = payload
                        continue
                if kept or payload['part'] == 1:
                    revised = validate_payload(dict(payload, cases=kept))
                    plans[digest(revised)] = revised
        active = {key: record for key, record in active.items()
                  if key in plans or record['state'] not in TERMINAL or authorized is not None}
        for key, payload in plans.items():
            active.setdefault(key, dict(payload=payload, attempts=[], state='pending'))
        for key, record in active.items():
            if key not in read_back:
                advance(key, record, current=key in plans)
        requests = sorted((item['request'] for item in followups.values() if item['request']),
                          key=lambda item: (parse_utc(item['due']), item['issue']))
        if len(requests) > MAX_QUEUE:
            raise ValueError('targeted_recheck_queue_exceeded')
        queue_path = audit_state / REQUESTS
        if queue_path.is_symlink():
            raise ValueError('linked_recheck_requests')
        if requests or queue_path.exists():
            encoded = load_strict(read_bytes(queue_path)) if queue_path.exists() else []
            if requests != encoded:
                atomic_json(queue_path, requests)
        if authorized is not None:
            parts = []
            for record in active.values():
                check = record['payload']['recheck']
                last = record['attempts'][-1] if record['attempts'] else {}
                observed = last.get('receipt', {}).get('cases', [])
                parts.append(dict(issue=check['issue'], issue_id=check['issue_id'], state=record['state'],
                                  run_id=last.get('run_id'), error=record.get('last_error'),
                                  disposition=observed[0]['disposition'] if observed else None))
            accepted = sum(part['disposition'] == 'rechecked' and part['state'] == 'complete' for part in parts)
            result = 'complete' if accepted == len(outcomes) else 'pending'
            if (len(parts) != len(outcomes) or any(part['state'] in ('attempts_exhausted', 'superseded')
                                                  or part['disposition'] == 'recheck_held' for part in parts)):
                result = 'blocked'
            return dict(state=result, digest=authorized, verified_results=len(outcomes), accepted=accepted,
                        receipts=sorted(parts, key=lambda part: part['issue']), needs_attention=gaps)
        for item in followups.values():
            if item['status'] in ('exhausted', 'postal_evidence_held', 'owner_reply_preserved', 'publisher_review',
                                  'owner_question', 'retained_readback'):
                gaps.append({field: item[field] for field in ('issue', 'status', 'attempts', 'visits')})
            elif item['request'] and parse_utc(item['due']) <= now:
                token = item['request']['token']
                if token not in outcomes and not outcome_file(audit_state, token).exists():
                    gaps.append(dict(issue=item['issue'], due=item['due'], disposition=(
                        'on_demand_result_held' if token in claimed else 'awaiting_targeted_audit')))
        outside = {}
        audit_plans = {key for key, plan in plans.items() if 'recheck' not in plan}
        projected = {case_key(case) for key in audit_plans for case in plans[key]['cases']
                     if not discrepancies_only or case[3] != AMBIGUOUS}
        for record in active.values():
            if record['attempts']:
                receipt = record['attempts'][-1].get('receipt', {})
                gaps.extend({'run_id': receipt['run_id'], **{
                    field: item.get(field) for field in ('venue_id', 'kind', 'issue', 'issue_id', 'issues',
                                                         'disposition')
                }} for item in receipt.get('cases', [])
                            if item['disposition'] in CASE_GAPS)
                if digest(record['payload']) in audit_plans:
                    for item in receipt.get('known_outside_part', []):
                        key = item['venue_id'], item['kind']
                        if key not in projected:
                            outside[key] = item
        return {'state': 'blocked' if error else 'complete' if all(
            active[key]['state'] == 'complete' for key in plans) else 'pending',
                **({'audit_only': audit_only} if audit_only is not None else {}),
                'snapshot_error': error, 'needs_attention': gaps, 'unmatched_cases': list(outside.values()),
                'targeted_checks': [{key: item[key] for key in ('issue', 'venue', 'due', 'attempt')} for item in requests],
                'receipts': [{
                    'audit': record['payload']['audit'], 'part': record['payload']['part'], 'state': record['state'],
                    'mode': 'targeted_recheck' if 'recheck' in record['payload'] else 'audit_projection',
                    'run_id': record['attempts'][-1].get('run_id') if record['attempts'] else None,
                    'error': record.get('last_error'), 'path': f'receipt-{key}.json',
                } for key, record in active.items()]}
    finally:
        release_file_lock(lock)


def scheduled(audit_state, state, home, identifier, key_file, packages, repo, *, authorized=None,
              discrepancies_only=False):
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
        result = consume(audit_state, state, app, authorized=authorized, discrepancies_only=discrepancies_only)
    except (OSError, ValueError, KeyError, TypeError, AppInstallationError) as error:
        result = dict(state='blocked', reason=type(error).__name__)
    print(encode(result))
    return int(result['state'] == 'blocked' or any(
        part['state'] == 'attempts_exhausted' or part['error'] for part in result.get('receipts', [])))


def inspect(audit_state, *, lookup=project_live):
    current, status, cases = lookup(audit_state, inspect=True)
    result = {'audit': current['audit_id'], 'browser': current.get('browser_execution_id'),
              'release': current['release_id'], 'findings': len(status['findings']), 'cases': cases}
    if current['mode'] == 'scheduled_audit':
        _, admitted, audit_only = audit_admission(current, status, cases)
        result.update(admitted_cases=len(admitted), audit_only=audit_only)
    print(encode(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inspect', required=True, type=Path, metavar='AUDIT_STATE',
                        help='Read-only projection and live release verification without App authentication')
    args = parser.parse_args()
    inspect(args.inspect)
