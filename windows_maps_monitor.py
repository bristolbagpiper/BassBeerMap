"""Hermes script-only shim for the default standalone BassBeerMap installation."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid


CONSUMER_JOB = 'b3a04a05f37d'
RECEIPT_FAILED = 'consumer_receipt_failed'
STALLED = timedelta(hours=2)  # Consumer's original first-attempt deadline.
RETRY_GRACE = timedelta(minutes=30)


def strict_json(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError('duplicate JSON field')
        return value

    return json.loads(raw, object_pairs_hook=unique)


def read_record(path):
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError('invalid record path')
    with path.open('rb') as stream:
        raw = stream.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError('oversized record')
    return strict_json(raw)


def utc_time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError('non-UTC timestamp')
    return parsed


def latest_consumer_run(runs):
    latest = None
    for path in runs.glob('*.json'):
        item = read_record(path)
        if (item['role'] != 'consumer' or item['phase'] != 'production'
                or item['state'] in ('outside_today_schedule', 'slot_already_attempted')):
            continue
        started = utc_time(item['started_at'])
        if latest is None or started > latest[0]:
            latest = started, path, item
        elif started == latest[0]:
            raise ValueError('ambiguous scheduler runs')
    return latest


def attempt_id(attempt):
    run_id = attempt['run_id']
    if type(run_id) is not int or run_id <= 0 or not re.fullmatch('[0-9a-f]{32}', attempt['correlation']):
        raise ValueError('invalid Actions attempt')
    return run_id


def pending_part(path, record, finished):
    """Check the linkage that the consumer persists, without loading its code."""
    payload = record['payload']
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    if (path.name != f'receipt-{digest}.json' or type(payload['v']) is not int or payload['v'] != 4
            or 'last_error' in record):
        raise ValueError('invalid consumer record')
    attempts = record['attempts']
    last = attempts[-1]

    def has_receipt(attempt, state):
        receipt = attempt['receipt']
        return (
            type(receipt['v']) is int and receipt['v'] == 4 and receipt['state'] == state
            and receipt['payload_sha256'] == digest and type(receipt['run_id']) is int
            and attempt_id(attempt) == receipt['run_id']
            and attempt['correlation'] == receipt['correlation']
            and all(payload[field] == receipt[field] for field in ('audit', 'browser', 'part'))
            and isinstance(receipt['cases'], list)
        )

    latest_start = utc_time(last['started'])
    if latest_start > finished:
        raise ValueError('attempt began after scheduler run')
    if (record['state'] == 'complete' and 'terminal' not in last and 'receipt_error' not in last
            and has_receipt(last, 'complete')):
        return None
    if record['state'] != 'pending' or set(last) != {'correlation', 'started', 'run_id'}:
        raise ValueError('consumer part is not in flight')
    if len(attempts) == 1:
        return latest_start, None
    first = attempts[0]
    first_start = utc_time(first['started'])
    if (len(attempts) != 2 or not first_start < latest_start
            or attempt_id(first) == last['run_id'] or first['correlation'] == last['correlation']
            or first['terminal'] != 'failure' or 'receipt_error' in first
            or not has_receipt(first, 'blocked') or first['receipt']['cases'] != []
            or first['receipt']['reason'] != 'HTTPError'):
        raise ValueError('no verified first replacement')
    return first_start, latest_start


def retry_in_flight(runs, state):
    latest = latest_consumer_run(runs)
    if latest is None:
        return False
    started, path, run = latest
    if run['state'] != 'pending' or run['ok'] is not False or run['reason'] != RECEIPT_FAILED:
        return False
    finished = utc_time(run['finished_at'])
    deadline = utc_time(run['pending_deadline'])
    ids = run['actions_run_ids']
    counts = (run['failed_parts'], run['pending_parts'], run['parts'])
    if (run['provider'] != 'windows-task-scheduler' or run['job_id'] != CONSUMER_JOB
            or type(run['v']) is not int or run['v'] != 1
            or path.stem != str(uuid.UUID(run['instance']))
            or not re.fullmatch('[0-9a-f]{40}', run['implementation_commit'])
            or any(type(count) is not int for count in counts) or not 0 < counts[0] <= counts[1] <= counts[2]
            or type(ids) is not list or any(type(run_id) is not int or run_id <= 0 for run_id in ids)
            or len(set(ids)) != len(ids) or len(ids) != run['parts']
            or not started <= finished <= datetime.now(timezone.utc) < min(deadline, finished + RETRY_GRACE)):
        return False
    ids = set(ids)
    unmatched = ids.copy()
    pending, retries = [], []
    for path in state.glob('receipt-*.json'):
        record = read_record(path)
        attempts = record['attempts']
        if not attempts or attempts[-1].get('run_id') not in ids:
            continue
        run_id = attempt_id(attempts[-1])
        unmatched.remove(run_id)  # Missing or ambiguous matches cannot justify deferring.
        part = pending_part(path, record, finished)
        if part is not None:
            first, retry = part
            pending.append(first)
            if retry is not None:
                retries.append(retry)
    now = datetime.now(timezone.utc)
    return (
        not unmatched and len(pending) == run['pending_parts'] and len(retries) == run['failed_parts']
        and deadline == min(pending) + STALLED and finished <= now < min(deadline, min(retries) + RETRY_GRACE)
    )


def defer_notification(command, worker):
    try:
        health = subprocess.run([*command, 'health'], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=5, check=False)
        if health.returncode != 1 or health.stderr or strict_json(health.stdout) != {
            'state': 'fault', 'faults': {'consumer': RECEIPT_FAILED},
        }:
            return False
        state = Path(__file__).resolve().parent.parent / 'bass-maps-audit-cases'
        return retry_in_flight(worker.parent / 'runs', state)
    except (KeyError, IndexError, TypeError, ValueError, OSError, OverflowError, RuntimeError,
            subprocess.TimeoutExpired):
        return False


def main():
    try:
        local_app_data = Path(os.environ['LOCALAPPDATA'])
        worker = local_app_data / 'BassBeerMap-MapsScheduler-v1' / 'windows_maps.py'
        if not local_app_data.is_absolute() or not worker.is_file():
            raise FileNotFoundError
        command = [sys.executable, '-I', '-S', '-B', str(worker)]
        if defer_notification(command, worker):
            return 0
        result = subprocess.run([*command, 'notify-once'], stdin=subprocess.DEVNULL, timeout=90, check=False)
    except (KeyError, OSError, subprocess.TimeoutExpired):
        print('BassBeerMap Windows scheduler monitor could not run the installed worker.', file=sys.stderr)
        return 1
    if result.returncode:
        print('BassBeerMap Windows scheduler monitor worker failed.', file=sys.stderr)
        return result.returncode if result.returncode > 0 else 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
