"""Offline issue delivery and reconciliation checks."""

import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote_plus
from uuid import UUID
from zipfile import ZipFile

from bass_maps_case_evidence import literal, source
from bass_maps_case_intake import API_ISSUES, ISSUES, Intake, event_payload
from bass_maps_cases import (APP_ACTOR, APP_LOGIN, CASE_LIMIT, DISPATCH_LIMIT, IDENTITY, INPUT_LIMIT, MAX_PARTS,
                             RECEIPT_VERSION, REPO, TRADING, case_key, digest, encode, google_result, named_marker,
                             parse_utc, payloads, project, sha256, signatures, snapshot, validate_payload)
from bass_maps_recheck import ON_DEMAND, REQUESTS, due_requests, on_demand_queue, outcome_file, retain_results
from bass_maps_trading_overlap import dispatch as overlap_dispatch, reconcile as settle_overlap
from build_place_review_queue import build_queue
from directory_release import build_bundle, build_ledger, fingerprint, permanent_id, venue_key
from hermes_bass_maps_cases import API, DISPATCH, RECEIPT, RUN_NAME, WORKFLOW, Actions, consume, reconcile, verify_receipt
from hermes_google_audit import MAIN_REF, PUBLIC_RELEASE, RAW_ROOT, on_demand_audit, read_json
from hermes_google_browser import _record
from hermes_google_review import build_status
from hermes_google_runner import atomic_json, execute
from install_hermes_bass_maps_cases import install
from venue_review_cases import BOT, VenueIssues


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 11, tzinfo=timezone.utc)
OWNER = {'login': 'bristolbagpiper', 'id': 85064083, 'type': 'User'}
STRANGER = {'login': 'someone', 'id': 100, 'type': 'User'}
ACTOR = {'login': APP_LOGIN, 'id': APP_ACTOR, 'type': 'Bot'}
CHARLES = 'v-5b7a8e74-1d57-5edf-a58b-f3445daf1ea1'
WAVENEY = 'v-082c00f2-cff9-55ca-ac80-fb375cbc5f78'
AMBER = 'v-a130b558-0e74-5f25-bf27-3a0ac1c18b7c'
BREWERY = 'v-a4214a8a-8fc3-5cdd-8d93-5d34d666836b'


class MemoryIssues:
    pages = VenueIssues.pages

    def __init__(self, head, *, compare=None):
        self.commit, self.issues, self.comments, self.writes, self.reads = head, {}, [], [], []
        self.compare, self.drop = compare, False

    def head(self):
        return self.commit

    def json(self, path):
        if self.compare is None:
            raise AssertionError('A comparison requires a read-only lineage provider')
        self.reads.append(path)
        return self.compare(path)

    def seed(self, number, body='', user=OWNER, state='open', title=''):
        issue = dict(number=number, id=100_000 + number, title=title, body=body, user=user, state=state,
                     html_url=f'{ISSUES}/{number}')
        self.issues[number] = issue
        return issue

    def add_comment(self, number, body, user=OWNER):
        comment_id = len(self.comments) + 1
        item = dict(id=comment_id, body=body, user=user, issue_url=f'{API_ISSUES}/{number}',
                    html_url=f'{ISSUES}/{number}#issuecomment-{comment_id}',
                    created_at='2026-12-09T10:00:00Z', updated_at='2026-12-09T10:00:00Z')
        self.comments.append(item)
        return item

    def thread_comments(self, number):
        return [item for item in self.comments if item['issue_url'] == f'{API_ISSUES}/{number}']

    def request(self, method, endpoint, payload=None):
        if method == 'GET':
            self.reads.append(endpoint)
            route, _, query = endpoint.partition('?')
            if not query:
                return copy.deepcopy(self.issues[int(route.lstrip('/'))])
            if not route:
                values = list(self.issues.values())
            else:
                values = self.comments if route == '/comments' else [
                    item for item in self.comments if item['issue_url'] == API_ISSUES + route.removesuffix('/comments')]
            page = int(query.partition('page=100&page=')[2])
            return copy.deepcopy(values[100 * (page - 1):100 * page])
        self.writes.append((method, endpoint))
        if method == 'PATCH':
            issue = self.issues[int(endpoint.lstrip('/'))]
            issue.update(payload)
            if payload.get('state') == 'closed':
                issue['closed_by'] = BOT
            return copy.deepcopy(issue)
        if method != 'POST':
            raise AssertionError('Unexpected issue mutation')
        if endpoint:
            return copy.deepcopy(self.add_comment(int(endpoint.split('/')[1]), payload['body'], BOT))
        created = self.seed(max(self.issues, default=0) + 1, payload['body'], BOT, title=payload['title'])
        if self.drop:
            self.drop = False
            raise OSError('Connection lost after accepting create')
        return copy.deepcopy(created)


def public_at(root=ROOT):
    bundle, registry = (json.loads((root / name).read_bytes()) for name in ('directory-release.json', 'venue-registry.json'))
    return (dict(source_commit='a' * 40, release_id=bundle['release_id'],
                 directory_edition=bundle['metadata']['directory_month_year']), bundle, registry)


def run(api, payload, public, *, now=NOW):
    receipt = {'cases': []}
    Intake(api, payload, public, now=now).run(receipt)
    return receipt


def build_projection(public, *, ids, now=NOW, trading_status=None):
    identity, bundle, registry = public
    rows = {row['venue_id']: row for row in bundle['rows']}
    observations = []
    for number, (identifier, category, *result) in enumerate(ids, 1):
        binding = signatures(rows[identifier], bundle['locations'][identifier])
        checked = (now - timedelta(minutes=number)).isoformat()
        url = ('https://www.google.com/maps/search?q=Review' if category == 'ambiguous' else
               'https://www.google.com/maps/place/Example/@51.5,-0.1,20z/data=!1s0x23:0x489!8m2!3d51.5!4d-0.1')
        if result:
            url = result[0]
        observations.append(dict(schema_version=1, provider='hermes-browser', venue_id=identifier, **binding,
                                 attempted_at=checked, checked_at=checked, category=category, result_url=url, source_url=''))
        if category == 'trading_conflict' and trading_status:
            observations[-1]['business_status'] = trading_status
    observations = {'schema_version': 1, 'observations': observations}
    batch = dict(selected=len(ids), attempted=len(ids), checked=len(ids),
                 ambiguous=sum(item[1] == 'ambiguous' for item in ids), unavailable=0)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name, content in (('directory-release.json', bundle), ('venue-registry.json', registry)):
            (root / name).write_bytes(encode(content).encode())
        status = build_status(root, observations, now=now, batch=batch)
    status.update(provider='hermes-browser', run_id='b' * 32, run_attempt=1, batch=batch, run_url='',
                  source_execution_finished_at=now.isoformat())
    current = dict(identity, started_at=(now - timedelta(hours=1)).isoformat(), mode='scheduled_audit',
                   schema_version=1, state='complete', browser_state='complete', scheduler_job_id='a' * 12,
                   scheduler_execution_id='c' * 32, implementation_commit='d' * 40,
                   audit_id='e' * 32, browser_execution_id='b' * 32, counts=status['counts'], batch=batch,
                   findings=['deliberately not the full findings'])
    return current, observations, status


