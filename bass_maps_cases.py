"""Bounded, typed projection of the installed read-only Maps audit."""

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile
from urllib.parse import unquote_plus, urlsplit

from bass_maps_recheck import on_demand_start
from build_place_review_queue import digest, signatures, valid_google_result_url
from directory_release import point_valid
from hermes_google_audit import AuditBlocked, baseline, read_bytes, read_json, sha256
from hermes_google_review import MAX_AGE, build_status, identity_review_signature, marker_signature, parse_utc


WORKFLOW = 'bass-maps-audit-cases.yml'
REPO = 'bristolbagpiper/BassBeerMap'
APP_ACTOR = 366681427
APP_LOGIN = 'bassbeermap-owner-replies[bot]'
PAYLOAD_VERSION = 4
RECEIPT_VERSION = 4
CASE_LIMIT = 160
MAX_PARTS = 64
INPUT_LIMIT = 48_000
DISPATCH_LIMIT = 64_000
GOOGLE_URL_LIMIT = 640
MAX_SNAPSHOT_AGE = timedelta(hours=48)
MAX_RECHECK_AGE = timedelta(days=14)
VENUE = r'v-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SHA = r'[0-9a-f]{40}'
HEX = r'[0-9a-f]{64}'
UUID = r'[0-9a-f]{32}'
KINDS = ('named-listing', 'trading-observation')
IDENTITY, PIN, AMBIGUOUS, TRADING, TEMPORARY, PERMANENT = 1, 2, 4, 8, 16, 32
TRIAGE_ONLY = 64
FLAGS = {'identity_conflict': IDENTITY, 'pin_conflict': PIN, 'ambiguous': AMBIGUOUS,
         'trading_conflict': TRADING}
CASE_FLAGS = (*range(1, 8), *(n | TRIAGE_ONLY for n in (1, 2, 3, 5, 6, 7)),
              TRADING, TRADING | TEMPORARY, TRADING | PERMANENT)
OBSERVATION_FLAGS = (IDENTITY, IDENTITY | TRIAGE_ONLY, PIN, PIN | TRIAGE_ONLY, AMBIGUOUS,
                     TRADING, TRADING | TEMPORARY, TRADING | PERMANENT)
NUMBER = r'-?\d{1,3}(?:\.\d{1,16})?'
CAMERA = rf'@{NUMBER},{NUMBER}(?:,{NUMBER}[amzythrd]){{0,8}}'
MAP_DATA = re.compile(
    rf'(?:!\d{{1,3}}(?:[mdfebiz]{NUMBER}|s(?:0x[0-9a-f]{{1,16}}:0x[0-9a-f]{{1,16}}|%2[fF]g%2[fF][a-zA-Z0-9_]{{1,32}})))+')
SLUG = re.compile(r"(?:[A-Za-z0-9_+.,~&!'=-]|%[0-9a-fA-F]{2}){1,420}")
FEATURE = re.compile(r'!1s0x[a-f0-9]{1,16}:0x([a-f0-9]{1,16})(?=!|$)', re.I)
MARKER = re.compile(r'!1s0x[a-f0-9]{1,16}:0x[a-f0-9]{1,16}!8m2!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)(?=!|$)', re.I)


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


def google_result(value):
    """Keep the observed Maps place path, with no private query, fragment or arbitrary path."""
    if not isinstance(value, str) or len(value) > 8_192 or not value.isascii() or re.search(r'[\s\\]', value):
        return 'unavailable'
    try:
        parsed = urlsplit(value)
        if not valid_google_result_url(value, require_named_place=False):
            return 'unavailable'
        if parsed.path.rstrip('/') == '/maps/search':
            return 'search'
        _, _, _, slug, *tail = parsed.path.rstrip('/').split('/')
        if not SLUG.fullmatch(slug):
            return 'unavailable'
        decoded = unquote_plus(slug, errors='strict')
        if len(decoded) > 160 or any(
                not (char.isalnum() or char in " -_.,&'’‘\u2010\u2011–—/()’°′″+!:\"")
                for char in decoded) or '/' in decoded:
            return 'unavailable'
    except (UnicodeError, ValueError):
        return 'unavailable'
    if tail and re.fullmatch(CAMERA, tail[0]):
        camera, *tail = tail
        camera = '/' + camera
    else:
        camera = ''
    if tail and not (len(tail) == 1 and tail[0].startswith('data=') and MAP_DATA.fullmatch(tail[0][5:])):
        # A stripped point/ID can turn an exact result into a different search.
        return 'unavailable'
    url = f'https://{parsed.netloc}/maps/place/{slug}{camera}' + ('/' + tail[0] if tail else '')
    return url if len(url) <= GOOGLE_URL_LIMIT else 'unavailable'


