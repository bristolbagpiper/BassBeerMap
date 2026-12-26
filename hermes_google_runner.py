"""Fetch the public directory and record local Google checks for the GitHub review."""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid

from directory_release import read_json
from hermes_google_browser import VENUE_DIAGNOSTIC_CODES, run as browse
from hermes_file_lock import acquire_file_lock as _acquire_file_lock, release_file_lock as _release_file_lock
from hermes_google_review import build_status, parse_utc
from install_hermes_google import BASS_JOB_ID, verify_installation

REPOSITORY = 'bristolbagpiper/BassBeerMap'
DEFAULT_STATE = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local')) / 'hermes' / 'bass-map-google'


def now():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def public_json(url, max_bytes=12_000_000):
    request = Request(url, headers={'User-Agent': 'BassBeerMap Hermes location review'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=30) as response:
                data = response.read(max_bytes + 1)
            break
        except HTTPError as error:
            if attempt or error.code not in (500, 502, 503, 504) or error.headers.get('Retry-After'):
                raise
        except (TimeoutError, URLError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if attempt or not isinstance(reason, (TimeoutError, ConnectionResetError, ConnectionAbortedError)):
                raise
        time.sleep(2)
    if len(data) > max_bytes:
        raise ValueError('Public source exceeds size limit')
    return json.loads(data)


def validate_inputs(bundle, registry):
    payload = {key: value for key, value in bundle.items() if key != 'release_id'}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if bundle.get('schema_version') != 1 or bundle.get('release_id') != digest:
        raise ValueError('Invalid published release')
    identifiers = set()
    for row in bundle['rows']:
        identifier = row['venue_id']
        if identifier in identifiers:
            raise ValueError('Duplicate venue identity')
        identifiers.add(identifier)
        entry = registry['venues'][identifier]
        if any(entry['listing'].get(key) != row.get(key) for key in ('pub_name', 'place_name', 'postcode')):
            raise ValueError('Registry and release identities differ')
        location = bundle['locations'][identifier]
        if location['precision'] == 'venue' and any(entry['verified_pin'][key] != location[key] for key in ('lat', 'lng')):
            raise ValueError('Registry and release points differ')
    if identifiers != set(bundle['locations']):
        raise ValueError('Published location coverage differs')


def fetch_inputs(destination, lookup=public_json):
    reference = lookup(f'https://api.github.com/repos/{REPOSITORY}/git/ref/heads/main')
    commit = reference['object']['sha']
    if len(commit) != 40 or any(char not in '0123456789abcdef' for char in commit):
        raise ValueError('Invalid published commit')
    prefix = f'https://raw.githubusercontent.com/{REPOSITORY}/{commit}/'
    bundle = lookup(prefix + 'directory-release.json')
    registry = lookup(prefix + 'venue-registry.json')
    validate_inputs(bundle, registry)
    atomic_json(destination / 'directory-release.json', bundle)
    atomic_json(destination / 'venue-registry.json', registry)
    return commit


def verified_venue_diagnostics(receipt, additions):
    """Accept only bounded reason codes for venues in this execution."""
    reasons = receipt.get('venue_diagnostics')
    if not isinstance(reasons, list) or len(reasons) > receipt['batch']['attempted']:
        return []
    checked = {row['venue_id']: bool(row['checked_at']) for row in additions}
    valid = {}
    for reason in reasons:
        if not isinstance(reason, dict) or set(reason) != {'venue_id', 'stage', 'code'}:
            continue
        venue, stage, code = (reason[key] for key in ('venue_id', 'stage', 'code'))
        if (all(type(value) is str for value in (venue, stage, code)) and venue in checked
                and re.fullmatch(r'[A-Za-z0-9_-]{1,120}', venue)
                and code in VENUE_DIAGNOSTIC_CODES.get(stage, ()) and checked[venue] == (code == 'verified')
                and (code != 'stopped' or receipt['state'] == 'blocked')):
            if venue in valid:
                return []
            valid[venue] = reason
    return list(valid.values())


def execute(state_dir=DEFAULT_STATE, limit=45, venue_ids=(), fetch=True, browser_run=browse, *, priority_ids=()):
    state_dir = Path(state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / 'runner.lock'
    lock_handle = _acquire_file_lock(lock)
    if lock_handle is None:
        raise FileExistsError(f'runner is already active: {lock}')
    receipt_path = state_dir / 'observations.json'
    execution = dict(schema_version=1, provider='hermes-browser', execution_id=uuid.uuid4().hex,
                     started_at=now(), finished_at=None, state='running')
    stage = 'fetch published directory'
    try:
        version = read_json(Path(__file__).with_name('implementation.json'), {})
        execution['implementation_commit'] = version.get('commit')
        atomic_json(state_dir / 'last-run.json', execution)
        data = state_dir / 'data'
        data.mkdir(exist_ok=True)
        commit = fetch_inputs(data) if fetch else None
        stage = 'configure browser'
        browser_home = state_dir / 'browser-home'
        browser_home.mkdir(exist_ok=True)
        config = browser_home / 'config.yaml'
        expected = ('browser:\n  cloud_provider: local\n  backend: builtin\n  engine: chrome\n'
                    '  headed: false\n  use_real_profile: false\n  record_sessions: false\n')
        if config.exists() and config.read_text(encoding='utf-8') != expected:
            raise ValueError('Dedicated browser configuration changed; review before running')
        config.write_text(expected, encoding='utf-8', newline='')
        os.environ['HERMES_HOME'] = str(browser_home)
        for key in ('BROWSERBASE_API_KEY', 'BROWSER_USE_API_KEY', 'FIRECRAWL_API_KEY',
                    'FIRECRAWL_API_URL', 'AGENT_BROWSER_CDP', 'AGENT_BROWSER_PROFILE'):
            os.environ.pop(key, None)
        stage = 'compare venues in Google Maps'
        options = {'priority_ids': priority_ids} if priority_ids else {}
        result = browser_run(data, receipt_path, limit=limit, venue_ids=venue_ids, **options)
        stage = 'build review report'
        batch = {key: result.get(key, 0) for key in ('selected', 'attempted', 'checked', 'ambiguous', 'unavailable')}
        observations = receipt_path.read_bytes()
        document = json.loads(observations)
        status = build_status(data, document, batch=batch)
        execution.update(finished_at=now(), state='blocked' if result['stopped'] else 'complete',
                         source_commit=commit, release_id=read_json(data / 'directory-release.json')['release_id'],
                         observations_written=result['attempted'], batch=batch,
                         observations_sha256=hashlib.sha256(observations).hexdigest(),
                         coverage={key: value for key, value in status['counts'].items() if key != 'checked_this_run'})
        if result['stopped'] and result.get('detail'):
            execution['detail'] = result['detail']
        if result.get('venue_diagnostics'):
            started, finished = (parse_utc(execution[key]) for key in ('started_at', 'finished_at'))
            additions = [row for row in document['observations'] if started <= parse_utc(row['attempted_at']) <= finished]
            reasons = verified_venue_diagnostics(dict(execution, venue_diagnostics=result['venue_diagnostics']), additions)
            if reasons:
                execution['venue_diagnostics'] = reasons
        status.update(provider='hermes-browser', run_id=execution['execution_id'], run_attempt=1, batch=batch,
                      run_url='', source_execution_finished_at=execution['finished_at'])
        stage = 'save review report'
        atomic_json(state_dir / 'hermes-google-status.json', status)
        execution['status_sha256'] = hashlib.sha256((state_dir / 'hermes-google-status.json').read_bytes()).hexdigest()
    except Exception as error:
        execution.update(finished_at=now(), state='failed', failure_code=type(error).__name__,
                         detail=f'Could not {stage} ({type(error).__name__})')
    finally:
        try:
            atomic_json(state_dir / 'last-run.json', execution)
        finally:
            _release_file_lock(lock_handle)
    return execution


def run_production(state_dir, jobs_file, launcher):
    """Scheduler entry point with a fixed batch and a required publication receipt."""
    state_dir = Path(state_dir).resolve()
    cron_execution_id = os.environ.get('HERMES_CRON_EXECUTION_ID')
    output = dict(mode='production', scheduler_job_id=BASS_JOB_ID,
                  scheduler_execution_id=cron_execution_id, production_state='failed')
    try:
        if os.environ.get('HERMES_CRON_JOB_ID') != BASS_JOB_ID or not cron_execution_id:
            raise ValueError('Production entry point requires the native BassBeerMap scheduler')
        if len(sys.argv) != 1:
            raise ValueError('Production launcher accepts no arguments')
        revision = read_json(Path(__file__).with_name('implementation.json'))['commit']
        verify_installation(state_dir, Path(launcher).resolve(), Path(jobs_file).resolve(), revision)
    except (OSError, ValueError, KeyError, TypeError) as error:
        output.update(phase='verify_installation', error=str(error))
        print(json.dumps(output))
        return 1

    from hermes_google_handoff import publish_latest

    execution = execute(state_dir)
    publication = publish_latest(state_dir, expected_execution_id=execution['execution_id'], force_publish=True)
    output.update(execution, publication=publication)
    attempt = read_json(state_dir / 'publication-attempt.json', {})
    commit = publication.get('published_commit')
    if (execution['state'] == 'complete'
            and execution.get('implementation_commit') == revision
            and publication.get('state') in ('published', 'unchanged', 'review_pending')
            and isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}', commit)
            and attempt.get('published_commit') == commit
            and attempt.get('state') == publication['state']
            and attempt.get('execution_id') == publication.get('execution_id') == execution['execution_id']):
        output['production_state'] = 'publication_verified'
    print(json.dumps(output))
    return int(output['production_state'] != 'publication_verified')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE)
    parser.add_argument('--limit', type=int, default=45)
    parser.add_argument('--venue-id', action='append', default=[])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--publish-only', action='store_true', help='Retry the saved execution without a browser run')
    mode.add_argument('--local-only', action='store_true', help='Save local diagnostics without publishing')
    args = parser.parse_args(argv)

    if os.environ.get('HERMES_CRON_JOB_ID') == BASS_JOB_ID:
        parser.error('The native BassBeerMap job must use the guarded production launcher')

    execution = {} if args.publish_only else execute(args.state_dir, args.limit, args.venue_id)
    output = dict(execution)
    output['mode'] = 'local_diagnostic' if args.local_only else 'publication_retry' if args.publish_only else 'manual'
    publication_ok = True
    if not args.local_only:
        # Publication reads the finished receipt after execute releases the runner lock.
        from hermes_google_handoff import publish_latest

        publication = publish_latest(args.state_dir, expected_execution_id=execution.get('execution_id'))
        output['publication'] = publication
        publication_ok = publication['state'] in ('published', 'unchanged', 'review_pending')
    print(json.dumps(output))
    return int(not publication_ok or (bool(execution) and execution['state'] != 'complete'))


if __name__ == '__main__':
    raise SystemExit(main())