class OverlapIssues(MemoryIssues):
    """Copy of the issue inventory with GitHub's issue/comment readback fields."""

    def __init__(self, head):
        super().__init__(head)
        self.drop_comment = False
        self.extra_after_comment = False
        self.edited_issue = False
        self.mutations = []

    def seed(self, *args, **kwargs):
        issue = super().seed(*args, **kwargs)
        issue.update(comments=0, locked=False, labels=[], state_reason=None, closed_at=None, closed_by=None,
                     created_at='2026-12-09T11:01:00Z', updated_at='2026-12-09T11:01:00Z')
        return issue

    def add_comment(self, number, body, user=OWNER):
        item = super().add_comment(number, body, user)
        stamp = f'2026-12-09T11:{item["id"] + 1:02d}:00Z'
        item.update(created_at=stamp, updated_at=stamp)
        self.issues[number].update(comments=len(self.thread_comments(number)), updated_at=stamp)
        return item

    def request(self, method, endpoint, payload=None):
        if method != 'GET':
            self.mutations.append((method, endpoint, copy.deepcopy(payload)))
        result = super().request(method, endpoint, payload)
        if method == 'POST' and '/comments' in endpoint:
            if self.drop_comment:
                raise OSError('Connection lost after accepting the settlement comment')
            if self.extra_after_comment:
                self.add_comment(int(endpoint.split('/')[1]), 'New reply')
        if method == 'PATCH':
            stamp = '2026-12-09T11:10:00Z'
            issue = self.issues[int(endpoint.lstrip('/'))]
            issue.update(closed_at=stamp, updated_at=stamp)
            return copy.deepcopy(issue)
        return result

    def unedited(self, comment):
        return comment['created_at'] == comment['updated_at']

    def unedited_issue(self, issue):
        return not self.edited_issue


class TradingOverlapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.head = 'a' * 40
        listing = dict(country='England', area='Example County', pub_name='Alder Bridge', place_name='West Lark',
                       postcode='BS9 9ZZ', pg='Perm', last='2026 Q3', dispense='H', notes='')
        key = venue_key(listing)
        cls.venue = permanent_id(key)
        cls.cid = 7000000123467
        cls.lat, lng = 51.49, -2.60
        point = dict(lat=cls.lat, lng=lng)
        name = 'Alder Bridge Inn'
        google = dict(pub_name=listing['pub_name'], place_name=listing['place_name'], postcode=listing['postcode'],
                      matched_name=name, maps_url=f'https://www.google.com/maps?cid={cls.cid}')
        pin = dict(point, source='camra-primary', evidence=[dict(
            source='camra', url='https://camra.org.uk/pubs/99999998', checked_at='2026-11-16',
            reference_coordinate=point, reference_postcode=listing['postcode'], reference_address='12 Alder Lane')])
        entry = dict(listing=listing, current_key=key, aliases=[key], google_listing=google, verified_pin=pin)
        registry = {'venues': {cls.venue: entry}}
        rows = [dict(listing, venue_id=cls.venue)]
        notice = dict(venue_id=cls.venue, source='Operator statement', source_url='https://example.invalid/alder-bridge',
                      published_at='2026-11-26', text='The operator says the Alder Bridge stopped trading as a pub on '
                                                      '20 September 2026.')
        metadata = dict(directory_month_year='December 2026')
        bundle = build_bundle(rows, metadata, {listing['postcode']: point}, build_ledger(rows, registry),
                              notices=dict(schema_version=1, notices=[notice], manual_hides=[]), registry=registry)
        identity = dict(source_commit=cls.head, release_id=bundle['release_id'],
                        directory_edition=metadata['directory_month_year'])
        cls.public = (identity, bundle, registry)
        cls.url = (f'https://www.google.com/maps/place/{quote_plus(name)}/@{cls.lat},{lng},20z/'
                   f'data=!1s0x123:0x{cls.cid:x}!8m2!3d{cls.lat}!4d{lng}')
        cls.payload = cls.package('CLOSED_TEMPORARILY')
        # Create the original issue and separate anchor through the real intake
        # renderer. An undated notice adds no lines to the audit issue body.
        cls.inventory = OverlapIssues(cls.head)
        result = run(cls.inventory, cls.payload, (identity, dict(bundle, trading_notices={}), registry))
        cls.number = result['cases'][0]['issue']
        cls.inventory.writes.clear()
        cls.inventory.mutations.clear()

    @classmethod
    def package(cls, status, more=(), url=None):
        snapshot, observations, report = build_projection(
            cls.public, ids=[(cls.venue, 'trading_conflict', url or cls.url), *more], trading_status=status)
        return next(payloads(snapshot, report, project(snapshot, observations, report, cls.public)))

    def setUp(self):
        self.api = copy.deepcopy(self.inventory)
        identity, bundle, registry = self.public
        self.assets = {MAIN_REF: {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': self.head}},
                       PUBLIC_RELEASE: bundle, f'{RAW_ROOT}/{self.head}/directory-release.json': bundle,
                       f'{RAW_ROOT}/{self.head}/venue-registry.json': registry}

    def settlement(self, token=None):
        return settle_overlap(self.api, self.assets.__getitem__, self.head, self.number, token)

    def test_covered_audit_uses_installed_receipt_without_writing(self):
        api = OverlapIssues(self.head)
        result = run(api, self.payload, self.public)
        item, = result['cases']
        self.assertEqual((item['disposition'], item['issue'], item['reason']),
                         ('separate_trading_review', None, 'published_operator_cessation'))
        receipt = dict(result, v=RECEIPT_VERSION, run_id=1, correlation='1' * 32,
                       audit=self.payload['audit'], browser=self.payload['browser'], part=self.payload['part'],
                       payload_sha256=digest(self.payload))
        self.assertEqual(verify_receipt(receipt, self.payload, 1, '1' * 32), receipt)
        self.assertEqual(api.writes, [])

    def test_other_audit_evidence_still_creates_case(self):
        for payload in (
            self.package('CLOSED_PERMANENTLY'),
            self.package('CLOSED_TEMPORARILY', url=self.url.replace(f':0x{self.cid:x}!', f':0x{self.cid + 1:x}!')),
            self.package('CLOSED_TEMPORARILY', url=self.url.replace(f'!3d{self.lat}!', f'!3d{self.lat + 0.001:.5f}!')),
            dict(self.payload, part=2, parts=2),
        ):
            with self.subTest(payload=payload):
                result = run(OverlapIssues(self.head), validate_payload(payload), self.public)
                self.assertEqual(result['cases'][0]['disposition'], 'created')
        both = copy.deepcopy(self.payload)
        named = copy.deepcopy(both['cases'][0])
        named[3:] = [IDENTITY, [[IDENTITY, named[4][0][1], self.url]]]
        both['cases'].insert(0, named)
        result = run(OverlapIssues(self.head), validate_payload(both), self.public)
        self.assertEqual(result['cases'][1]['disposition'], 'created')

    def test_preview_close_and_idempotent_readback(self):
        result, token = self.settlement()
        self.assertEqual(result, 'preview')
        self.assertEqual(self.api.writes, [])
        self.assertEqual(self.settlement(token), ('closed', token))
        self.assertEqual(self.settlement(token), ('already-closed', token))
        self.assertEqual(self.api.writes, [('POST', f'/{self.number}/comments'), ('PATCH', f'/{self.number}')])
        self.assertEqual(self.api.mutations[1][2], {'state': 'closed', 'state_reason': 'completed'})
        original = self.inventory.issues[self.number]
        self.assertEqual(self.api.issues[self.number]['body'], original['body'])
        self.assertEqual(self.api.issues[self.number]['title'], original['title'])
        self.assertEqual(self.api.issues[self.number]['labels'], original['labels'])

    def test_promoted_code_uses_original_main_revision_and_live_release(self):
        prior_head, bundle, registry = self.head, *self.public[1:]
        live_head = 'b' * 40
        self.api.commit = live_head
        self.assets[MAIN_REF]['object']['sha'] = live_head
        self.assets[f'{RAW_ROOT}/{live_head}/directory-release.json'] = bundle
        self.assets[f'{RAW_ROOT}/{live_head}/venue-registry.json'] = registry
        self.api.compare = lambda path: {'status': 'ahead', 'merge_base_commit': {'sha': prior_head}}
        result, token = settle_overlap(self.api, self.assets.__getitem__, live_head, self.number)
        self.assertEqual(result, 'preview')
        self.assertIn(f'/compare/{prior_head}...{live_head}', self.api.reads)
        self.assertEqual(settle_overlap(self.api, self.assets.__getitem__, live_head, self.number, token),
                         ('closed', token))

    def test_lost_comment_response_recovers_without_duplicate(self):
        _, token = self.settlement()
        self.api.drop_comment = True
        with self.assertRaises(OSError):
            self.settlement(token)
        self.api.drop_comment = False
        self.assertEqual(self.settlement(token), ('closed', token))
        self.assertEqual([method for method, _ in self.api.writes], ['POST', 'PATCH'])

    def test_reply_arrives_after_receipt_and_blocks_closure(self):
        _, token = self.settlement()
        self.api.extra_after_comment = True
        with self.assertRaises(ValueError):
            self.settlement(token)
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.assertEqual([method for method, _ in self.api.writes], ['POST'])

    def test_negative_inventory_changes_make_no_writes(self):
        _, token = self.settlement()
        for change in ('fingerprint', 'head', 'reply', 'body', 'anchor', 'edited', 'new-activity', 'competing'):
            with self.subTest(change=change):
                self.api = copy.deepcopy(self.inventory)
                issue = self.api.issues[self.number]
                anchor = self.api.comments[0]
                expected = token
                if change == 'fingerprint':
                    expected = '0' * 64
                elif change == 'head':
                    self.api.commit = 'b' * 40
                elif change == 'reply':
                    self.api.add_comment(self.number, 'Any reply')
                elif change == 'body':
                    issue['body'] = issue['body'].replace('temporarily closed', 'permanently closed')
                elif change == 'anchor':
                    anchor['body'] = anchor['body'].replace(f':{issue["id"]}:', ':42:')
                elif change == 'edited':
                    self.api.edited_issue = True
                elif change == 'new-activity':
                    issue['updated_at'] = '2026-12-09T11:09:00Z'
                else:
                    marker = f'<!-- bass-maps-audit-case:{self.venue}:trading-observation -->'
                    self.api.seed(999, marker, BOT)
                with self.assertRaises(ValueError):
                    self.settlement(expected)
                self.assertEqual(self.api.writes, [])

    def test_live_review_date_or_incompatible_notice_holds(self):
        identity, bundle, registry = self.public
        for update in ({'review_by': '2027-01-01'}, {'text': 'The premises reopened.'}):
            with self.subTest(update=update):
                notices = dict(bundle['trading_notices'])
                notices[self.venue] = dict(notices[self.venue], **update)
                new_bundle = {**bundle, 'trading_notices': notices}
                del new_bundle['release_id']
                new_bundle['release_id'] = fingerprint(new_bundle)
                self.assets[PUBLIC_RELEASE] = new_bundle
                self.assets[f'{RAW_ROOT}/{self.head}/directory-release.json'] = new_bundle
                with self.assertRaises(ValueError):
                    self.settlement()
                self.assertEqual(self.api.writes, [])

    def test_dispatch_requires_owner_protected_main_and_isolated_inputs(self):
        env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ATTEMPT='1', GITHUB_REPOSITORY=REPO,
                   GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
                   GITHUB_ACTOR_ID=str(OWNER['id']), GITHUB_SHA=self.head)
        event = dict(ref='main', sender=OWNER, repository=dict(full_name=REPO, default_branch='main', owner=OWNER),
                     inputs=dict(maps_issue=str(self.number), maps_overlap='preview'))
        self.assertEqual(overlap_dispatch(env, event), (self.number, None))
        with self.assertRaises(ValueError):
            overlap_dispatch(dict(env, GITHUB_REF_PROTECTED='false'), event)
        with self.assertRaises(ValueError):
            overlap_dispatch(env, dict(event, sender=STRANGER))
        with self.assertRaises(ValueError):
            overlap_dispatch(env, dict(event, inputs=dict(event['inputs'], maps_reply_comment='1')))


class CaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = public_at()
        cls.by_id = {row['venue_id']: row for row in cls.public[1]['rows']}
        cls.fresh = next(identifier for identifier in sorted(cls.by_id)
                         if not any(cls.public[2]['venues'][identifier].get(key) for key in
                                     ('location_approvals', 'identity_reviews', 'google_identity_review')))

    def package(self, ids, *, public=None):
        public = self.public if public is None else public
        current, observations, status = build_projection(public, ids=ids)
        cases = project(current, observations, status, public)
        return next(payloads(current, status, cases))

    def test_digest_verified_full_snapshot_and_stale_guard(self):
        ids = [(venue, 'ambiguous') for venue in sorted(self.by_id)[:10]]
        current, observations, status = build_projection(self.public, ids=ids)
        with tempfile.TemporaryDirectory() as temporary:
            install = Path(temporary)
            (install / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            root = install / 'state'
            folder = root / 'snapshot-0'
            folder.mkdir(parents=True)
            for name, data, key in (('observations.json', observations, 'observations_sha256'),
                                    ('hermes-google-status.json', status, 'status_sha256')):
                raw = encode(data).encode()
                (folder / name).write_bytes(raw)
                current[key] = sha256(raw)
            (root / 'current.json').write_text(encode(dict(current, slot=0)), encoding='ascii')
            inputs = snapshot(root, NOW)
            self.assertEqual(len(project(*inputs, self.public)), 10)
            with self.assertRaisesRegex(ValueError, 'stale'):
                snapshot(root, NOW + timedelta(days=3))
            (folder / 'observations.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'digest'):
                snapshot(root, NOW)
            spoofed_status = dict(status, findings=status['findings'][:5])
            with self.assertRaisesRegex(ValueError, 'full_status'):
                project(current, observations, spoofed_status, self.public)

    def test_create_repeat_preserve_and_changed_closed(self):
        payload = self.package([(self.fresh, 'identity_conflict')])
        self.assertEqual(payload['cases'][0][3], IDENTITY)
        api = MemoryIssues('a' * 40)
        for number in range(100, 201):
            api.seed(number, f'<!-- bass-maps-audit-case:{self.fresh}:named-listing -->', STRANGER)
        first = run(api, payload, self.public)
        number = first['cases'][0]['issue']
        self.assertEqual(first['cases'][0]['disposition'], 'created')
        self.assertEqual(first['cases'][0]['issue_id'], api.issues[number]['id'])
        self.assertEqual(first['cases'][0]['followup']['status'], 'scheduled')
        self.assertTrue(any('page=2' in read for read in api.reads))
        writes = api.writes[:]
        # Bot-owned evidence in its own comment survives arbitrary body edits.
        api.issues[number]['body'] = 'Human-edited case body'
        self.assertEqual(run(api, payload, self.public)['cases'][0]['disposition'], 'reused')
        another_audit = dict(payload, audit='f' * 32)
        repeat = run(api, another_audit, self.public)['cases'][0]
        self.assertEqual((repeat['disposition'], repeat['issue_id']), ('reused', first['cases'][0]['issue_id']))
        self.assertEqual(api.writes, writes)
        api.add_comment(number, 'Keep the existing pin. Human decision remains on the issue.')
        api.issues[number]['state'] = 'closed'
        self.assertEqual(run(api, payload, self.public)['cases'][0]['disposition'], 'closed_identical')
        changed = self.package([(self.fresh, 'pin_conflict')])
        self.assertEqual(run(api, changed, self.public)['cases'][0]['disposition'], 'changed_closed_for_review')
        self.assertEqual(run(api, changed, self.public)['cases'][0]['disposition'], 'closed_identical')
        self.assertEqual(api.issues[number]['state'], 'closed')
        self.assertEqual(api.issues[number]['body'], 'Human-edited case body')

    def test_empty_repo_creates_named_case_and_routes_charles_separately(self):
        identity, bundle, registry = self.public
        for review_by in ('2026-12-10', '2026-12-23'):
            with self.subTest(review_by=review_by):
                notice = dict(venue_id=CHARLES, text='Temporary closure fixture', source='Test source',
                              published_at='2026-12-01', review_by=review_by)
                fixture = dict(bundle, trading_notices={CHARLES: notice})
                del fixture['release_id']
                release_id = sha256(encode(fixture).encode('ascii'))
                public = (dict(identity, release_id=release_id), dict(fixture, release_id=release_id), registry)
                payload = self.package([(self.fresh, 'ambiguous'), (CHARLES, 'trading_conflict')], public=public)
                api = MemoryIssues('a' * 40)
                receipt = run(api, payload, public)
                result = {case['venue_id']: case for case in receipt['cases']}
                self.assertEqual(result[self.fresh]['disposition'], 'created')
                self.assertEqual(result[CHARLES]['kind'], 'trading-observation')
                self.assertEqual(result[CHARLES]['disposition'], 'separate_trading_review')
                self.assertEqual(result[CHARLES]['review_by'], review_by)
                self.assertIsNone(result[CHARLES]['issue'])
                self.assertEqual(len(api.issues), 1)
                self.assertEqual(len(api.writes), 3)
                again = {case['venue_id']: case for case in run(api, payload, public)['cases']}
                self.assertEqual(again[self.fresh]['disposition'], 'reused')
                self.assertEqual(again[CHARLES], result[CHARLES])
                self.assertEqual(len(api.writes), 3)

    def test_fresh_ticket_evidence_from_named_and_search_results(self):
        waveney_url = ('https://www.google.com/maps/place/The+Waveney%2C+132-134+Bridge+Road/'
                       '@52.4732,1.7099,17z/data=!4m6!3m5!1s0x1:0x2!8m2!3d52.4732!4d1.7099'
                       '!16s%2Fg%2F10a2?entry=ttu&g_ep=private#unrelated')
        brewery_url = ('https://www.google.com/maps/place/1852+Bar+%26+Grill/@52.5818,-1.1222,17z/'
                       'data=!1s0x1:0x2!3d52.5818!4d-1.1222?tracking=private')
        payload = self.package([(WAVENEY, 'ambiguous', waveney_url),
                                (AMBER, 'ambiguous', 'https://www.google.com/maps/search?q=private&source=private'),
                                (BREWERY, 'identity_conflict', brewery_url)])
        api = MemoryIssues('a' * 40)
        rows = run(api, payload, self.public)
        cases = {row['venue_id']: api.issues[row['issue']] for row in rows['cases']}
        waveney, amber, brewery = (cases[identifier] for identifier in (WAVENEY, AMBER, BREWERY))
        self.assertEqual(waveney['title'], 'Waveney — directory postcode NR32 3LN, CAMRA reference NR33 9JT')
        self.assertIn(waveney_url.split('?')[0], waveney['body'])
        self.assertIn('132&#45;134 Bridge Road', waveney['body'])
        self.assertIn('https://camra.org.uk/pubs/133832', waveney['body'])
        self.assertIn('https://www.openstreetmap.org/way/370408670', waveney['body'])
        self.assertIn('2026&#45;10&#45;19', waveney['body'])
        self.assertIn('Owner visually confirmed', waveney['body'])
        self.assertEqual(amber['title'], 'Amber Hotel — Maps search did not establish a unique business')
        self.assertIn('Only a Maps search URL was retained.', amber['body'])
        self.assertIn('The Amber', amber['body'])
        self.assertNotIn('Observed Maps candidate', amber['body'])
        self.assertEqual(brewery['title'], '1852 Brewery Co — Maps URL label “1852 Bar & Grill”')
        self.assertIn(brewery_url.split('?')[0], brewery['body'])
        self.assertIn('2 Station Road, LE18 2DH', brewery['body'])
        self.assertIn('https://camra.org.uk/pubs/174102', brewery['body'])
        self.assertIn('Accepted Maps link in the release', brewery['body'])
        self.assertIn('no separate panel address or postcode', brewery['body'])
        self.assertNotRegex(brewery['body'], r'\b(?:relocated|permanently closed|postcode mismatch)\b')
        for issue in cases.values():
            self.assertIn('The owner decision will appear below on this issue', issue['body'])
            self.assertNotIn('private', issue['body'])
            self.assertIn('2026&#45;12&#45;09 UTC', issue['body'])
            self.assertIn('https://bassbeermap.com/directory-release.json', issue['body'])

    def test_only_typed_links_and_inert_content(self):
        valid = 'https://www.google.com/maps/place/A+Pub/@51.5,-0.1,20z/data=!1s0x23:0x489!3d51.5!4d-0.1'
        self.assertEqual(google_result(valid + '?notify=@user#secret'), valid)
        self.assertEqual(google_result('https://www.google.com/maps/search/?q=private'), 'search')
        for value in ('http://www.google.com/maps/place/Pub', 'https://www.google.com.evil/maps/place/Pub',
                      'https://www.google.com@evil.test/maps/place/Pub', 'https://www.google.com/maps/place/%3Cx%3E',
                      'https://www.google.com/maps/place/Pub%2F..', 'https://www.google.com/maps/place/Pub/%2E%2E',
                      'https://www.google.com/maps/place/Pub/data=!16sunrelated',
                      'https://www.google.com/maps/place/Pub/data=!1s0x1:0x2/extra'):
            self.assertEqual(google_result(value), 'unavailable')
        self.assertIsNone(source('https://example.org/pub?secret=value'))
        self.assertIsNone(source('https://camra.org.uk/outside-allowed-path'))
        self.assertEqual(source('https://camra.org.uk/pubs/133832?secret=value#private'),
                         ('CAMRA', 'https://camra.org.uk/pubs/133832'))
        text = literal('[link](javascript:alert(1))\n<!--fake--> @someone #123 https://evil.test **bold**')
        for raw in ('[link]', '<!--', '@someone', '#123', 'https://', '**', '\n'):
            self.assertNotIn(raw, text)
        payload = self.package([(self.fresh, 'identity_conflict', valid)])
        for value in (valid + '?q=private', 'https://evil.test/maps/place/Pub', 'search'):
            spoof = copy.deepcopy(payload)
            spoof['cases'][0][4][0][2] = value
            with self.assertRaisesRegex(ValueError, 'invalid_audit_case'):
                validate_payload(spoof)

    def test_dense_projection_chunks_under_input_and_dispatch_bounds(self):
        current, _, status = build_projection(self.public, ids=[(self.fresh, 'ambiguous')])
        slug = '%C3%A9' * 67
        named = ('https://www.google.com/maps/place/' + slug + '/@51.5,-0.1,20z/'
                 'data=!1s0x23:0x489!3d51.5!4d-0.1')
        cases = [[f'v-{UUID(int=index)}', 'a' * 64, 'b' * 64, 7,
                  [[flag, '2026-12-09', named] for flag in (1, 2, 4)]] for index in range(1, 1090)]
        batches = list(payloads(current, status, cases))
        self.assertGreater(len(batches), len(cases) // CASE_LIMIT)
        self.assertLessEqual(len(batches), MAX_PARTS)
        self.assertEqual([case for batch in batches for case in batch['cases']], cases)
        for batch in batches:
            self.assertLessEqual(len(encode(batch).encode('ascii')), INPUT_LIMIT)
            wrapper = dict(ref='main', inputs=dict(audit_cases=encode(batch), correlation='a' * 32))
            self.assertLessEqual(len(encode(wrapper).encode('ascii')), DISPATCH_LIMIT)

    def test_case_with_conflicting_immutable_record_is_held(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        api = MemoryIssues('a' * 40)
        result = run(api, payload, self.public)['cases'][0]
        number = result['issue']
        api.issues[number]['id'] += 1
        writes = api.writes[:]
        held = run(api, payload, self.public)['cases'][0]
        self.assertEqual((held['disposition'], held['issues']), ('case_identity_conflict', [number]))
        self.assertEqual(api.writes, writes)

    def test_changed_evidence_keeps_open_owner_decision(self):
        api = MemoryIssues('a' * 40)
        first = run(api, self.package([(self.fresh, 'ambiguous')]), self.public)['cases'][0]
        issue = api.issues[first['issue']]
        issue['body'] = 'Edited by the owner'
        reply = api.add_comment(first['issue'], 'Keep the existing pin.')
        later = run(api, self.package([(self.fresh, 'identity_conflict')]), self.public)['cases'][0]
        self.assertEqual((later['disposition'], later['issue_id']), ('changed', first['issue_id']))
        self.assertEqual(later['followup']['status'], 'scheduled')
        self.assertEqual(issue['body'], 'Edited by the owner')
        self.assertEqual(reply['body'], 'Keep the existing pin.')
        self.assertEqual(issue['state'], 'open')

    def test_acceptance_replays_empty_repository_with_verified_comparison(self):
        from tests.accept_bass_maps_cases import live_comparison, replay

        current, observations, status = build_projection(self.public, ids=[(self.fresh, 'identity_conflict')])
        cases = project(current, observations, status, self.public)
        source, head = current['source_commit'], 'd' * 40
        public = (dict(self.public[0], source_commit=head), *self.public[1:])
        calls = []

        def github_get(url):
            calls.append(url)
            return {'status': 'ahead', 'merge_base_commit': {'sha': source}}

        evidence = replay(current, status, cases, public, live_comparison(head, lookup=github_get))
        self.assertEqual(calls, [f'https://api.github.com/repos/{REPO}/compare/{source}...{head}'] * 3)
        self.assertEqual(evidence['mock_issues_created'], 1)
        self.assertNotEqual(evidence['mock_new_audit_id'], current['audit_id'])
        false_history = lambda _: {'status': 'diverged', 'merge_base_commit': {'sha': 'c' * 40}}
        with self.assertRaisesRegex(ValueError, 'audit_source_is_not_on_main'):
            replay(current, status, cases, public, live_comparison(head, lookup=false_history))

    def test_reconcile_lost_issue_create(self):
        payload = self.package([(self.fresh, 'identity_conflict')])
        api = MemoryIssues('a' * 40)
        api.drop = True
        self.assertEqual(run(api, payload, self.public)['state'], 'partial')
        recovered = run(api, payload, self.public)['cases'][0]
        self.assertEqual((recovered['disposition'], recovered['followup']['status']), ('recovered', 'scheduled'))
        writes = list(api.writes)
        repeated = run(api, payload, self.public)['cases'][0]
        self.assertEqual(repeated['followup'], recovered['followup'])
        self.assertEqual(api.writes, writes)
        self.assertEqual(len(api.issues), 1)

    def test_saved_point_and_cid_candidate_do_not_settle_independent_fields(self):
        api = MemoryIssues('a' * 40)
        waveney = self.package([(WAVENEY, 'ambiguous')])
        first = run(api, waveney, self.public)['cases'][0]
        fields = first['followup']['fields']
        self.assertEqual(fields['maps_point'], 'approved_saved_point')
        self.assertEqual(fields['postal_directions'], 'independent_postal_evidence_needed')
        self.assertEqual(fields['maps_link'], 'no_verified_public_link')
        self.assertIsNone(named_marker('https://www.google.com/maps/place/1852/@52.5,-1.1,20z'))

        cid = self.public[1]['locations'][BREWERY]['google_listing']['maps_url'].split('=')[-1]
        target = ('https://www.google.com/maps/place/1852+Bar+%26+Grill/@53,-2,17z/'
                  f'data=!1s0x487766e565a5b7cb:{hex(int(cid))}!8m2!3d52.5817592!4d-1.1222952')
        confirmed = self.package([(BREWERY, 'identity_conflict', target)])
        self.assertEqual(named_marker(target), {'lat': 52.5817592, 'lng': -1.1222952})
        result = run(api, confirmed, self.public)['cases'][0]
        issue = result['issue']
        self.assertEqual(api.issues[issue]['state'], 'open')
        self.assertEqual(result['followup']['status'], 'scheduled')
        self.assertEqual(result['followup']['fields']['maps_link'], 'candidate_matches_saved_cid')
        writes = list(api.writes)
        self.assertEqual(run(api, confirmed, self.public)['cases'][0]['disposition'], 'reused')
        self.assertEqual(api.writes, writes)

    def test_two_targeted_events_reconciled_with_the_same_completed_audit(self):
        current, status_observations, status = build_projection(self.public, ids=[(WAVENEY, 'ambiguous')])
        cases = project(current, status_observations, status, self.public)
        lookup = lambda *args, **kwargs: (current, status, cases)
        api = MemoryIssues('a' * 40)
        public = self.public
        dispatched, receipts = [], {}
        clock = NOW

        class Remote:
            def dispatch(self, data, correlation):
                number = len(dispatched) + 100
                dispatched.append(data)
                receipt = run(api, data, public, now=clock)
                receipts[number] = dict(receipt, v=RECEIPT_VERSION, run_id=number, correlation=correlation,
                                        audit=data['audit'], browser=data['browser'], part=data['part'],
                                        payload_sha256=digest(data))
                return number

            def run(self, number):
                return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main',
                            event='workflow_dispatch', run_attempt=1, repository={'full_name': REPO}, actor=ACTOR,
                            display_title=RUN_NAME + receipts[number]['correlation'], status='completed',
                            conclusion='success')

            def artifact(self, number):
                return receipts[number]

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            consume(state, state, Remote, now=clock, lookup=lookup)
            consume(state, state, Remote, now=clock, lookup=lookup)
            first = read_json(state / REQUESTS)[0]
            due = parse_utc(first['due'])
            self.assertEqual(due_requests(state, public[1], due - timedelta(seconds=1), read_json), [])
            self.assertEqual(due_requests(state, public[1], due, read_json), [first])
            for ordinal, category in enumerate(('not_reached', 'unavailable', 'ambiguous', 'ambiguous'), 1):
                request = read_json(state / REQUESTS)[0]
                self.assertEqual(request['attempt'], 2 if ordinal == 4 else 1)
                clock = parse_utc(request['due']) + timedelta(days=2 if ordinal == 1 else 0, hours=2)
                selected = due_requests(state, public[1], clock, read_json)
                self.assertEqual(selected, [request])
                venue = next(row for row in public[1]['rows'] if row['venue_id'] == WAVENEY)
                row = dict(venue_id=WAVENEY, **signatures(venue, public[1]['locations'][WAVENEY]))
                stamp = clock.isoformat()
                search = 'https://www.google.com/maps/search?q=Review'
                browser_rows = ([] if category == 'not_reached' else
                                [_record(row, category, stamp, stamp if category != 'unavailable' else None,
                                         search, search)])
                retain_results(state, selected, browser_rows, dict(audit_id=current['audit_id'],
                               browser_execution_id=str(ordinal) * 32, source_commit=current['source_commit'],
                               release_id=current['release_id']), clock.isoformat())
                self.assertTrue(outcome_file(state, request['token']).is_file())
                self.assertEqual(due_requests(state, public[1], clock, read_json), [])
                consume(state, state, Remote, now=clock, lookup=lookup, discrepancies_only=True)
                result = consume(state, state, Remote, now=clock, lookup=lookup, discrepancies_only=True)
                state_row = receipts[99 + len(dispatched)]['cases'][0]['followup']
                self.assertEqual(state_row['attempts'], max(ordinal - 2, 0))
                self.assertEqual(state_row['visits'], max(ordinal - 2, 0))
                self.assertEqual(state_row['result']['observations'][0][0], category)
            self.assertEqual(len(dispatched), 5)
            self.assertEqual(len({payload['audit'] for payload in dispatched}), 1)
            self.assertEqual(result['targeted_checks'], [])
            self.assertEqual(state_row['status'], 'publisher_review')
            self.assertEqual(api.issues[1]['state'], 'open')
            writes = list(api.writes)
            consume(state, state, Remote, now=clock, lookup=lookup, discrepancies_only=True)
            self.assertEqual(api.writes, writes)

    def test_on_demand_audit_and_intake_apply_ten_original_future_requests_once(self):
        public = self.public
        identity, bundle, registry = public
        queue = build_queue(bundle, registry, {})
        venues = [item['venue_id'] for item in queue[:10]]
        by_venue = {item['venue_id']: item for item in queue}
        current, observations, status = build_projection(public, ids=[(item, 'ambiguous') for item in venues])
        cases = project(current, observations, status, public)
        lookup = lambda *a, **k: (current, status, cases)
        api = MemoryIssues(identity['source_commit'])
        dispatched, receipts = [], {}

        class Remote:
            def dispatch(self, data, correlation):
                number = 100 + len(dispatched)
                env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY=REPO, GITHUB_REF='refs/heads/main',
                           GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(APP_ACTOR))
                event = dict(sender=ACTOR, repository=dict(full_name=REPO, default_branch='main', owner=OWNER),
                             ref='main', inputs={'audit_cases': encode(data), 'correlation': correlation})
                receipt = run(api, event_payload(env, event, NOW)[0], public, now=NOW)
                dispatched.append(data)
                receipts[number] = dict(receipt, v=RECEIPT_VERSION, run_id=number, correlation=correlation,
                                        audit=data['audit'], browser=data['browser'], part=data['part'],
                                        payload_sha256=digest(data))
                return number

            def run(self, number):
                return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main',
                            event='workflow_dispatch', run_attempt=1, repository={'full_name': REPO}, actor=ACTOR,
                            display_title=RUN_NAME + receipts[number]['correlation'], status='completed',
                            conclusion='success')

            def artifact(self, number):
                return receipts[number]

        def public_get(url):
            if url == MAIN_REF:
                return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': identity['source_commit']}}
            if url == PUBLIC_RELEASE or url.endswith('/directory-release.json'):
                return bundle
            self.assertTrue(url.endswith('/venue-registry.json'))
            return registry

        browser_calls = []
        observed = (NOW - timedelta(seconds=1)).isoformat()

        def browser(root, path, limit, venue_ids, priority_ids):
            self.assertEqual(read_json(path)['observations'], [])
            self.assertEqual((limit, venue_ids, set(priority_ids)), (10, (), set(venues)))
            browser_calls.append(priority_ids)
            rows = [_record(by_venue[venue], 'unavailable', observed, None, '', by_venue[venue]['google_named_search_url'])
                    for venue in priority_ids]
            atomic_json(path, {'schema_version': 1, 'observations': rows})
            return dict(selected=10, attempted=10, unavailable=10, stopped=False)

        revision = 'd' * 40

        def runner(work, **options):
            import hermes_google_runner

            read = hermes_google_runner.read_json
            with (patch.object(hermes_google_runner, 'now', side_effect=[(NOW - timedelta(seconds=2)).isoformat(),
                                                                       NOW.isoformat()]),
                  patch.object(hermes_google_runner, 'read_json', side_effect=lambda path, *args:
                               {'commit': revision} if path.name == 'implementation.json' else read(path, *args)),
                  patch.object(hermes_google_runner, 'build_status',
                               side_effect=lambda root, rows, **kwargs: build_status(root, rows, now=NOW, **kwargs))):
                return execute(work, browser_run=browser, **options)

        with tempfile.TemporaryDirectory() as temporary, patch.dict('os.environ'):
            audit_state, state = (Path(temporary) / name for name in ('audit', 'cases'))
            audit_state.mkdir()
            state.mkdir()
            for _ in range(2):
                consume(audit_state, state, Remote, now=NOW, lookup=lookup)
            self.assertEqual(len(dispatched), 1)
            ordinary_receipt = next(state.glob('receipt-*.json'))
            ordinary_bytes = ordinary_receipt.read_bytes()
            issues = {number: issue['id'] for number, issue in api.issues.items()}
            authorization, tokens, requests = on_demand_queue(audit_state, read_json)
            self.assertEqual(len(requests), 10)
            self.assertEqual(due_requests(audit_state, bundle, NOW, read_json), [])
            state_files = ('current.json', 'last-run.json', 'scheduled.json')
            for name in state_files:
                (audit_state / name).write_text(name, encoding='utf-8')

            issue = requests[0]['issue']
            fake_proof = dict(audit_id='a' * 32, browser_execution_id='b' * 32, **identity)
            retain_results(audit_state, requests[:1], [], fake_proof, NOW.isoformat())
            early = consume(audit_state, state, Remote, now=NOW, lookup=lookup)
            self.assertIn(issue, [gap['issue'] for gap in early['needs_attention'] if 'issue' in gap])
            self.assertEqual(len(dispatched), 1)
            outcome_file(audit_state, requests[0]['token']).unlink()

            with patch('hermes_google_audit.utc_now', side_effect=[NOW - timedelta(seconds=3), NOW]):
                stale = on_demand_audit(audit_state, revision, '0' * 64, lookup=public_get, runner=runner)
                self.assertEqual(stale['reason'], 'on_demand_queue_changed_or_claimed')
                result = on_demand_audit(audit_state, revision, authorization, lookup=public_get, runner=runner)
            self.assertEqual((result['state'], result.get('results')), ('complete', 10), result)
            self.assertEqual(len(browser_calls), 1)
            retained = (audit_state / ON_DEMAND).read_bytes()
            self.assertEqual(on_demand_audit(audit_state, revision, authorization)['state'], 'duplicate')
            self.assertEqual(due_requests(audit_state, bundle, NOW + timedelta(days=2), read_json), [])
            atomic_json(audit_state / REQUESTS, requests[:-1])
            overlap, _, _ = on_demand_queue(audit_state, read_json)
            self.assertEqual(on_demand_audit(audit_state, revision, overlap)['reason'], 'on_demand_queue_changed_or_claimed')
            atomic_json(audit_state / REQUESTS, requests)
            self.assertEqual((audit_state / ON_DEMAND).read_bytes(), retained)

            original = len(api.writes)
            def no_snapshot(*args, **kwargs):
                self.fail('on-demand consumer read the scheduled snapshot')

            def apply():
                return consume(audit_state, state, Remote, now=NOW, lookup=no_snapshot, authorized=authorization)

            self.assertEqual(apply()['state'], 'pending')
            result = apply()
            self.assertEqual((result['state'], result['accepted']), ('complete', 10), result)
            self.assertEqual({part['issue']: part['issue_id'] for part in result['receipts']}, issues)
            self.assertTrue(all(parse_utc(data['finished']) < parse_utc(data['recheck']['due'])
                                for data in dispatched[1:]))
            self.assertEqual(len(api.writes), original + 10)
            self.assertTrue(all('Early on-demand Maps check' in comment['body'] for comment in api.comments[-10:]))

            replay = dispatched[1]
            replayed = run(api, replay, public)['cases'][0]
            self.assertEqual(replayed['followup']['attempts'], 0)
            self.assertEqual(replayed['recheck']['due'], replay['recheck']['due'])
            self.assertNotEqual(replayed['recheck']['token'], replay['recheck']['token'])
            early_ordinary = copy.deepcopy(replay)
            del early_ordinary['recheck']['on_demand']
            with self.assertRaisesRegex(ValueError, 'invalid_targeted_recheck'):
                validate_payload(early_ordinary)
            wrong = copy.deepcopy(replay)
            wrong['recheck']['observed'] = replay['finished']
            self.assertEqual(run(api, validate_payload(wrong), public)['cases'][0]['disposition'], 'recheck_held')
            wrong = copy.deepcopy(replay)
            wrong['recheck']['token'] = next(token for token in tokens if token != replay['recheck']['token'])
            self.assertEqual(run(api, validate_payload(wrong), public)['cases'][0]['disposition'], 'recheck_held')
            for corrupt in ('issued_at', 'started_at', 'digest'):
                wrong = copy.deepcopy(replay)
                wrong['recheck']['on_demand'][corrupt] = '0' * 64 if corrupt == 'digest' else replay['recheck']['due']
                with self.assertRaises(ValueError):
                    validate_payload(wrong)
            self.assertEqual(apply()['accepted'], 10)
            consume(audit_state, state, Remote, now=NOW, lookup=lookup)
            self.assertEqual(len(dispatched), 11)
            self.assertEqual(len(api.writes), original + 10)
            self.assertEqual(ordinary_receipt.read_bytes(), ordinary_bytes)
            self.assertEqual([(audit_state / name).read_text(encoding='utf-8') for name in state_files], list(state_files))

    def test_audit_proximity_is_only_a_candidate_and_keeps_the_independent_postcode_open(self):
        venue = next(row['venue_id'] for row in self.public[1]['rows']
                     if row['pub_name'] == 'Rams Head' and row['postcode'] == 'WA3 2EY')
        payload = self.package([(venue, 'ambiguous')])
        api = MemoryIssues('a' * 40)
        first = run(api, payload, self.public)['cases'][0]
        request = first['recheck']
        due = parse_utc(request['due'])
        cid = self.public[1]['locations'][venue]['google_listing']['maps_url'].split('=')[-1]
        url = ('https://www.google.com/maps/place/Rams+Head/'
               f'data=!1s0x23:{hex(int(cid))}!8m2!3d53.4754262!4d-2.5811428')
        check = {key: request[key] for key in ('issue', 'issue_id', 'token', 'due')}
        check.update(observed=due.isoformat(), results=[['identity_and_pin_consistent', url]])
        wire = dict(payload, finished=due.isoformat(), recheck=check)
        writes = list(api.writes)
        spoof = dict(wire, recheck=dict(check, token='a' * 64))
        self.assertEqual(run(api, validate_payload(spoof), self.public, now=due)['cases'][0]['disposition'],
                         'recheck_held')
        self.assertEqual(api.writes, writes)
        result = run(api, validate_payload(wire), self.public, now=due)['cases'][0]
        self.assertEqual(result['followup']['status'], 'scheduled')
        self.assertEqual(result['followup']['fields']['maps_link'], 'candidate_matches_saved_cid')
        self.assertEqual(result['followup']['fields']['directory_postcode'], 'source_preserved')
        self.assertEqual(result['followup']['fields']['postal_directions'], 'independent_postal_evidence_needed')
        self.assertEqual(api.issues[result['issue']]['state'], 'open')
        self.assertEqual(result['recheck']['attempt'], 2)

    def test_untrusted_dispatch_and_venue_binding(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY=REPO, GITHUB_REF='refs/heads/main',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(APP_ACTOR))
        event = dict(sender=ACTOR, repository=dict(full_name=REPO, default_branch='main', owner=OWNER), ref='main',
                     inputs={'audit_cases': encode(payload), 'correlation': '1' * 32})
        self.assertEqual(event_payload(env, event, NOW)[0], payload)
        with self.assertRaisesRegex(ValueError, 'untrusted'):
            event_payload(env, dict(event, sender=OWNER), NOW)
        with self.assertRaisesRegex(ValueError, 'untrusted'):
            event_payload(dict(env, GITHUB_RUN_ATTEMPT='2'), event, NOW)
        with self.assertRaisesRegex(ValueError, 'stale'):
            event_payload(env, event, NOW + timedelta(days=3))
        spoofed = copy.deepcopy(payload)
        spoofed['cases'][0][1] = '1' * 64
        with self.assertRaisesRegex(ValueError, 'binding'):
            Intake(MemoryIssues('a' * 40), validate_payload(spoofed), self.public)
        self.assertFalse(payload['cases'][0][3] & TRADING)

    def test_lost_dispatch_and_partial_receipt_retries_with_run_ids(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        record = dict(payload=payload, attempts=[], state='pending')
        saves = []

        class Remote:
            def dispatch(self, data, correlation):
                if len(record['attempts']) == 1:
                    raise OSError('The response was lost')
                return 200

            def find(self, correlation, started):
                return self.result(199, correlation)

            def run(self, number):
                return self.result(number, record['attempts'][-1]['correlation'])

            def result(self, number, correlation):
                return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main', event='workflow_dispatch',
                            run_attempt=1, display_title=RUN_NAME + correlation, repository={'full_name': REPO},
                            actor=ACTOR, status='completed', conclusion='success' if number == 200 else 'failure')

            def artifact(self, number):
                identifier, kind = case_key(payload['cases'][0])
                rows = [dict(venue_id=identifier, kind=kind, evidence=payload['cases'][0][2], issue=120, issue_id=3120,
                             disposition='reused' if number == 200 else 'failed')]
                return dict(v=RECEIPT_VERSION, run_id=number, correlation=record['attempts'][-1]['correlation'],
                            audit=payload['audit'], browser=payload['browser'], part=1, payload_sha256=digest(payload),
                            state='complete' if number == 200 else 'partial', cases=rows)

        remote = Remote()
        saved = lambda: saves.append(copy.deepcopy(record))
        with self.assertRaises(OSError):
            reconcile(record, remote, NOW, saved, current=True)
        self.assertEqual(len(saves), 1)
        reconcile(record, remote, NOW + timedelta(minutes=15), saved, current=True)
        self.assertEqual(record['attempts'][0]['receipt']['run_id'], 199)
        self.assertEqual(record['attempts'][1]['run_id'], 200)
        reconcile(record, remote, NOW + timedelta(minutes=30), saved, current=True)
        self.assertEqual(record['state'], 'complete')
        receipt = record['attempts'][1]['receipt']
        self.assertEqual(receipt['cases'][0]['issue'], 120)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            verify_receipt(dict(receipt, cases=[]), payload, 200, record['attempts'][1]['correlation'])
        with self.assertRaisesRegex(ValueError, 'wrong_per_venue'):
            verify_receipt(dict(receipt, cases=[dict(receipt['cases'][0], issue=None)]),
                           payload, 200, record['attempts'][1]['correlation'])
        with self.assertRaisesRegex(ValueError, 'wrong_per_venue'):
            verify_receipt(dict(receipt, cases=[dict(receipt['cases'][0], issue_id=None)]),
                           payload, 200, record['attempts'][1]['correlation'])

    def test_only_fixed_dispatch_and_no_credential_on_artifact_redirect(self):
        payload = self.package([(self.fresh, 'ambiguous')])
        archive = BytesIO()
        with ZipFile(archive, 'w') as package:
            package.writestr(RECEIPT, '{"mock":true}')
        zip_data = archive.getvalue()
        signed = 'https://productionresultssa0.blob.core.windows.net/container/archive?signature=mock'
        calls = []

        class Response(BytesIO):
            status = 200

            def __init__(self, url, value):
                self.url = url
                super().__init__(value if isinstance(value, bytes) else encode(value).encode())

            def geturl(self):
                return self.url

        def open_exact(request, timeout):
            url = request.full_url
            calls.append((url, request.get_method(), request.get_header('Authorization')))
            if url.endswith('/dispatches'):
                self.assertEqual(json.loads(request.data), {'ref': 'main', 'inputs': {
                    'audit_cases': encode(payload), 'correlation': '1' * 32}})
                return Response(url, {'workflow_run_id': 199, 'run_url': f'{API}/actions/runs/199',
                                      'html_url': f'https://github.com/{REPO}/actions/runs/199'})
            if url.endswith('/zip'):
                raise HTTPError(url, 302, 'Found', {'Location': signed}, None)
            if url == signed:
                return Response(url, zip_data)
            return Response(url, {'total_count': 1, 'artifacts': [{
                'id': 99, 'name': 'bass-maps-receipt', 'expired': False,
                'size_in_bytes': len(zip_data), 'digest': 'sha256:' + sha256(zip_data)}]})

        actions = Actions('mock-app-token', opener=open_exact)
        self.assertEqual(actions.dispatch(payload, '1' * 32), 199)
        self.assertEqual(calls[0], (API + DISPATCH + '/dispatches', 'POST', 'Bearer mock-app-token'))
        with self.assertRaisesRegex(ValueError, 'destination'):
            actions.request(API + '/actions/workflows/other.yml/dispatches', {})
        self.assertEqual(actions.artifact(199), {'mock': True})
        self.assertEqual(calls[-1], (signed, 'GET', None))

    def test_receipt_from_previous_protocol_does_not_suppress_current_audit(self):
        current, observations, status = build_projection(self.public, ids=[(self.fresh, 'ambiguous')])
        cases = project(current, observations, status, self.public)
        payload = next(payloads(current, status, cases))
        previous = dict(payload, v=2, cases=[case[:4] for case in cases])
        dispatched = []
        api = MemoryIssues(self.public[0]['source_commit'])
        receipts = {}
        public = self.public

        class Remote:
            def dispatch(self, data, correlation):
                dispatched.append(data)
                receipt = run(api, data, public)
                receipts[200] = dict(receipt, v=RECEIPT_VERSION, run_id=200, correlation=correlation,
                                     audit=data['audit'], browser=data['browser'], part=data['part'],
                                     payload_sha256=digest(data))
                return 200

            def run(self, number):
                return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main',
                            event='workflow_dispatch', run_attempt=1, display_title=RUN_NAME + receipts[number]['correlation'],
                            repository={'full_name': REPO}, actor=ACTOR, status='completed', conclusion='success')

            def artifact(self, number):
                return receipts[number]

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            old_path = state / f'receipt-{digest(previous)}.json'
            old_bytes = encode(dict(payload=previous, state='complete', attempts=[{'run_id': 100}])).encode('ascii')
            old_path.write_bytes(old_bytes)
            lookup = lambda *_args, **_kwargs: (current, status, cases)
            result = consume(state, state, Remote, now=NOW, lookup=lookup)
            self.assertEqual(dispatched, [payload])
            self.assertEqual(result['receipts'][0]['run_id'], 200)
            self.assertEqual(result['receipts'][0]['state'], 'pending')
            self.assertEqual(len(api.issues), 1)
            writes = list(api.writes)
            self.assertEqual(consume(state, state, Remote, now=NOW, lookup=lookup)['state'], 'complete')
            self.assertEqual(consume(state, state, Remote, now=NOW, lookup=lookup)['state'], 'complete')
            self.assertEqual(dispatched, [payload])
            self.assertEqual(api.writes, writes)
            self.assertEqual(old_path.read_bytes(), old_bytes)

    def test_install_and_reproducible_check_without_access_to_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            home, repo, audit = temp / 'hermes', temp / 'repo', temp / 'audit' / 'state'
            audit.mkdir(parents=True)
            home.mkdir()
            repo.mkdir()
            (audit.parent / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            args = (repo, temp / 'git.exe', 'a' * 40, Path(sys.executable), audit, temp / 'consumer', home, '12345',
                    temp / 'unread-existing-key.pem', None)
            with patch('install_hermes_bass_maps_cases.committed_files', return_value={'source.py': b'# pinned'}):
                staged = install(*args, 'unbound')
                self.assertEqual(staged, install(*args, 'unbound', check=True))
                bound = install(*args, '123456abcdef')
                self.assertEqual(bound, install(*args, '123456abcdef', check=True))
                self.assertNotEqual(staged['launcher_sha256'], bound['launcher_sha256'])
                (temp / 'consumer' / f'app-{"a" * 40}' / 'source.py').write_bytes(b'# tampered')
                with self.assertRaisesRegex(ValueError, 'differs'):
                    install(*args, '123456abcdef', check=True)

    def test_upgrade_verifies_old_pinned_launcher_and_keeps_state(self):
        from install_hermes_bass_maps_cases import CONSUMER_FILES, FILES, LAUNCHER, LEGACY_APP_FILES, launcher_bytes

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, repo, audit, state = (root / folder for folder in ('hermes', 'checkout', 'state', 'cases'))
            home.mkdir()
            repo.mkdir()
            audit = root / 'audit-install' / audit.name
            audit.mkdir(parents=True)
            (audit.parent / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            old, new = 'a' * 40, 'b' * 40
            old_files = {name: (name + ' old pinned bytes').encode()
                         for name in (*LEGACY_APP_FILES, *CONSUMER_FILES, 'implementation.json')}
            new_files = {name: (name + ' new pinned bytes').encode() for name in (*FILES, 'implementation.json')}
            arguments = (Path(sys.executable), audit, state, home, '12345', root / 'existing-key.pem', None, '123456abcdef')
            with patch('install_hermes_bass_maps_cases.committed_files',
                       side_effect=lambda _repo, _git, rev, _paths: {old: old_files, new: new_files}[rev]) as files:
                original = install(repo, root / 'git.exe', old, *arguments)
                previous = state / f'app-{old}'
                (home / 'scripts' / LAUNCHER).write_bytes(launcher_bytes(previous, old_files, *arguments[:-1], repo,
                                                                       arguments[-1], legacy=True))
                receipt = state / 'receipt-old.json'
                receipt.write_bytes(b'prior completed receipt')
                updated = install(repo, root / 'git.exe', new, *arguments)
                self.assertEqual(updated, install(repo, root / 'git.exe', new, *arguments, check=True))
                self.assertEqual([call.args[2] for call in files.call_args_list], [old, new, old, new])
                self.assertEqual(original['launcher'], updated['launcher'])
                self.assertNotEqual(original['launcher_sha256'], updated['launcher_sha256'])
                self.assertEqual(receipt.read_bytes(), b'prior completed receipt')
                self.assertEqual((state / f'app-{old}' / 'bass_maps_cases.py').read_bytes(), old_files['bass_maps_cases.py'])

    def test_v4_pin_upgrade_enables_only_the_explicit_targeted_apply(self):
        import os
        from install_hermes_bass_maps_cases import FILES, LAUNCHER, launcher_bytes

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            repo, home, state, audit = (root / name for name in ('repo', 'home', 'consumer', 'audit/state'))
            audit.mkdir(parents=True)
            (audit.parent / 'bass-google-audit-install.json').write_text(
                '{"schema_version":1,"mode":"bass-google-browser-audit"}')
            (home / 'scripts').mkdir(parents=True)
            repo.mkdir()
            old, new = 'd7c97b1f44b0dec5b83ef37768fde2d082e16237', 'b' * 40
            previous = state / f'app-{old}'
            previous.mkdir(parents=True)
            old_files = {name: b'# v4 pin' for name in (*FILES, 'implementation.json')}
            new_files = {**old_files, 'hermes_bass_maps_cases.py':
                         b'def scheduled(*args, authorized=None):\n    print(authorized)\n    return 0\n'}
            for name, data in old_files.items():
                (previous / name).write_bytes(data)
            python, key, job = Path(sys.executable), root / 'unused-key.pem', '123456abcdef'
            launcher = home / 'scripts' / LAUNCHER
            launcher.write_bytes(launcher_bytes(previous, old_files, python, audit, state, home, '12345', key,
                                                None, repo, job, legacy=True))
            with patch('install_hermes_bass_maps_cases.committed_files',
                       side_effect=lambda _repo, _git, rev, _paths: {old: old_files, new: new_files}[rev]):
                arguments = (repo, root / 'git.exe', new, python, audit, state, home, '12345', key, None, job)
                updated = install(*arguments)
                self.assertEqual(updated, install(*arguments, check=True))

            env = {key: value for key, value in os.environ.items() if not key.startswith('HERMES_CRON_')}
            command = [sys.executable, '-I', '-B', str(launcher)]
            self.assertEqual(subprocess.run(command, capture_output=True, env=env).returncode, 1)
            manual = subprocess.run([*command, '--apply-rechecks-now', 'a' * 64], capture_output=True, env=env)
            self.assertEqual((manual.returncode, manual.stdout.decode().strip()), (0, 'a' * 64), manual.stderr)
            env.update(HERMES_CRON_JOB_ID=job, HERMES_CRON_EXECUTION_ID='c' * 32)
            ordinary = subprocess.run(command, capture_output=True, env=env)
            self.assertEqual((ordinary.returncode, ordinary.stdout.decode().strip()), (0, 'None'), ordinary.stderr)
            self.assertEqual(subprocess.run([*command, '--apply-rechecks-now', 'a' * 64], capture_output=True,
                                            env=env).returncode, 1)
