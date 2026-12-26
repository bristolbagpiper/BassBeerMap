"""Run the pinned Google browser worker against a verified public release."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from build_place_review_queue import signatures
from bass_maps_recheck import (ON_DEMAND, bindings, claimed_tokens, demand_runs, due_requests,
                               has_outcome, on_demand_queue, on_demand_start, retain_results)
from hermes_file_lock import acquire_file_lock, release_file_lock
from hermes_google_review import build_status, parse_utc
from hermes_google_runner import REPOSITORY, atomic_json, execute, validate_inputs, verified_venue_diagnostics


PUBLISHER_JOB = '1353548e1bb7'
MAX_BATCH = 45
MAX_JSON = 24_000_000
INPUT_FILES = ('directory-release.json', 'venue-registry.json')
PUBLIC_RELEASE = 'https://bassbeermap.com/directory-release.json'
MAIN_REF = f'https://api.github.com/repos/{REPOSITORY}/git/ref/heads/main'
RAW_ROOT = f'https://raw.githubusercontent.com/{REPOSITORY}'
BATCH_FIELDS = ('selected', 'attempted', 'checked', 'ambiguous', 'unavailable')
EMPTY = {'schema_version': 1, 'observations': []}


class AuditBlocked(ValueError):
    pass


class DirectOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc_now():
    return datetime.now(timezone.utc)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_bytes(path):
    with path.open('rb') as stream:
        data = stream.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise AuditBlocked('local_artifact_too_large')
    return data


def read_json(path):
    return json.loads(read_bytes(path))


def public_json(url):
    request = Request(url, headers={'Cache-Control': 'no-cache', 'Pragma': 'no-cache',
                                    'User-Agent': 'BassBeerMap local browser audit',
                                    'Accept': 'application/json, text/plain;q=0.9'})
    with build_opener(DirectOnly).open(request, timeout=25) as response:
        if response.status != 200 or response.geturl() != url:
            raise AuditBlocked('unexpected_public_response')
        data = response.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise AuditBlocked('public_input_too_large')
    return json.loads(data)


def baseline(lookup=public_json):
    reference = lookup(MAIN_REF)
    commit = reference['object']['sha']
    if (reference['ref'] != 'refs/heads/main' or reference['object']['type'] != 'commit'
            or not re.fullmatch(r'[0-9a-f]{40}', commit)):
        raise AuditBlocked('invalid_main_commit')
    bundle, registry = (lookup(f'{RAW_ROOT}/{commit}/{name}') for name in INPUT_FILES)
    validate_inputs(bundle, registry)
    served = lookup(PUBLIC_RELEASE)
    validate_inputs(served, registry)
    if served['release_id'] != bundle['release_id'] or served != bundle or not bundle['rows']:
        raise AuditBlocked('public_release_differs_from_main')
    edition = bundle['metadata']['directory_month_year']
    if not re.fullmatch(r'(January|February|March|April|May|June|July|August|September|October|November|December) '\
                        r'20[0-9]{2}', edition):
        raise AuditBlocked('invalid_directory_edition')
    return {'source_commit': commit, 'release_id': bundle['release_id'], 'directory_edition': edition}, bundle, registry


def verified_result(root, receipt, bundle, prior=None, *, now):
    """Verify saved artifacts, added observations and independent review reconstruction."""
    if read_json(root / 'last-run.json') != receipt:
        raise AuditBlocked('execution_receipt_changed')
    execution_id = receipt['execution_id']
    if (receipt['schema_version'] != 1 or receipt['provider'] != 'hermes-browser'
            or receipt['state'] not in ('complete', 'blocked')
            or not re.fullmatch(r'[0-9a-f]{32}', execution_id)):
        raise AuditBlocked('invalid_execution_receipt')
    started, finished = (parse_utc(receipt[key]) for key in ('started_at', 'finished_at'))
    if not now - timedelta(days=7) <= started <= finished <= now:
        raise AuditBlocked('invalid_execution_dates')
    batch = receipt['batch']
    if (set(batch) != set(BATCH_FIELDS) or any(type(n) is not int or not 0 <= n <= MAX_BATCH for n in batch.values())
            or not 0 < batch['selected'] or not batch['checked'] <= batch['attempted'] <= batch['selected']
            or batch['checked'] + batch['unavailable'] != batch['attempted']
            or batch['ambiguous'] > batch['checked']):
        raise AuditBlocked('invalid_batch_counts')

    evidence, report = (read_bytes(root / name) for name in ('observations.json', 'hermes-google-status.json'))
    if sha256(evidence) != receipt['observations_sha256'] or sha256(report) != receipt['status_sha256']:
        raise AuditBlocked('execution_artifact_hash_mismatch')
    document, status = json.loads(evidence), json.loads(report)
    records = document['observations']
    additions = [row for row in records if started <= parse_utc(row['attempted_at']) <= finished]
    by_venue = {row['venue_id'] for row in additions}
    if (len(by_venue) != batch['attempted'] or len(additions) > 2 * MAX_BATCH
            or len({row['venue_id'] for row in additions if row['checked_at']}) != batch['checked']
            or any(sum(row['category'] == category for row in additions) != batch[category]
                   for category in ('ambiguous', 'unavailable'))
            or any(parse_utc(row['attempted_at']) > finished or
                   (row['checked_at'] and parse_utc(row['checked_at']) > finished) for row in records)
            or receipt['observations_written'] != batch['attempted']):
        raise AuditBlocked('observations_disagree_with_batch')
    if prior is not None and records != prior['observations'] + additions:
        raise AuditBlocked('previous_observations_changed')
    bindings = {row['venue_id']: signatures(row, bundle['locations'][row['venue_id']])['binding_signature']
                for row in bundle['rows'] if row['venue_id'] in by_venue}
    if any(row['binding_signature'] != bindings.get(row['venue_id']) for row in additions):
        raise AuditBlocked('new_observation_has_wrong_venue_binding')

    checked = parse_utc(status['checked_at'])
    if not started <= checked <= finished:
        raise AuditBlocked('invalid_report_date')
    rebuilt = build_status(root / 'data', document, now=checked, batch=batch)
    rebuilt.update(provider='hermes-browser', run_id=execution_id, run_attempt=1, batch=batch, run_url='',
                   source_execution_finished_at=receipt['finished_at'])
    if (status != rebuilt or receipt['coverage'] != {key: value for key, value in status['counts'].items()
                                                    if key != 'checked_this_run'}):
        raise AuditBlocked('report_disagrees_with_observations')
    return document, status, additions


def prior_snapshot(state):
    pointer = state / 'current.json'
    if not pointer.exists():
        return None, EMPTY
    current = read_json(pointer)
    slot = current['slot']
    if type(slot) is not int or slot not in (0, 1):
        raise AuditBlocked('invalid_current_snapshot')
    root = state / f'snapshot-{slot}'
    observations, status = (read_bytes(root / name) for name in ('observations.json', 'hermes-google-status.json'))
    if (sha256(observations) != current['observations_sha256'] or sha256(status) != current['status_sha256']):
        raise AuditBlocked('retained_snapshot_hash_mismatch')
    return slot, json.loads(observations)


def adopt(source, expected_id, receipt_hash, declared_commit, identity, bundle, registry, now):
    if any((source / name).exists() for name in ('publication-attempt.json', 'publication-receipt.json',
                                                 'publication-auth.json', 'publication.lock', 'publication-repo.git')):
        raise AuditBlocked('adoption_source_has_publisher_state')
    raw = read_bytes(source / 'last-run.json')
    receipt = json.loads(raw)
    commit = receipt['source_commit']
    if (sha256(raw) != receipt_hash or receipt['execution_id'] != expected_id
            or (commit or declared_commit) != identity['source_commit']
            or (declared_commit and declared_commit != identity['source_commit'])
            or receipt['release_id'] != identity['release_id']
            or receipt['state'] != 'complete'):
        raise AuditBlocked('adoption_receipt_does_not_match')
    if any(read_json(source / 'data' / name) != expected
           for name, expected in zip(INPUT_FILES, (bundle, registry))):
        raise AuditBlocked('adoption_data_does_not_match')
    _, _, additions = verified_result(source, receipt, bundle, now=now)
    if read_bytes(source / 'last-run.json') != raw:
        raise AuditBlocked('adoption_source_changed')
    if receipt['batch']['attempted'] != receipt['batch']['selected'] or receipt['batch']['unavailable']:
        raise AuditBlocked('adoption_batch_incomplete')
    return additions


def promote(state, slot, work, output):
    # The unreferenced slot can be replaced without disturbing the current pair.
    destination = state / f'snapshot-{1 if slot == 0 else 0}'
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir()
    for name in ('observations.json', 'hermes-google-status.json'):
        shutil.copyfile(work / name, destination / name)
    atomic_json(state / 'current.json', {
        **output, 'slot': 1 if slot == 0 else 0,
        'observations_sha256': sha256(read_bytes(destination / 'observations.json')),
        'status_sha256': sha256(read_bytes(destination / 'hermes-google-status.json')),
    })


def audit(state, revision, *, scheduler=None, adoption=None, lookup=public_json, runner=execute, diagnostics=None):
    output = dict(schema_version=1, mode='adoption' if adoption else 'scheduled_audit',
                  implementation_commit=revision, audit_id=uuid.uuid4().hex, started_at=utc_now().isoformat(),
                  state='blocked')
    if scheduler:
        output.update(scheduler_job_id=scheduler[0], scheduler_execution_id=scheduler[1])
    lock = acquire_file_lock(state / 'audit.lock')
    if lock is None:
        return dict(output, reason='audit_already_running')
    phase = 'read_state'
    claim = state / 'scheduled.json'
    claimed = False
    try:
        if scheduler:
            day = utc_now().date().isoformat()  # At 07:40 London the UTC and London days are the same.
            if claim.exists():
                previous = read_json(claim)
                if previous['day'] >= day or previous['scheduler_execution_id'] == scheduler[1]:
                    return dict(output, state='duplicate', previous_state=previous['state'],
                                finished_at=utc_now().isoformat())
            atomic_json(claim, dict(day=day, state='running', scheduler_execution_id=scheduler[1]))
            claimed = True
        slot, prior = prior_snapshot(state)
        atomic_json(state / 'last-run.json', dict(output, state='running'))
        phase = 'public_precheck'
        before = baseline(lookup)
        identity, bundle, registry = before
        output.update(identity)
        requested = []
        if scheduler:
            try:
                requested = due_requests(state, bundle, utc_now(), read_json)
            except (OSError, ValueError, KeyError, TypeError) as error:
                output['followup_error'] = type(error).__name__
        with tempfile.TemporaryDirectory(prefix='audit-work-', dir=state) as temporary:
            work = Path(temporary)
            for name, payload in zip(INPUT_FILES, (bundle, registry)):
                atomic_json(work / 'data' / name, payload)
            if adoption:
                phase = 'verify_adoption'
                source, expected_id, receipt_hash, declared_commit = adoption
                additions = adopt(source, expected_id, receipt_hash, declared_commit, identity, bundle, registry, utc_now())
                merged = {(row['venue_id'], row['category'], row['attempted_at']): row for row in prior['observations']}
                for row in additions:
                    key = row['venue_id'], row['category'], row['attempted_at']
                    if key in merged and merged[key] != row:
                        raise AuditBlocked('adoption_conflicts_with_retained_observation')
                    merged[key] = row
                document = dict(EMPTY, observations=list(merged.values()))
                status = build_status(work / 'data', document)
                atomic_json(work / 'observations.json', document)
                atomic_json(work / 'hermes-google-status.json', status)
                added = len(merged) - len(prior['observations'])
                result = 'adopted' if added else 'already_adopted'
                output.update(adopted_execution_id=expected_id, adopted_observations=added)
            else:
                phase = 'browser'
                atomic_json(work / 'observations.json', prior)
                with redirect_stdout(sys.stderr):
                    options = {'priority_ids': tuple(item['venue'] for item in requested)} if requested else {}
                    execution = runner(work, limit=MAX_BATCH, fetch=False, **options)
                output.update(browser_execution_id=execution['execution_id'], browser_state=execution['state'])
                if execution['state'] == 'failed':
                    if (requested and execution['implementation_commit'] == revision
                            and re.fullmatch(r'[0-9a-f]{32}', execution['execution_id']) and baseline(lookup) == before):
                        retain_results(state, requested, [], output, execution['finished_at'])
                    raise AuditBlocked('browser_execution_failed')
                if (execution['implementation_commit'] != revision or execution['source_commit'] is not None
                        or execution['release_id'] != identity['release_id']):
                    raise AuditBlocked('browser_input_identity_mismatch')
                _, status, additions = verified_result(work, execution, bundle, prior, now=utc_now())
                batch = execution['batch']
                output['batch'] = batch
                if execution['state'] == 'blocked' or batch['attempted'] != batch['selected']:
                    result = 'partial' if batch['checked'] else 'blocked'
                    output['reason'] = 'browser_stopped_before_complete_result'
                elif batch['unavailable']:
                    result = 'partial' if batch['checked'] else 'unavailable'
                    output['reason'] = 'venues_unavailable'
                else:
                    result = 'complete'
            phase = 'public_postcheck'
            if baseline(lookup) != before:
                raise AuditBlocked('baseline_changed_during_audit')
            if any(read_json(work / 'data' / name) != expected
                   for name, expected in zip(INPUT_FILES, (bundle, registry))):
                raise AuditBlocked('staged_baseline_changed')
            phase = 'retain_observations'
            if requested:
                retain_results(state, requested, additions, output, execution['finished_at'])
            output.update(counts=status['counts'], findings=[{
                field: str(finding[field])[:180] for field in ('venue_id', 'pub_name', 'postcode', 'reason')
            } for finding in status['findings'][:5]])
            if result != 'already_adopted':
                promote(state, slot, work, dict(output, state=result))
            output['state'] = result
            if diagnostics is not None and not adoption:
                diagnostics.extend(verified_venue_diagnostics(execution, additions))
    except AuditBlocked as error:
        output.update(phase=phase, reason=str(error))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        output.update(phase=phase, reason=type(error).__name__)
    finally:
        try:
            if 'finished_at' not in output and (claimed or adoption or not scheduler):
                output['finished_at'] = utc_now().isoformat()
                atomic_json(state / 'last-run.json', output)
                if claimed:
                    atomic_json(claim, dict(day=day, state=output['state'], scheduler_execution_id=scheduler[1]))
        finally:
            release_file_lock(lock)
    return output


def on_demand_audit(state, revision, authorized, *, lookup=public_json, runner=execute):
    output = dict(state='blocked', mode='on_demand_recheck', digest=authorized)
    lock = acquire_file_lock(state / 'audit.lock')
    if lock is None:
        return dict(output, reason='audit_already_running')
    try:
        runs = demand_runs(state, read_json)
        if authorized in runs:
            claimed = runs[authorized]
            return dict(output, state='duplicate', audit=claimed['audit'], browser=claimed.get('browser'),
                        results=len(claimed.get('results', {})))
        selected, tokens, requests = on_demand_queue(state, read_json)
        if (selected != authorized or claimed_tokens(runs).intersection(tokens)
                or any(has_outcome(state, token) for token in tokens)):
            raise AuditBlocked('on_demand_queue_changed_or_claimed')
        before = baseline(lookup)
        identity, bundle, registry = before
        live = bindings(bundle)
        if any(live.get(item['venue']) != item['binding'] for item in requests):
            raise AuditBlocked('on_demand_venue_binding_changed')
        with tempfile.TemporaryDirectory(prefix='audit-on-demand-', dir=state) as temporary:
            work = Path(temporary)
            for name, payload in zip(INPUT_FILES, (bundle, registry)):
                atomic_json(work / 'data' / name, payload)
            atomic_json(work / 'observations.json', EMPTY)
            if on_demand_queue(state, read_json) != (authorized, tokens, requests):
                raise AuditBlocked('on_demand_queue_changed_before_start')
            issued = utc_now()
            if any(parse_utc(item['due']) <= issued for item in requests):
                raise AuditBlocked('on_demand_request_already_due')
            run = dict(digest=authorized, tokens=tokens, requests=requests, issued_at=issued.isoformat(),
                       audit=uuid.uuid4().hex, **identity)
            runs[authorized] = run
            atomic_json(state / ON_DEMAND, runs)
            output.update(audit=run['audit'], issued_at=run['issued_at'])
            with redirect_stdout(sys.stderr):
                execution = runner(work, limit=len(requests), fetch=False,
                                   priority_ids=tuple(item['venue'] for item in requests))
            if (execution['state'] == 'failed' or execution['implementation_commit'] != revision
                    or execution['source_commit'] is not None or execution['release_id'] != identity['release_id']):
                raise AuditBlocked('on_demand_browser_execution_invalid')
            _, _, additions = verified_result(work, execution, bundle, EMPTY, now=utc_now())
            finished = parse_utc(execution['finished_at'])
            grant = dict(digest=authorized, tokens=tokens, issued_at=run['issued_at'],
                         started_at=execution['started_at'])
            venues = {item['venue']: item for item in requests}
            for item in requests:
                on_demand_start(grant, item['token'], parse_utc(item['due']), finished)
            if (execution['batch']['selected'] != len(requests)
                    or any(row['venue_id'] not in venues for row in additions)):
                raise AuditBlocked('on_demand_browser_scope_mismatch')
            if (baseline(lookup) != before or any(read_json(work / 'data' / name) != expected
                                                   for name, expected in zip(INPUT_FILES, (bundle, registry)))
                    or on_demand_queue(state, read_json) != (authorized, tokens, requests)):
                raise AuditBlocked('on_demand_inputs_changed_during_run')
            results = {}
            for row in additions:
                results.setdefault(venues[row['venue_id']]['token'], []).append(row)
            run.update(grant=grant, browser=execution['execution_id'], finished=execution['finished_at'],
                       results=results)
            atomic_json(state / ON_DEMAND, runs)
            return dict(output, state='complete' if len(results) == len(requests) else 'partial',
                        browser=run['browser'], started_at=grant['started_at'], finished_at=run['finished'],
                        results=len(results), requested=len(requests), batch=execution['batch'],
                        not_reached=[item['issue'] for item in requests if item['token'] not in results])
    except AuditBlocked as error:
        return dict(output, reason=str(error))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return dict(output, reason=type(error).__name__)
    finally:
        release_file_lock(lock)


def main(state, revision, job_id, argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--adopt', type=Path, metavar='VERIFIED_LOCAL_STATE')
    mode.add_argument('--show-recheck-queue', action='store_true')
    mode.add_argument('--run-rechecks-now', metavar='QUEUE_SHA256')
    parser.add_argument('--execution-id')
    parser.add_argument('--receipt-sha256')
    parser.add_argument('--source-commit', help='Independently verified source commit for a local fetch=False run')
    args = parser.parse_args(argv)
    observed_job = os.environ.get('HERMES_CRON_JOB_ID')
    execution = os.environ.get('HERMES_CRON_EXECUTION_ID')
    if args.show_recheck_queue or args.run_rechecks_now is not None:
        if (observed_job or execution or args.execution_id or args.receipt_sha256 or args.source_commit
                or (not args.show_recheck_queue and not re.fullmatch(r'[0-9a-f]{64}', args.run_rechecks_now))):
            parser.error('Use the standalone on-demand mode with an exact queue digest')
        if args.show_recheck_queue:
            digest, _, requests = on_demand_queue(state, read_json)
            output = dict(digest=digest, requests=[{key: item[key] for key in ('issue', 'venue', 'attempt', 'due')}
                                                   for item in requests])
        else:
            output = on_demand_audit(state, revision, args.run_rechecks_now)
        print(json.dumps(output, separators=(',', ':')))
        return int(output.get('state') in ('blocked', 'partial'))
    adoption = scheduler = None
    if args.adopt:
        source = args.adopt.resolve()
        if (observed_job or execution or source == state or state in source.parents or source in state.parents
                or not re.fullmatch(r'[0-9a-f]{32}', args.execution_id or '')
                or not re.fullmatch(r'[0-9a-f]{64}', args.receipt_sha256 or '')
                or (args.source_commit and not re.fullmatch(r'[0-9a-f]{40}', args.source_commit))):
            parser.error('Adoption requires standalone verified local state, execution ID and receipt hash')
        adoption = source, args.execution_id, args.receipt_sha256, args.source_commit
    elif (observed_job == job_id and observed_job != PUBLISHER_JOB and
          re.fullmatch(r'[0-9a-f]{32}', execution or '')
          and not (args.execution_id or args.receipt_sha256 or args.source_commit)):
        scheduler = observed_job, execution
    else:
        print(json.dumps(dict(schema_version=1, state='blocked', reason='native_audit_scheduler_context_required')))
        return 1
    output = audit(state, revision, scheduler=scheduler, adoption=adoption)
    print(json.dumps(output, separators=(',', ':')))
    return int(output['state'] not in ('complete', 'adopted', 'already_adopted')
               and output.get('previous_state') != 'complete')
