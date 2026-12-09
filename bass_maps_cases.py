"""Bounded, typed projection of the installed read-only Maps audit."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile

from build_place_review_queue import digest, signatures
from hermes_google_audit import AuditBlocked, baseline, read_bytes, read_json, sha256
from hermes_google_review import MAX_AGE, build_status, identity_review_signature, marker_signature, parse_utc


WORKFLOW = 'bass-maps-audit-cases.yml'
REPO = 'bristolbagpiper/BassBeerMap'
APP_ACTOR = 366681427
APP_LOGIN = 'bassbeermap-owner-replies[bot]'
PAYLOAD_VERSION = 2
RECEIPT_VERSION = 2
CASE_LIMIT = 160
INPUT_LIMIT = 48_000
MAX_SNAPSHOT_AGE = timedelta(hours=48)
VENUE = r'v-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SHA = r'[0-9a-f]{40}'
HEX = r'[0-9a-f]{64}'
UUID = r'[0-9a-f]{32}'
KINDS = ('named-listing', 'trading-observation')
IDENTITY, PIN, AMBIGUOUS, TRADING, TEMPORARY, PERMANENT = 1, 2, 4, 8, 16, 32
TRIAGE_ONLY = 64
FLAGS = {'identity_conflict': IDENTITY, 'pin_conflict': PIN, 'ambiguous': AMBIGUOUS,
         'trading_conflict': TRADING}


def matches(value, pattern):
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))


def utc_now():
    return datetime.now(timezone.utc)


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def load_strict(raw):
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError('duplicate_json_field')
        return result

    return json.loads(raw, object_pairs_hook=pairs)


def kind(codes):
    return 'trading-observation' if codes & TRADING else 'named-listing'


def case_key(case):
    return case[0], kind(case[3])


def snapshot(root, now, *, inspect=False):
    root = Path(root)
    if not inspect and read_json(root.parent / 'bass-google-audit-install.json') != {
            'schema_version': 1, 'mode': 'bass-google-browser-audit'}:
        raise AuditBlocked('not_installed_audit_state')
    pointer = root / 'current.json'
    raw_pointer = read_bytes(pointer)
    current = load_strict(raw_pointer)
    slot = current['slot']
    if type(slot) is not int or slot not in (0, 1):
        raise AuditBlocked('invalid_current_snapshot')
    folder = root / f'snapshot-{slot}'
    if root.resolve() != root.absolute() or folder.resolve() != folder.absolute():
        raise AuditBlocked('linked_audit_state')
    files = []
    for filename, receipt_field in (('observations.json', 'observations_sha256'),
                                    ('hermes-google-status.json', 'status_sha256')):
        path = folder / filename
        if path.is_symlink():
            raise AuditBlocked('linked_audit_artifact')
        raw = read_bytes(path)
        if sha256(raw) != current[receipt_field]:
            raise AuditBlocked('snapshot_digest_mismatch')
        files.append(load_strict(raw))
    if pointer.is_symlink() or read_bytes(pointer) != raw_pointer:
        raise AuditBlocked('snapshot_changed_during_read')
    observations, status = files
    checked = parse_utc(status['checked_at'])
    if not inspect or current['mode'] != 'adoption':
        if (current['schema_version'] != 1 or current['mode'] != 'scheduled_audit'
                or current['state'] not in ('complete', 'partial') or current['browser_state'] not in ('complete', 'blocked')
                or not matches(current['audit_id'], UUID) or not matches(current['scheduler_execution_id'], UUID)
                or not matches(current['scheduler_job_id'], r'[0-9a-f]{12}')
                or current['scheduler_job_id'] == '1353548e1bb7'
                or not matches(current['implementation_commit'], SHA)
                or not matches(current['browser_execution_id'], UUID)
                or current['browser_execution_id'] != status['run_id'] or status['provider'] != 'hermes-browser'
                or current['batch'] != status['batch'] or type(current['batch']['checked']) is not int
                or not 0 < current['batch']['checked'] <= 45):
            raise AuditBlocked('no_successful_scheduled_browser_evidence')
        finished = parse_utc(status['source_execution_finished_at'])
        started = parse_utc(current['started_at'])
        if not now - MAX_SNAPSHOT_AGE <= started <= checked <= finished <= now:
            raise AuditBlocked('stale_or_invalid_scheduled_snapshot')
    return current, observations, status


def project(current, observations, status, public):
    identity, bundle, registry = public
    if (current['release_id'] != identity['release_id']
            or current['directory_edition'] != identity['directory_edition']
            or not matches(current['source_commit'], SHA)):
        raise AuditBlocked('snapshot_release_is_no_longer_live')
    checked = parse_utc(status['checked_at'])
    evidence = {}
    with tempfile.TemporaryDirectory(prefix='bass-maps-projection-') as temporary:
        root = Path(temporary)
        for name, value in (('directory-release.json', bundle), ('venue-registry.json', registry)):
            (root / name).write_text(encode(value), encoding='utf-8')
        rebuilt = build_status(root, observations, now=checked, batch=current.get('batch'), finding_evidence=evidence)
    if current['mode'] == 'scheduled_audit':
        rebuilt.update(provider='hermes-browser', run_id=current['browser_execution_id'], run_attempt=1,
                       batch=current['batch'], run_url='', source_execution_finished_at=status['source_execution_finished_at'])
    if status != rebuilt or status['counts'] != current['counts']:
        raise AuditBlocked('full_status_disagrees_with_observations')
    rows = {row['venue_id']: row for row in bundle['rows']}
    cases = []
    for identifier, records in sorted(evidence.items()):
        binding = signatures(rows[identifier], bundle['locations'][identifier])['binding_signature']
        named, trading = [], []
        for record in records:
            # The rebuilt status has already selected current, unsuppressed,
            # release-bound evidence. Only stable, inert comparisons leave this host.
            code = FLAGS[record['category']]
            signature = None
            if code == IDENTITY:
                signature = identity_review_signature(binding, record['result_url'])
            elif code in (PIN, TRADING):
                signature = marker_signature(binding, record['result_url'])
            if code == TRADING:
                business = record.get('business_status')
                trading.append((code | {'CLOSED_TEMPORARILY': TEMPORARY,
                                        'CLOSED_PERMANENTLY': PERMANENT}.get(business, 0), signature))
            else:
                if code != AMBIGUOUS and (not signature or checked - parse_utc(record['checked_at']) > MAX_AGE):
                    code |= TRIAGE_ONLY
                named.append((code, signature))
        for material in (named, trading):
            if material:
                codes = 0
                for code, _ in material:
                    codes |= code
                stable = sorted((code & ~TRIAGE_ONLY, signature) for code, signature in material)
                case = [identifier, binding, digest([binding, stable]), codes]
                cases.append(case)
    # A normal execution can retain older evidence; keep it visible but keep
    # ambiguous or stale comparisons in triage. An ambiguous newer result may
    # appear alongside an older conflict for the same venue.
    return cases


def payloads(current, status, cases):
    if current['mode'] != 'scheduled_audit':
        raise ValueError('dispatch_requires_scheduled_audit')
    groups = [cases[i:i + CASE_LIMIT] for i in range(0, len(cases), CASE_LIMIT)] or [[]]
    for index, group in enumerate(groups, 1):
        yield validate_payload({
            'v': PAYLOAD_VERSION, 'audit': current['audit_id'], 'browser': current['browser_execution_id'],
            'source': current['source_commit'], 'release': current['release_id'],
            'finished': status['source_execution_finished_at'], 'parts': len(groups), 'part': index,
            'cases': group,
        })


def validate_payload(value):
    if (type(value) is not dict or set(value) != {
            'v', 'audit', 'browser', 'source', 'release', 'finished', 'parts', 'part', 'cases'}
            or type(value['v']) is not int or value['v'] != PAYLOAD_VERSION
            or any(not matches(value[k], pattern) for k, pattern in
                   (('audit', UUID), ('browser', UUID), ('source', SHA), ('release', HEX)))
            or not matches(value['finished'], r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:\+00:00|Z)')
            or any(type(value[k]) is not int for k in ('part', 'parts'))
            or not 1 <= value['part'] <= value['parts'] <= 32
            or type(value['cases']) is not list or len(value['cases']) > CASE_LIMIT
            or len(encode(value)) > INPUT_LIMIT):
        raise ValueError('invalid_audit_case_envelope')
    parse_utc(value['finished'])
    keys = set()
    for row in value['cases']:
        if (type(row) is not list or len(row) != 4 or not matches(row[0], VENUE)
                or not matches(row[1], HEX) or not matches(row[2], HEX) or type(row[3]) is not int
                or row[3] not in (*range(1, 8), *(n | TRIAGE_ONLY for n in (1, 2, 3, 5, 6, 7)),
                                   TRADING, TRADING | TEMPORARY, TRADING | PERMANENT)
                or case_key(row) in keys):
            raise ValueError('invalid_audit_case')
        keys.add(case_key(row))
    if [case_key(row) for row in value['cases']] != sorted(keys):
        raise ValueError('unsorted_audit_cases')
    return value


def project_live(root, *, now=None, lookup=baseline, inspect=False):
    inputs = snapshot(root, now or utc_now(), inspect=inspect)
    return inputs[0], inputs[2], project(*inputs, lookup())