def kind(codes):
    return 'trading-observation' if codes & TRADING else 'named-listing'


def feature(url):
    if not url.startswith('https://'):
        return None
    ids = FEATURE.findall(urlsplit(url).path.partition('/data=')[2])
    return str(int(ids[0], 16)) if len(ids) == 1 and int(ids[0], 16) else None


def named_marker(url):
    if not feature(url):
        return None
    data = urlsplit(url).path.partition('/data=')[2]
    exact = MARKER.findall(data)
    if len(exact) == 1 and len(re.findall(r'!3d-?\d+(?:\.\d+)?!4d-?\d+(?:\.\d+)?', data)) == 1:
        lat, lng = map(float, exact[0])
        point = dict(lat=lat, lng=lng)
        return point if point_valid(point) else None
    return None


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
            # Keep the established case digest. Send only the audited date and
            # canonical link (or search/unavailable type), never a raw query.
            code = FLAGS[record['category']]
            signature = None
            if code == IDENTITY:
                signature = identity_review_signature(binding, record['result_url'])
            elif code in (PIN, TRADING):
                signature = marker_signature(binding, record['result_url'])
            if code == TRADING:
                business = record.get('business_status')
                code |= {'CLOSED_TEMPORARILY': TEMPORARY, 'CLOSED_PERMANENTLY': PERMANENT}.get(business, 0)
                material = trading
            else:
                if code != AMBIGUOUS and (not signature or checked - parse_utc(record['checked_at']) > MAX_AGE):
                    code |= TRIAGE_ONLY
                material = named
            material.append((code, signature, parse_utc(record['checked_at']).date().isoformat(),
                             google_result(record['result_url'])))
        for material in (named, trading):
            if material:
                codes = 0
                for code, _, _, _ in material:
                    codes |= code
                stable = sorted((code & ~TRIAGE_ONLY, signature) for code, signature, _, _ in material)
                observed = sorted([code, day, url] for code, _, day, url in material)
                case = [identifier, binding, digest([binding, stable]), codes, observed]
                cases.append(case)
    # A normal execution can retain older evidence; keep it visible but keep
    # ambiguous or stale comparisons in triage. An ambiguous newer result may
    # appear alongside an older conflict for the same venue.
    return cases


def payloads(current, status, cases):
    if current['mode'] != 'scheduled_audit':
        raise ValueError('dispatch_requires_scheduled_audit')
    header = dict(v=PAYLOAD_VERSION, audit=current['audit_id'], browser=current['browser_execution_id'],
                  source=current['source_commit'], release=current['release_id'],
                  finished=status['source_execution_finished_at'])
    # Reserve two digits for both part numbers. The ASCII wire size then grows
    # by exactly the size of each row and one separator.
    base_size = len(encode(dict(header, parts=MAX_PARTS, part=MAX_PARTS, cases=[])))
    groups, group, size = [], [], base_size
    for case in cases:
        row_size = len(encode(case)) + 1
        if len(group) == CASE_LIMIT or size + row_size > INPUT_LIMIT:
            groups.append(group)
            group, size = [], base_size
        group.append(case)
        size += row_size
    if group or not groups:
        groups.append(group)
    for index, group in enumerate(groups, 1):
        yield validate_payload(dict(header, parts=len(groups), part=index, cases=group))


def valid_observations(items, codes, finished):
    if type(items) is not list or not 1 <= len(items) <= 3:
        return False
    combined, seen = 0, set()
    for item in items:
        if type(item) is not list or len(item) != 3:
            return False
        flag, day, result = item
        if (type(flag) is not int or flag not in OBSERVATION_FLAGS or kind(flag) != kind(codes)
                or (flag & ~TRIAGE_ONLY) in seen or not matches(day, r'\d{4}-\d\d-\d\d')
                or date.fromisoformat(day) > finished or not isinstance(result, str)
                or (result == 'search' and flag != AMBIGUOUS)
                or (result not in ('search', 'unavailable') and (len(result) > GOOGLE_URL_LIMIT
                                                               or google_result(result) != result))):
            return False
        seen.add(flag & ~TRIAGE_ONLY)
        combined |= flag
    return combined == codes and items == sorted(items)


def validate_payload(value):
    fields = {'v', 'audit', 'browser', 'source', 'release', 'finished', 'parts', 'part', 'cases'}
    if (type(value) is not dict or set(value) not in (fields, fields | {'recheck'})
            or type(value['v']) is not int or value['v'] != PAYLOAD_VERSION
            or any(not matches(value[k], pattern) for k, pattern in
                   (('audit', UUID), ('browser', UUID), ('source', SHA), ('release', HEX)))
            or not matches(value['finished'], r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:\+00:00|Z)')
            or any(type(value[k]) is not int for k in ('part', 'parts'))
            or not 1 <= value['part'] <= value['parts'] <= MAX_PARTS
            or type(value['cases']) is not list or len(value['cases']) > CASE_LIMIT
            or len(encode(value)) > INPUT_LIMIT):
        raise ValueError('invalid_audit_case_envelope')
    finished = parse_utc(value['finished']).date()
    keys = set()
    for row in value['cases']:
        if (type(row) is not list or len(row) != 5 or not matches(row[0], VENUE)
                or not matches(row[1], HEX) or not matches(row[2], HEX) or type(row[3]) is not int
                or row[3] not in CASE_FLAGS or not valid_observations(row[4], row[3], finished)
                or case_key(row) in keys):
            raise ValueError('invalid_audit_case')
        keys.add(case_key(row))
    if [case_key(row) for row in value['cases']] != sorted(keys):
        raise ValueError('unsorted_audit_cases')
    if 'recheck' in value:
        check = value['recheck']
        if (value['parts'] != 1 or len(value['cases']) != 1 or kind(value['cases'][0][3]) != 'named-listing'
                or not valid_recheck(check)):
            raise ValueError('invalid_targeted_recheck')
        due, observed, completed = (parse_utc(raw) for raw in (check['due'], check['observed'], value['finished']))
        start = on_demand_start(check['on_demand'], check['token'], due, completed) if 'on_demand' in check else due
        if not start <= observed <= completed or ('on_demand' in check and check['results'] == [['not_reached', 'unavailable']]):
            raise ValueError('invalid_targeted_recheck')
    return value


RECHECK_RESULTS = {'identity_and_pin_consistent', 'identity_conflict', 'pin_conflict',
                   'trading_conflict', 'ambiguous', 'unavailable', 'not_reached'}
MAX_RECHECKS = 2


def valid_recheck_result(item):
    if type(item) is not list or len(item) != 2 or item[0] not in RECHECK_RESULTS:
        return False
    category, url = item
    if category in ('unavailable', 'not_reached'):
        return url == 'unavailable'
    return (isinstance(url, str) and ((category == 'ambiguous' and url == 'search')
                                    or url == 'unavailable' or google_result(url) == url and url != 'search'))


def valid_recheck(value):
    fields = {'issue', 'issue_id', 'token', 'due', 'observed', 'results'}
    return (type(value) is dict
            and set(value) in (fields, fields | {'on_demand'})
            and all(type(value[key]) is int and 0 < value[key] < 10**20 for key in ('issue', 'issue_id'))
            and matches(value['token'], HEX)
            and all(matches(value[key], r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:\+00:00|Z)')
                    for key in ('due', 'observed'))
            and type(value['results']) is list and 1 <= len(value['results']) <= 2
            and all(valid_recheck_result(item) for item in value['results'])
            and (len(value['results']) == 1
                 or ({item[0] for item in value['results']} == {'pin_conflict', 'trading_conflict'}
                     and value['results'][0][1] == value['results'][1][1])))


def project_live(root, *, now=None, lookup=baseline, inspect=False):
    inputs = snapshot(root, now or utc_now(), inspect=inspect)
    return inputs[0], inputs[2], project(*inputs, lookup())
