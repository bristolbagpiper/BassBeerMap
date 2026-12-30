"""Fictional owner-pin coverage and read-only rehearsal for captured inputs."""

import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from html import unescape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import bass_maps_owner as owner
from bass_maps_assessment import panel_details
from bass_maps_followthrough import initial_state, journal_comment, read_journal
from bass_maps_interpretation import audit, capture, consume, evidence, jobs, named_thread, pending
from bass_maps_owner_pin import comment_proof, coordinates, exact_bot, original_reply, public_receipt, published_text
from bass_pin_review import DIRECTORY_ADDRESS_HOLD, PinCases, compare, proposal_for
from convert_pdf_to_csv import parse_pdf_rows
from directory_release import (distance_metres, listing_fields, read_json, reconcile, validate_release, venue_key,
                               write_json, write_release, write_rows)
from google_listings import targets
from ingest_directory import stage_import
from request_pages_release import ASSET_PATHS, PagesReleaseError, _git_bytes
from tests.rehearse_direct_owner import ReplyApi, forbidden
from tests.rehearse_maps_inventory import ROOT, load_fixture, public_snapshot
from tests import test_direct_owner as direct_fixture
from tests.test_bass_maps_panel import BrowserFixture, panel
from tests.test_direct_owner import ISSUE, comment_with, issue_with
from venue_inbox_maps import original_issue, present
from venue_owner_candidate import EXTRAS, MUTABLE, OVERRIDES, RELEASE_FILES, verify_candidate
from venue_owner_evidence import Evidence
from venue_owner_intent import OWNER_ID, RECEIPT, REPOSITORY, body_hash, bot, digest, latest_owner, receipt_key, receipts
from venue_owner_maps import MapsHold, NamedPlace, verify_pin_only
from venue_owner_workflow import (Workflow, git, main as intake_main, production_publish, recheck_owner_candidate,
                                  replay_maps, workflow_at)


HEAD, OLD, CANDIDATE = '1' * 40, '2' * 40, '3' * 40
DAY = date.today()
TIME = datetime.combine(DAY, datetime.min.time(), tzinfo=timezone.utc)
STAMP = TIME.strftime('%Y-%m-%dT%H:%M:%SZ')
NAME, TOWN, STREET, PRINTED, MAPS = 'Example Arms (PMC)', 'Exampleton', '17 Sample Road', 'AB1 1XY', 'AB1 2XY'
SAVED = dict(lat=51.123349, lng=-2.1234567)
PLACE = NamedPlace('322', 'The Example Arms', f'{STREET}, {TOWN} {MAPS}', 51.1234567, -2.1234567, '')
ORIGINAL_PLACE = replace(PLACE, address=PLACE.address + ', United Kingdom')
REPLY = 'Use 51.1234567, -2.1234567 as pin location'
CID_PLACE = replace(PLACE, address=f'17 Sample Rd, {TOWN} {PRINTED}')
BARE_REPLY = 'Use 51.1234567, -2.1234567'
APP = dict(id=15368, slug='github-actions', node_id='fictional_actions_app', client_id='fixture-client-id')
ASSETS = (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json')


def make_pdf(path):
    writer = PdfWriter()
    page = writer.add_blank_page(width=900, height=600)
    rows = [(20, 550, 'UK Area'), (20, 530, 'ENGLAND'), (20, 510, 'Example County')]
    for y, name in ((490, NAME), (470, 'Fictional Anchor')):
        rows.extend((x, y, text) for x, text in zip(
            (120, 320, 470, 540, 590, 660), (name, TOWN, PRINTED, 'Perm', '2026 Q4', 'H')))
    rows.append((20, 450, 'Total 2'))

    def pdf_text(text):
        return text.replace('(', r'\(').replace(')', r'\)')

    stream = DecodedStreamObject()
    stream.set_data('\n'.join(f'BT /F1 12 Tf 1 0 0 1 {x} {y} Tm ({pdf_text(text)}) Tj ET'
                              for x, y, text in rows).encode())
    page[NameObject('/Contents')] = stream
    font = {NameObject(key): NameObject(value) for key, value in
            {'/Type': '/Font', '/Subtype': '/Type1', '/BaseFont': '/Helvetica'}.items()}
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject(font)})})
    writer.write(path)


def make_release(root, *, existing_cid=False, street=STREET, site=False, automated_override=False,
                 matched_name=None, fallback_override=False):
    (root / 'audit').mkdir(parents=True)
    pdf = root / 'latest-bass-directory.pdf'
    make_pdf(pdf)
    rows, registry, report = reconcile(parse_pdf_rows(PdfReader(str(pdf))), {'schema_version': 1, 'venues': {}}, {})
    assert not report['errors'], report['errors']
    row = next(row for row in rows if row['pub_name'] == NAME)
    venue = row['venue_id']
    entry = registry['venues'][venue]
    entry['verified_pin'] = dict(SAVED, source='operator', evidence=[
        dict(source='operator', url='https://example.invalid/venue', checked_at=DAY.isoformat(),
             reference_name=NAME, reference_address=street, reference_postcode=PRINTED, reference_coordinate=SAVED)])
    if existing_cid:
        entry['google_listing'] = dict(maps_url=CID_PLACE.link, checked_at=DAY.isoformat(),
                                       **{field: row[field] for field in ('pub_name', 'place_name', 'postcode')})
        if matched_name:
            entry['google_listing']['matched_name'] = matched_name
        entry['google_check'] = dict(binding=[row['pub_name'], row['place_name'], row['postcode'], SAVED['lat'], SAVED['lng']],
                                     date=DAY.isoformat(), outcome='named_listing')
        entry['verified_pin']['premises_review'] = dict(
            venue_key=venue_key(row), checked_at=DAY.isoformat(), point=SAVED, precision='reference',
            basis='The source provides a reference point for this venue.', sources=['https://example.invalid/venue'])
    overrides = {}
    fallback = SAVED
    if fallback_override:
        fallback = dict(SAVED, lat=SAVED['lat'] - 0.000016)
        url = 'https://camra.org.uk/pubs/fictional-example-arms-123456'
        pin = entry['verified_pin']
        pin['source'] = 'camra-pubs-location-audit'
        pin['evidence'][0].update(source='camra', url=url)
        pin['premises_review']['sources'] = [url]
        overrides[venue_key(row)] = dict(SAVED, source=pin['source'], source_url=url,
            checked_at=DAY.isoformat(), audit_reason='postcode_fallback_replaced',
            previous_lat=fallback['lat'], previous_lng=fallback['lng'], previous_source='postcode',
            previous_difference_metres=round(distance_metres(fallback, SAVED), 1))
    if site:
        camra = 'https://camra.org.uk/pubs/fictional-example-arms-123456'
        pin = entry['verified_pin']
        pin['source'] = 'camra-pubs-location-audit' if automated_override else 'openstreetmap-gb-extract'
        pin['evidence'][0].update(source='camra', url=camra)
        pin['premises_review'].update(precision='site', basis='The venue occupies the documented site.',
                                      sources=[camra], external_premises_checks={'numbered_address': [camra]})
        if automated_override:
            entry['google_listing']['matched_name'] = 'Example Arms Public House'
            entry['google_identity_review'] = dict(decision='verified_directory_identity', conclusion='same_venue')
            overrides[venue_key(row)] = dict(SAVED, source=pin['source'], source_url=camra,
                checked_at=DAY.isoformat(), audit_reason='existing_pin_over_50m_from_matching_venue',
                previous_lat=51.1243, previous_lng=SAVED['lng'], previous_source='postcode',
                previous_difference_metres=106.0)
    for file, value in (
        (OVERRIDES, {'venues': overrides}), ('postcode-overrides.json', {}),
        ('ingestion-decisions.json', {}), ('audit/closed-review-decisions.json', {}),
        ('trading-notices.json', {'schema_version': 1, 'notices': [], 'manual_hides': []}),
    ):
        write_json(root / file, value)
    (root / 'audit/manual-place-checks.csv').write_text('venue_key,lat,lng\n', encoding='utf-8')
    write_release(root, rows, registry, {'new_or_returning': [], 'directory_month_year': 'December 2026'},
                  {PRINTED: fallback})
    return venue


def fixture_work(api, root):
    work = Workflow.__new__(Workflow)
    work.root, work.api, work.head = root, api, api.head()
    work.bundle, work.registry = (read_json(root / name) for name in ('directory-release.json', 'venue-registry.json'))
    work.public = lambda: True
    work.send = work.visitor = work.directions_visitor = forbidden
    work.pages_retry = None
    work.effect_on_main = forbidden
    return work


class PinFixtureApi(ReplyApi):
    def __init__(self, *args):
        super().__init__(*args)
        self.direct_without_client_id = set()

    def request(self, method, endpoint, payload=None):
        if method == 'PATCH' and endpoint.startswith('/comments/'):
            identifier = int(endpoint.rsplit('/', 1)[1])
            comment, = [item for item in self.comments[self.target] if item['id'] == identifier]
            previous, = RECEIPT.findall(comment['body'])
            newest, = RECEIPT.findall(payload['body'])
            assert bot(comment['user']) and previous[:2] == newest[:2] and newest[0] == 'staged'
            comment.update(body=payload['body'], updated_at=self.tick())
            self.mutations.append((method, self.target, deepcopy(payload)))
            return deepcopy(comment)
        if method == 'POST' and endpoint == '':
            assert not self.issues
            issue = dict(issue_with(payload['body']), title=payload['title'])
            self.issues[ISSUE], self.comments[ISSUE] = issue, []
            return deepcopy(issue)
        if method == 'POST' and endpoint == f'/{ISSUE}/comments' and not self.comments[ISSUE]:
            stamp = self.tick()
            result = dict(comment_with(1000, payload['body']), created_at=stamp, updated_at=stamp)
            self.comments[ISSUE].append(result)
            self.issues[ISSUE]['comments'] = 1
            self.mutations.append((method, ISSUE, deepcopy(payload)))
            return deepcopy(result)
        result = super().request(method, endpoint, payload)
        if method == 'GET' and endpoint.startswith('/comments/') and result['id'] in self.direct_without_client_id:
            result['performed_via_github_app'].pop('client_id')
        return result


def seed(root, venue, *, retain=True, remaining=False, pin_review=False, hold=DIRECTORY_ADDRESS_HOLD):
    api = PinFixtureApi([], {}, ISSUE)
    api.clock, api.commit = TIME, HEAD
    work = fixture_work(api, root)
    producer = PinCases(work, dict(source_commit=HEAD, release_id=work.bundle['release_id']), write=True, allow_mail=False)
    row = producer.rows[venue]
    location, entry = work.bundle['locations'][venue], work.registry['venues'][venue]
    binding = owner.signatures(row, location)['binding_signature']
    details = panel_details(ORIGINAL_PLACE if pin_review else PLACE, allow_country_suffix=pin_review)
    result = dict(panel=details, status='gap', at=STAMP, metres=distance_metres(location, details['marker']),
                  directions_differ=True)
    reason = hold if pin_review else None
    fingerprint = digest([binding, location.get('google_listing'), location['directions_address'],
                          details, None, 'gap', reason])
    key = (venue, 'named-listing')
    assert producer.create(key, row, location, fingerprint, producer.report(result, reason)) == ISSUE
    issue = api.issues[ISSUE]
    anchor = f'<!-- bass-maps-audit-evidence:v1:{venue}:named-listing:{fingerprint} -->'
    record = f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{venue}:named-listing -->'
    state = initial_state(issue, [venue, binding, fingerprint, 0, []], row, location, entry, None)
    state.update(status='publisher_review')
    state['fields'].update(maps_name='primary_agrees', maps_link='evidence_retained',
                           maps_point='check_marker_disagreement', postal_directions='checked_directions_change')
    comments = [comment_with(1001, f'{anchor}\n{record}'), comment_with(1002, journal_comment(state))]
    for comment in comments:
        comment.update(created_at=STAMP, updated_at=STAMP)
    issue['comments'] = len(comments)
    api.comments[ISSUE] = comments
    found = owner.context(work, ISSUE)
    if pin_review:
        assert producer.assess(found, [state], binding, fingerprint, result, None, {}, reason, None,
                               day=None, scope=None, record=None) == 'investigating'
        found = owner.context(work, ISSUE)
    if retain:
        address = dict(street=STREET, postcode=MAPS, link=PLACE.link)
        postal = owner.make_question(found, 'postal_directions', address=address)
        owner.update(work, found, status='owner_question', question=postal)
        reply = api.inject('Keep existing')
        found = owner.context(work, ISSUE)
        assert owner.authenticated_reply(work, found) == reply['comment']
        owner.retain_field(work, found, reply['comment'], 'postal_directions')
        found = owner.context(work, ISSUE)
    report = (found[1]['google_primary'] if pin_review else
              owner.primary_report(found, [details], [], 'owner_question', ['Marker comparison.']))
    report['at'] = STAMP
    question = owner.make_question(found, 'maps_point', observation=dict(panel=details, at=STAMP))
    fields = dict(found[1]['fields'])
    if remaining:
        fields['maps_link'] = 'checked_destination_change'
    owner.update(work, found, status='owner_question', question=question, google_primary=report, fields=fields)
    rendered = present(api.issues[ISSUE], api.comments[ISSUE], work.bundle, work.registry)
    assert rendered is not None
    api.issues[ISSUE].update(title=rendered['title'], body=rendered['body'])
    assert original_issue(api.issues[ISSUE])['body'] == found[0]['body']
    return work


def event(work, body):
    incoming = work.api.inject(body)
    return dict(incoming, action='created', sender=incoming['comment']['user'], repository={'full_name': REPOSITORY})


def seed_existing_cid(root, venue, *, retained=True, place=CID_PLACE):
    api = PinFixtureApi([], {}, ISSUE)
    api.clock, api.commit = TIME, HEAD
    work = fixture_work(api, root)
    producer = PinCases(work, dict(source_commit=HEAD, release_id=work.bundle['release_id']), write=True, allow_mail=False)
    row = producer.rows[venue]
    location, entry = work.bundle['locations'][venue], work.registry['venues'][venue]
    evidence = provider(place)
    result = compare(evidence, row, location, entry, work.registry)
    result['at'] = STAMP
    result['proposal'] = proposal_for(work, row, location, result['panel'])
    assert producer.named(venue, result, False) == (ISSUE, 'owner-question')
    found = owner.context(work, ISSUE)
    assert found[1]['question']['field'] == 'postal_directions'
    retention = event(work, 'Keep existing')
    assert owner.review(work, ISSUE, evidence, forbidden, DAY, event=retention) == 'publisher_review'
    assert owner.review(work, ISSUE, evidence, forbidden, DAY) == 'awaiting-original-owner-reply'
    found = owner.context(work, ISSUE)
    assert found[1]['question']['proposal'] == dict(action='compare', evidence=digest(result['panel']))
    if not retained:
        api.edited.add(retention['comment']['id'])
    rendered = present(api.issues[ISSUE], api.comments[ISSUE], work.bundle, work.registry)
    assert rendered is not None
    api.issues[ISSUE].update(title=rendered['title'], body=rendered['body'])
    return work


def provider(place, *, expected_cid=PLACE.cid):
    data = panel(title=place.title, address=place.address, feature=(0x1234, int(place.cid)))
    data['url'] = data['url'].split('!8m2')[0] + f'!8m2!3d{place.lat}!4d{place.lng}!16s%2Fg%2Fexample'

    def read(row, location, entry, registry, cid=None):
        assert cid == expected_cid or (cid is None and location.get('google_listing') == {'maps_url': place.link})
        fixture = BrowserFixture(deepcopy(data), deepcopy(data))
        try:
            result = fixture.observe(row, location, entry, registry, cid=cid)
        finally:
            assert fixture.requests[0] == f'https://www.google.com/maps?cid={expected_cid}'
        assert fixture.requests == [place.link, place.link]
        return result

    return Evidence(opener=forbidden, primary=read)


class Promotion:
    """Keep the real candidate and receipt across attempts, without committing or publishing."""

    candidate = CANDIDATE

    def __init__(self, baseline, path, *, public=True):
        self.baseline, self.path, self.public = baseline, path, public
        self.assets = None
        self.calls = self.rechecked = 0

    def __call__(self, target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
        self.calls += 1
        work = self.baseline
        work.record(number, 'staged', key, f'Candidate `{CANDIDATE}` is staged for protected validation.', CANDIDATE)
        assert not work.authorize(dict(payload, head=OLD), evidence=evidence)
        self.assets = {name: (target / name).read_bytes() for name in (*RELEASE_FILES, *EXTRAS)}

        def blobs(sha, name):
            assert sha in (work.head, CANDIDATE)
            return self.assets[name] if sha == CANDIDATE else (work.root / name).read_bytes()

        with patch('venue_owner_workflow._git_bytes', side_effect=blobs), \
                patch('venue_owner_workflow.public_assets_match',
                      side_effect=lambda expected: {name: value == (work.root / name).read_bytes()
                                                    for name, value in expected.items()}):
            recheck_owner_candidate(work, CANDIDATE, payload, tag, case, row, scope, reply, evidence, effect)
        self.rechecked += 1
        self.path.mkdir()
        for name, data in self.assets.items():
            file = self.path / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_bytes(data)
        work.api.commit = CANDIDATE
        return owner.recover(self.reopen(), number, today=DAY)

    def reopen(self):
        after = fixture_work(self.baseline.api, self.path)
        after.public = lambda: self.public
        after.effect_on_main = lambda sha, tag, key, *, explicit_pin: (
            sha == CANDIDATE and ('staged', key) in receipts(after.api.comments[after.api.target])
            and self.assets['directory-release.json'] == (after.root / 'directory-release.json').read_bytes()
            and self.assets['venue-registry.json'] == (after.root / 'venue-registry.json').read_bytes()
            and explicit_pin in after.registry['venues'][tag[1]]['maps_point_approvals']
            and after.bundle['locations'][tag[1]] == json.loads(self.assets['directory-release.json'])['locations'][tag[1]])
        return after


def renderer(bundle, layouts, *, fail=False):
    """Run the real HTML template functions in Node, without loading web resources."""
    script = r"""
        const fs = require('node:fs');
        const vm = require('node:vm');
        const item = JSON.parse(fs.readFileSync(0, 'utf8'));
        const html = fs.readFileSync('index.html', 'utf8');
        const fn = (name, next) => html.slice(html.indexOf('    function ' + name + '('),
                                             html.indexOf('    function ' + next + '('));
        const context = { item, URLSearchParams, escapeHtml: s => String(s).replaceAll('&', '&amp;'),
                          venueLabel: item => item.pub_name, tradingNotice: () => false,
                          locationLabel: () => '', confirmationPeriod: () => '', availabilityLabel: () => '',
                          dispenseLabel: () => '', newOrReturning: false };
        console.log(JSON.stringify(vm.runInNewContext(fn('venueMapsLink', 'noticeDate')
            + fn('makeVenueDetails', 'configureVenuePopup')
            + '\n[venueMapsLink(item), makeVenueDetails(item)]', context)));
    """

    @contextmanager
    def browser():
        class Driver:
            mobile = False

            def get(self, site):
                self.current_url = site

            def execute_cdp_cmd(self, command, options):
                assert command == 'Emulation.setDeviceMetricsOverride' and options['mobile']
                self.mobile = True

            def execute_script(self, js, venue, *args):
                loc = bundle['locations'][venue]
                if 'point-mismatch' in js:
                    lat, lng, precision, mobile = args
                    assert self.mobile == mobile
                    return 'opened' if (lat, lng, precision) == (loc['lat'], loc['lng'], loc['precision']) else 'point-mismatch'
                row = next(row for row in bundle['rows'] if row['venue_id'] == venue)
                address = loc['directions_address']
                item = dict(row, directionsStreet=address['street'], directionsPostcode=address['postcode'],
                            googleListing=loc.get('google_listing'),
                            showReviewedDirections=bool(address.get('owner_reviewed')
                                                        and address.get('directory_postcode') == row['postcode']))
                with TemporaryDirectory() as temporary:
                    item_path = Path(temporary) / 'item.json'
                    item_path.write_text(json.dumps(item), encoding='utf-8')
                    try:
                        with item_path.open('rb') as stdin:
                            output = subprocess.check_output(['node', '-e', script], cwd=ROOT, text=True, stdin=stdin)
                    finally:
                        item_path.unlink()
                link, details = json.loads(output)
                href, label = re.search(r'href="([^"]+)"[^>]*>([^<]+)</a>', link).groups()
                printed = re.search(r'class="directory-postcode">([^<]+)', details)[1]
                directions = re.search(r'class="reviewed-directions-address">([^<]+)', details)
                layouts.append(self.mobile)
                return [row['pub_name'], unescape(printed), unescape(directions[1]) if directions else None,
                        [[label, 'https://example.invalid/' if fail and self.mobile else unescape(href)]]]

        yield Driver()

    return browser


class CommentProofTests(unittest.TestCase):
    def test_actions_receipts_allow_only_the_optional_list_client_id(self):
        issue = issue_with('Fictional pin review')
        owner_comment = comment_with(101, REPLY)
        owner_comment.update(user={'id': OWNER_ID, 'login': REPOSITORY.split('/')[0], 'type': 'User'},
                             performed_via_github_app=None)
        key = receipt_key(issue, owner_comment)
        app = dict(id=15368, slug='github-actions', node_id='fictional_app_node', name='GitHub Actions',
                   owner={'login': 'github', 'id': 9919}, permissions={'issues': 'write'})
        public = published_text(owner_comment, CANDIDATE) + f'\n\n<!-- bass-owner-decision:v1:public:{key}:{CANDIDATE} -->'
        listed = dict(comment_with(102, public), performed_via_github_app=dict(app, client_id='fictional-client-id'))
        direct = dict(deepcopy(listed), performed_via_github_app=deepcopy(app))
        api = Mock()
        api.request.return_value = direct
        api.unedited.return_value = True
        work = SimpleNamespace(api=api)
        self.assertEqual(comment_proof(listed), comment_proof(direct))
        self.assertEqual(listed['performed_via_github_app']['client_id'], 'fictional-client-id')
        self.assertTrue(public_receipt(work, issue, [listed], owner_comment, key))
        api.request.assert_called_once_with('GET', '/comments/102')
        api.unedited.assert_called_once_with(listed)
        api.unedited.return_value = False
        self.assertFalse(exact_bot(work, issue, listed))
        api.unedited.return_value = True

        for changes in (
            {'body': public + ' changed'}, {'updated_at': '2030-01-01T01:00:00Z'},
            {'user': dict(direct['user'], id=42)}, {'performed_via_github_app': None},
            *({'performed_via_github_app': dict(app, **fields)} for fields in (
                {'id': 42}, {'id': '15368'}, {'slug': 'github-actions-copy'}, {'node_id': 'different_node'},
                {'owner': {'login': 'different', 'id': 42}}, {'permissions': {'issues': 'read'}},
            )),
        ):
            with self.subTest(changes=changes):
                api.request.return_value = dict(direct, **changes)
                self.assertFalse(public_receipt(work, issue, [listed], owner_comment, key))
        for fields in ({'id': 0}, {'id': True}, {'id': 15368.0}, {'slug': 'other-app'}, {'node_id': ''}):
            with self.subTest(app=fields):
                other_app = dict(app, **fields)
                self.assertNotEqual(comment_proof(dict(listed, performed_via_github_app=dict(
                    other_app, client_id='fictional-client-id'))),
                    comment_proof(dict(direct, performed_via_github_app=other_app)))
        found = issue, {}, [owner_comment]
        api.request.return_value = deepcopy(owner_comment)
        self.assertEqual(original_reply(work, found), owner_comment)
        api.request.return_value = dict(owner_comment, performed_via_github_app=app)
        self.assertIsNone(original_reply(work, found))


class OwnerPinTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.addCleanup(patch.stopall)
        patch('tempfile.tempdir', temporary.name).start()
        self.path = Path(temporary.name)
        self.root = self.path / 'base'
        self.venue = make_release(self.root)
        self.assets = {name: (self.root / name).read_bytes() for name in ASSETS}

    def pending(self, work, reply):
        work.head = work.api.commit = OLD
        found = owner.context(work, ISSUE)
        self.assertEqual(capture(work, named_thread(work, found, reply)), 'interpretation-pending')
        work.head = work.api.commit = HEAD
        patch('bass_maps_owner_pin.run', return_value=SimpleNamespace(returncode=0)).start()
        patch('bass_maps_owner_pin._git_bytes', side_effect=lambda sha, path: (
            (ROOT / path).read_bytes() if path == 'index.html' else (work.root / path).read_bytes())).start()

    def run_event(self, work, incoming, publish=forbidden, place=PLACE):
        return owner.review(work, ISSUE, provider(place), publish, DAY, event=incoming)

    def run_intake(self, work, incoming, publish, *, place=PLACE):
        path = self.path / 'event.json'
        write_json(path, incoming)
        env = dict(GITHUB_EVENT_NAME='issue_comment', GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=REPOSITORY,
                   GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_REF='refs/heads/main', GH_TOKEN='offline-fixture')
        with patch.object(sys, 'argv', ['venue_owner_workflow.py', 'intake']), \
                patch('venue_owner_workflow.BassGitHub', return_value=work.api), \
                patch('venue_owner_workflow.git', return_value=work.head), \
                patch('venue_owner_workflow.workflow_at', return_value=work), \
                patch('venue_owner_workflow.Evidence', return_value=provider(place)), \
                patch('venue_owner_workflow.production_publish', side_effect=lambda _work, _env, *args: publish(*args)), \
                patch('builtins.print') as output:
            self.assertIsNone(intake_main(env))
        output.assert_called_once_with('closed')

    def assert_published(self, publish, work, incoming):
        live = publish.reopen()
        before, after = work.bundle, live.bundle
        self.assertEqual(after['rows'], before['rows'])
        self.assertEqual(after['trading_notices'], before['trading_notices'])
        expected = dict(before['locations'])
        expected[self.venue] = dict(expected[self.venue], **PLACE.point, checked_at=DAY.isoformat())
        self.assertEqual(after['locations'], expected)
        self.assertFalse('google_listing' in after['locations'][self.venue])
        approval, = live.registry['venues'][self.venue]['maps_point_approvals']
        self.assertEqual(approval['review_url'], incoming['comment']['html_url'])
        self.assertEqual(approval['previous_pin'], work.registry['venues'][self.venue]['verified_pin'])
        self.assertEqual(publish.calls, 1)
        self.assertEqual(publish.rechecked, 1)
        self.assertEqual({name: (self.root / name).read_bytes() for name in ASSETS}, self.assets)

    def test_created_then_repeated_and_old_pending_replay_with_readback_recovery(self):
        for replay in (False, True):
            with self.subTest(replay=replay):
                work = seed(self.root, self.venue, pin_review=replay)
                incoming = event(work, REPLY)
                comment = incoming['comment']
                if replay:
                    self.pending(work, comment)
                    key = receipt_key(incoming['issue'], comment)
                    _, binding = pending(work.api.comments[ISSUE], comment, key)
                    stale = dict(v=1, issue=ISSUE, comment=comment['id'], hash=body_hash(comment['body']),
                                 head=OLD, evidence=binding, intent={'action': 'maps-ai-hold', 'reason': 'stale'})
                    self.assertEqual(consume(work, stale, provider(PLACE)), 'interpretation-stale')
                    self.assertEqual(self.run_event(work, incoming), 'explicit-pin-binding-held')
                publish = Promotion(work, self.path / f'candidate-{replay}', public=not replay)
                layouts = []

                def render(row, location, site):
                    live = publish.reopen()
                    verify_pin_only(row, location, site, browser=renderer(live.bundle, layouts, fail=replay))

                with patch('bass_maps_owner_pin.verify_pin_only', side_effect=render):
                    if replay:
                        result = replay_maps(work, ISSUE, comment['id'], provider(PLACE), publish, DAY)
                        self.assertEqual(result, 'awaiting-readback')
                        self.assertEqual(layouts, [])
                        after = publish.reopen()
                        self.assertEqual(work.api.issues[ISSUE]['state'], 'open')
                        self.assertTrue(all(item[2] is None for item in jobs(after, True)))
                        writes = deepcopy(work.api.mutations)
                        self.assertEqual(replay_maps(after, ISSUE, comment['id'], provider(PLACE), forbidden, DAY),
                                         'awaiting-readback')
                        self.assertEqual(work.api.mutations, writes)
                        publish.public = True
                        after.public = lambda: True
                        selected, cohorts = owner.publisher_batch(after, DAY + timedelta(days=1), allow_mail=True)
                        self.assertEqual((selected, cohorts[ISSUE]), ([ISSUE], 'readback'))
                        self.assertEqual(owner.review(after, ISSUE, provider(PLACE), forbidden, DAY + timedelta(days=1),
                                                      scheduled=True, allow_mail=True), 'awaiting-readback')
                        self.assertEqual(layouts, [False, True])
                    else:
                        self.run_intake(work, incoming, publish)
                self.assert_published(publish, work, incoming)
                after = publish.reopen()
                if replay:
                    self.assertEqual(after.registry['venues'][self.venue]['maps_point_approvals'][0]['google_address'],
                                     ORIGINAL_PLACE.address)
                    with patch('bass_maps_owner_pin.verify_pin_only',
                               side_effect=lambda row, loc, site: verify_pin_only(
                                   row, loc, site, browser=renderer(after.bundle, layouts))):
                        self.assertEqual(owner.review(after, ISSUE, provider(PLACE), forbidden, DAY + timedelta(days=2),
                                                      scheduled=True), 'closed')
                    state = read_journal(after.api.issues[ISSUE], after.api.comments[ISSUE], self.venue)
                    self.assertTrue(state['pin_review'])
                    self.assertFalse(state['google_material_hold'])
                    self.assertEqual(state['fields']['postal_directions'], 'owner_retained')
                    self.assertEqual(state['fields']['maps_point'], 'exact_visitor_readback')
                key = receipt_key(incoming['issue'], comment)
                self.assertEqual(receipts(after.api.comments[ISSUE])['public', key], CANDIDATE)
                self.assertEqual(after.api.issues[ISSUE]['state_reason'], 'completed')
                writes = deepcopy(after.api.mutations)
                if replay:
                    self.assertEqual(consume(after, dict(stale, head=CANDIDATE), provider(PLACE)),
                                     'interpretation-original-held')
                self.assertEqual(replay_maps(after, ISSUE, comment['id'], provider(PLACE), forbidden, DAY),
                                 'already-recorded')
                self.assertEqual(after.api.mutations, writes)
                self.assertEqual(layouts, [False, True] * (2 if replay else 1))

    def test_existing_cid_created_and_pending_replay(self):
        root = self.path / 'existing-cid'
        venue = make_release(root, existing_cid=True, street='Sample Road')
        for replay in (False, True):
            with self.subTest(replay=replay):
                work = seed_existing_cid(root, venue)
                incoming = event(work, 'Please use 51.1234567, -2.1234567.' if replay else BARE_REPLY)
                reply = incoming['comment']
                if replay:
                    self.pending(work, reply)
                    queued = work.api.comments[ISSUE][-1]
                    queued.update(node_id='fictional_pending', performed_via_github_app=deepcopy(APP))
                    work.api.direct_without_client_id.add(queued['id'])
                    self.assertTrue(exact_bot(work, work.api.issues[ISSUE], queued))
                    self.assertEqual(self.run_event(work, incoming), 'explicit-pin-binding-held')
                found = owner.context(work, ISSUE)
                saved = found[1]['google_primary']['panels'][0]
                place = replace(CID_PLACE, address=CID_PLACE.address + (', UK' if replay else ', United Kingdom'))
                promotion = Promotion(work, self.path / f'cid-{replay}')
                layouts = []
                with patch('bass_maps_interpretation.capture_named', side_effect=forbidden), \
                        patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                            row, loc, site, browser=renderer(promotion.reopen().bundle, layouts))):
                    if replay:
                        result = replay_maps(work, ISSUE, reply['id'], provider(place), promotion, DAY)
                    else:
                        self.run_intake(work, incoming, promotion, place=place)
                        result = 'closed'
                check_rehearsal(promotion, work, found, reply, saved, result, layouts)
                live = promotion.reopen()
                state = read_journal(live.api.issues[ISSUE], live.api.comments[ISSUE], venue)
                self.assertEqual(state['fields']['postal_directions'], 'owner_retained')
                self.assertEqual(state['fields']['maps_point'], 'exact_visitor_readback')
                failed_layouts = []
                with self.assertRaisesRegex(MapsHold, 'public-pin-only-cid-mismatch'):
                    verify_pin_only(found[3], live.bundle['locations'][venue], 'https://example.invalid/',
                                    browser=renderer(live.bundle, failed_layouts, fail=True))
                self.assertEqual(failed_layouts, [False, True])
                if replay:
                    self.assertEqual(live.registry['venues'][venue]['maps_point_approvals'][-1]['owner_pin']['pending'],
                                     digest(comment_proof(queued)))
                if not replay:
                    self.assertIsNone(pending(live.api.comments[ISSUE], reply, receipt_key(found[0], reply)))
                self.assertFalse(any(job[2] for job in jobs(live, True)))

    def test_registered_alias_and_unnumbered_panel_after_inbox_refresh(self):
        place = replace(CID_PLACE, title='The Example Arms (by Example!)',
                        address=f'Sample Rd, {TOWN} {PRINTED}', lat=51.1236)
        root = self.path / 'registered-alias'
        venue = make_release(root, existing_cid=True, street='7-5 Sample Rd.', matched_name=place.title,
                             fallback_override=True)
        work = seed_existing_cid(root, venue, place=place)
        case = work.api.issues[ISSUE]
        rendered = dict(title=case['title'], body=case['body'])
        case.update(original_issue(case))
        incoming = event(work, f'Use {place.lat}, {place.lng} as the pin')
        case.update(rendered)
        found = owner.context(work, ISSUE)
        panel, = found[1]['google_primary']['panels']
        override_path = root / OVERRIDES
        overrides = read_json(override_path)
        parent_blob = override_path.read_bytes()

        def original_override(head, path):
            self.assertEqual((head, path), (work.head, OVERRIDES))
            return parent_blob

        self.enterContext(patch('bass_maps_owner_pin._git_bytes', side_effect=original_override))
        key = venue_key(found[3])
        for change in ({'previous_source': 'manual'}, {'previous_lat': SAVED['lat']},
                       {'lat': SAVED['lat'] + .00001}, {'previous_difference_metres': 2.5},
                       {'checked_at': '2026-02-31'},
                       {'audit_reason': 'existing_pin_over_50m_from_matching_venue'}, {'operator': 'manual'}):
            modified = dict(overrides['venues'][key], **change)
            write_json(root / OVERRIDES, dict(overrides, venues={key: modified}))
            self.assertEqual(self.run_event(work, incoming, place=place), 'explicit-pin-evidence-held')
        unrelated = dict(overrides, venues={**overrides['venues'], 'another venue': overrides['venues'][key]})
        write_json(override_path, unrelated)
        self.assertEqual(self.run_event(work, incoming, place=place), 'explicit-pin-evidence-held')
        # A retired working tree supplies no substitute for an invalid committed override.
        manual = dict(overrides, venues={key: dict(overrides['venues'][key], previous_source='manual')})
        write_json(override_path, dict(overrides, venues={}))
        with patch('bass_maps_owner_pin._git_bytes', return_value=json.dumps(manual).encode()):
            self.assertEqual(self.run_event(work, incoming, place=place), 'explicit-pin-evidence-held')
        write_json(override_path, overrides)
        promotion = Promotion(work, self.path / 'alias-release')
        layouts = []
        with patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                row, loc, site, browser=renderer(promotion.reopen().bundle, layouts))):
            self.run_intake(work, incoming, promotion, place=place)
        check_rehearsal(promotion, work, found, incoming['comment'], panel, 'closed', layouts)

    def test_existing_cid_directions_and_point_guards(self):
        for index, (street, retained, reply, change) in enumerate((
            ('Sample Road', False, BARE_REPLY, None),
            ('18 Sample Road', True, BARE_REPLY, None),
            ('Sample Road North', True, BARE_REPLY, None),
            ('Unit 4 Sample Road', True, BARE_REPLY, None),
            ('Sample Road, Other Town', True, BARE_REPLY, None),
            ('Sample Road', True, 'Use -2.1234567, 51.1234567', None),
            ('Sample Road', True, BARE_REPLY, 'review_only'),
            ('Sample Road', True, BARE_REPLY, 'postal_directions'),
        )):
            with self.subTest(street=street, retained=retained, reply=reply, change=change):
                root = self.path / f'held-{index}'
                venue = make_release(root, existing_cid=True, street=street)
                work = seed_existing_cid(root, venue, retained=retained)
                if change:
                    found = owner.context(work, ISSUE)
                    question = deepcopy(found[1]['question'])
                    if change == 'review_only':
                        question['proposal']['review_only'] = True
                    else:
                        question['field'] = change
                    owner.update(work, found, question=question)
                incoming = event(work, reply)
                writes = deepcopy(work.api.mutations)
                self.assertEqual(owner.review(work, ISSUE, forbidden, forbidden, DAY, event=incoming),
                                 'explicit-pin-evidence-held')
                self.assertEqual(work.api.mutations, writes)

    def test_other_open_field_survives_and_shows_no_interpretation_job(self):
        work = seed(self.root, self.venue, remaining=True)
        incoming = event(work, REPLY)
        self.pending(work, incoming['comment'])
        key = receipt_key(incoming['issue'], incoming['comment'])
        _, binding = pending(work.api.comments[ISSUE], incoming['comment'], key)
        publish = Promotion(work, self.path / 'candidate')
        with patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                row, loc, site, browser=renderer(publish.reopen().bundle, []))):
            self.assertEqual(replay_maps(work, ISSUE, incoming['comment']['id'], provider(PLACE), publish, DAY),
                             'publisher_review')
        after = publish.reopen()
        issue, state, comments, *_ = owner.context(after, ISSUE)
        self.assertEqual(state['direct_decision']['remaining'], ['maps_link'])
        self.assertEqual(issue['state'], 'open')
        presentation = present(issue, comments, after.bundle, after.registry)
        self.assertEqual(presentation['label'], 'Investigating')
        self.assertIn('review the remaining Maps details', presentation['title'])
        self.assertIn('Still open · visitor Maps link.', presentation['body'].split('<details>', 1)[0])
        self.assertTrue(all(result is None for _, _, result in jobs(after, True)))
        writes = deepcopy(after.api.mutations)
        # An older collector can still submit stale work on an open issue. The
        # protected consumer must refuse it before it can post another question.
        self.assertEqual(after.consume(dict(v=1, issue=ISSUE, comment=incoming['comment']['id'],
                                            hash=body_hash(incoming['comment']['body']), head=CANDIDATE,
                                            evidence=binding, intent={'action': 'maps-ai-hold', 'reason': 'stale'}),
                                       provider(PLACE), forbidden), 'interpretation-original-held')
        self.assertEqual(replay_maps(after, ISSUE, incoming['comment']['id'], provider(PLACE), forbidden, DAY),
                         'already-recorded')
        self.assertEqual(writes, after.api.mutations)

    def test_pending_requires_the_exact_historical_release_and_authentic_tickets(self):
        for scenario in ('tree', 'public-template', 'ancestry', 'edited-pending', 'tampered-pending', 'issue',
                         'edited-reply', 'retraction', 'changed-observation', 'ambiguous-author', 'existing-result'):
            with self.subTest(scenario=scenario):
                work = seed(self.root, self.venue)
                incoming = event(work, REPLY)
                comment = incoming['comment']
                self.pending(work, comment)
                queued = work.api.comments[ISSUE][-1]
                if scenario == 'tree':
                    patch('bass_maps_owner_pin._git_bytes',
                          side_effect=lambda sha, path: self.assets[path] if sha == HEAD else b'changed').start()
                elif scenario == 'public-template':
                    patch('bass_maps_owner_pin._git_bytes', side_effect=lambda sha, path: (
                        sha.encode() if path == 'index.html' else self.assets[path])).start()
                elif scenario == 'ancestry':
                    patch('bass_maps_owner_pin.run', return_value=SimpleNamespace(returncode=1)).start()
                elif scenario == 'edited-pending':
                    work.api.edited.add(queued['id'])
                elif scenario == 'tampered-pending':
                    queued['body'] = 'Changed text\n\n' + queued['body'].splitlines()[-1]
                elif scenario == 'issue':
                    work.api.issues[ISSUE]['title'] += ' changed'
                elif scenario == 'edited-reply':
                    work.api.edited.add(comment['id'])
                elif scenario == 'retraction':
                    event(work, 'I withdraw that pin choice.')
                elif scenario == 'changed-observation':
                    found = owner.context(work, ISSUE)
                    owner.update(work, found, google_primary=dict(found[1]['google_primary'], reasons=['Different']))
                elif scenario == 'ambiguous-author':
                    event(work, 'Retraction')
                    work.api.comments[ISSUE][-1]['performed_via_github_app'] = {'id': 123}
                elif scenario == 'existing-result':
                    found = owner.context(work, ISSUE)
                    thread = named_thread(work, found, comment)
                    _, binding = pending(found[2], comment, thread.key)
                    work.api.request('POST', f'/{ISSUE}/comments', {'body': audit(thread, binding, 'clarify', 'Existing outcome.')})
                writes = deepcopy(work.api.mutations)
                self.assertIn(replay_maps(work, ISSUE, comment['id'], provider(PLACE), forbidden, DAY),
                              {'explicit-pin-binding-held', 'explicit-pin-evidence-held', 'explicit-pin-original-held',
                               'ineligible-maps-reply'})
                self.assertEqual(writes, work.api.mutations)

    def test_exact_decimal_and_unsupported_evidence_holds(self):
        for reply in ('Maybe use 51.1234567, -2.1234567 as pin location',
                      'Use 51.1234567, -2.1234567 as pin location if confirmed',
                      'Do not use 51.1234567, -2.1234567 as pin location',
                      '> ' + REPLY, '`' + REPLY + '`', REPLY + ' or 51.1234, -2.1222',
                      '51.1234567, -2.1234567', REPLY + ' and change the postcode'):
            with self.subTest(reply=reply):
                self.assertIsNone(coordinates(reply))
                work = seed(self.root, self.venue)
                self.assertEqual(self.run_event(work, event(work, reply)), 'interpretation-pending')
        for scenario in ('different-point', 'rounded-point', 'unretained-postcode', 'different-panel', 'different-cid',
                         'different-address', 'different-country-tail', 'different-stamp', 'other-pin-hold', 'override', 'protected-point',
                         'duplicate'):
            with self.subTest(scenario=scenario):
                work = seed(self.root, self.venue, retain=scenario != 'unretained-postcode',
                            pin_review=scenario in ('different-stamp', 'other-pin-hold'),
                            hold='Another conflict.' if scenario == 'other-pin-hold' else DIRECTORY_ADDRESS_HOLD)
                text, place = REPLY, PLACE
                if scenario == 'different-point':
                    text = REPLY.replace('51.1234567', '51.1234599')
                elif scenario == 'rounded-point':
                    text = REPLY.replace('51.1234567', '51.123457')
                elif scenario == 'different-panel':
                    place = NamedPlace(PLACE.cid, PLACE.title, PLACE.address, PLACE.lat + 0.00001, PLACE.lng, '')
                elif scenario == 'different-cid':
                    place = replace(PLACE, cid='323')
                elif scenario == 'different-address':
                    place = replace(PLACE, address=PLACE.address.replace('17 Sample Road', '19 Sample Road'))
                elif scenario == 'different-country-tail':
                    place = replace(PLACE, address=PLACE.address + ', UK')
                elif scenario == 'different-stamp':
                    found = owner.context(work, ISSUE)
                    owner.update(work, found, pin_review=dict(found[1]['pin_review'], fingerprint='f' * 64))
                elif scenario == 'override':
                    path = self.root / 'venue-coordinate-overrides.json'
                    row = next(row for row in work.bundle['rows'] if row['venue_id'] == self.venue)
                    write_json(path, {'venues': {venue_key(row): SAVED}})
                    self.addCleanup(path.write_bytes, self.assets[path.name])
                elif scenario == 'protected-point':
                    work.bundle['locations'][self.venue]['premises_precision'] = 'site'
                with patch('bass_pin_review.open_duplicate_case', return_value=scenario == 'duplicate'):
                    self.assertEqual(self.run_event(work, event(work, text), place=place), 'explicit-pin-evidence-held')
                if scenario == 'override':
                    path.write_bytes(self.assets[path.name])


class SitePinTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.addCleanup(patch.stopall)
        self.path = Path(temporary.name)
        patch('tempfile.tempdir', temporary.name).start()

    def seed(self, name, *, automated=False):
        root = self.path / name
        street = STREET if automated else '123 - 125 Sample Road'
        venue = make_release(root, existing_cid=True, street=street, site=True, automated_override=automated)
        api = PinFixtureApi([], {}, ISSUE)
        api.clock, api.commit = TIME, HEAD
        work = fixture_work(api, root)
        producer = PinCases(work, dict(source_commit=HEAD, release_id=work.bundle['release_id']), write=True,
                            allow_mail=False)
        row, location = producer.rows[venue], work.bundle['locations'][venue]
        place = replace(CID_PLACE, title='Example Arms Public House' if automated else CID_PLACE.title,
                        address=f'{street}, Fictionville {PRINTED}')
        details = panel_details(place)
        binding = owner.signatures(row, location)['binding_signature']
        fingerprint = digest([binding, location['google_listing'], location['directions_address'], details, None, 'gap', None])
        result = dict(panel=details, status='gap', at=STAMP, metres=distance_metres(location, place.point))
        self.assertEqual(producer.create((venue, 'named-listing'), row, location, fingerprint, producer.report(result, None)), ISSUE)
        issue = api.issues[ISSUE]
        api.request('POST', f'/{ISSUE}/comments', {'body': (
            f'<!-- bass-maps-audit-evidence:v1:{venue}:named-listing:{fingerprint} -->\n'
            f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{venue}:named-listing -->')})
        found = owner.context(work, ISSUE)
        generation = digest(['pin-review', binding, fingerprint])
        question = owner.make_question((found[0], dict(found[1], generation=generation), *found[2:]), 'maps_point',
                                       observation=dict(panel=details, at=STAMP))
        report = owner.primary_report(found, [details], [], 'owner_question', ['Fictional site marker comparison.'])
        report['at'] = STAMP
        fields = dict(directory_postcode='source_preserved', maps_link='evidence_retained', maps_name='primary_agrees',
                      maps_point='checked_marker_disagreement', postal_directions='source_preserved')
        owner.update(work, found, status='owner_question', question=question, google_primary=report, fields=fields,
                     generation=generation, pin_review=dict(fingerprint=fingerprint, link=place.cid),
                     google_material_hold=True)
        reply = event(work, f'approve suggested pin {place.lat}, {place.lng}')['comment']
        historical = deepcopy(work.bundle)
        historical['release_id'] = 'b' * 64
        other = next(identifier for identifier in historical['locations'] if identifier != venue)
        historical['locations'][other]['lat'] += .001
        current = work.bundle
        work.head = api.commit = OLD
        work.bundle = historical
        found = owner.context(work, ISSUE)
        thread = named_thread(work, found, reply)
        self.assertEqual(capture(work, thread), 'interpretation-pending')
        found = owner.context(work, ISSUE)
        _, proof = pending(found[2], reply, thread.key)
        api.request('POST', f'/{ISSUE}/comments', {'body': audit(
            thread, proof, 'stale', 'The case changed before interpretation could be applied. No change made. '
            'Please confirm what you want for the current listing.')})
        work.head = api.commit = HEAD
        work.bundle = current
        historical_files = {'directory-release.json': json.dumps(historical).encode(),
                            'venue-registry.json': (root / 'venue-registry.json').read_bytes(),
                            OVERRIDES: (root / OVERRIDES).read_bytes()}

        def blobs(sha, path):
            self.assertIn(sha, (OLD, HEAD))
            if sha == OLD and path in historical_files:
                return historical_files[path]
            return b'fictional index' if path == 'index.html' else (root / path).read_bytes()

        patch('bass_maps_interpretation._git_bytes', side_effect=blobs).start()
        patch('bass_maps_interpretation.run', return_value=SimpleNamespace(returncode=0)).start()
        patch('bass_maps_owner_pin._git_bytes', side_effect=blobs).start()
        return work, reply, place, historical_files

    def test_site_replay_preserves_precision_and_retires_only_the_matching_override(self):
        for automated in (False, True):
            with self.subTest(automated=automated):
                work, reply, place, _ = self.seed(str(automated), automated=automated)
                found = owner.context(work, ISSUE)
                promotion = Promotion(work, self.path / f'candidate-{automated}', public=False)
                layouts = []
                fresh = replace(place, address=place.address + ', United Kingdom')
                reader = provider(fresh, expected_cid=place.cid)
                with patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                        row, loc, site, browser=renderer(promotion.reopen().bundle, layouts))):
                    self.assertEqual(replay_maps(work, ISSUE, reply['id'], reader, promotion, DAY), 'awaiting-readback')
                    promotion.public = True
                    live = promotion.reopen()
                    state = owner.context(live, ISSUE)[1]
                    run_day = date.fromisoformat(state['readback_failure']['retry_on'])
                    result = owner.recover(live, ISSUE, today=run_day)
                check_rehearsal(promotion, work, found, reply, panel_details(place), result, layouts)
                self.assertIn(OVERRIDES, MUTABLE)
                if automated:
                    with self.assertRaises(ValueError):
                        verify_candidate(work.root, live.root, ('maps-audit', found[3]['venue_id'], None),
                                         'maps-point', found[3]['venue_id'])

    def test_site_pending_and_identity_guards(self):
        for scenario in ('edited-stale', 'duplicate-stale', 'competing-result', 'override-changed', 'wrong-title',
                         'wrong-number', 'no-identity', 'duplicate-cid'):
            with self.subTest(scenario=scenario):
                work, reply, place, historical = self.seed(scenario, automated=True)
                found = owner.context(work, ISSUE)
                _, _, comments, row, location, entry = found
                if scenario == 'edited-stale':
                    work.api.edited.add(comments[-1]['id'])
                elif scenario == 'duplicate-stale':
                    work.api.request('POST', f'/{ISSUE}/comments', {'body': comments[-1]['body']})
                elif scenario == 'competing-result':
                    thread = named_thread(work, found, reply)
                    _, binding = pending(comments, reply, thread.key)
                    work.api.request('POST', f'/{ISSUE}/comments', {'body': audit(thread, binding, 'retained', 'Recorded.')})
                elif scenario == 'override-changed':
                    historical[OVERRIDES] = b'{"venues": {}}'
                elif scenario == 'wrong-title':
                    entry['google_listing']['matched_name'] = 'Conflicting title'
                elif scenario == 'wrong-number':
                    work.bundle['locations'][row['venue_id']]['directions_address'] = dict(location['directions_address'],
                                                                                           street='71 Sample Road')
                elif scenario == 'no-identity':
                    del entry['google_identity_review']
                elif scenario == 'duplicate-cid':
                    other = next(key for key in work.registry['venues'] if key != row['venue_id'])
                    work.registry['venues'][other]['google_listing'] = {'maps_url': place.link}
                self.assertIn(replay_maps(work, ISSUE, reply['id'], forbidden, forbidden, DAY),
                              ('explicit-pin-evidence-held', 'explicit-pin-binding-held'))

    def test_suggested_pin_requires_a_complete_coordinate_reply(self):
        text = 'approve suggested pin 51.1234567, -2.1234567'
        self.assertEqual(coordinates(text), coordinates(BARE_REPLY))
        for body in ('approve', f'do not {text}', f'"{text}"', f'{text}.', f'{text} if correct',
                     f'{text} and change the listing', f'{text}, 51.1234567, -2.1234567'):
            with self.subTest(body=body):
                self.assertIsNone(coordinates(body))


class ReviewedPinRetentionTests(unittest.TestCase):
    def seed(self, text='approve', *, queue=True, ordinary=False, remaining=False, change_question=None):
        fixture = direct_fixture.DirectOwnerTests()
        fixture.setUp()
        code = fixture.row['postcode']
        place = replace(PLACE, title=fixture.row['pub_name'], lat=51.5002, lng=-0.1,
                        address=f'{STREET}, {fixture.row["place_name"]} {code}')
        building_url = 'https://www.google.com/maps?q=51.5,-0.1'
        point = {axis: fixture.location[axis] for axis in ('lat', 'lng')}
        key = venue_key(fixture.row)
        fixture.entry.update(current_key=key, verified_pin=dict(
            point, premises_review=dict(venue_key=key, point=point, precision='building', building_url=building_url),
            evidence=[dict(source='reviewed-premises-location', url=building_url, reference_coordinate=point)]))
        fixture.location.update(premises_precision='building', google_listing={'maps_url': place.link},
                                directions_address={'street': STREET, 'postcode': code})
        fixture.binding = owner.signatures(fixture.row, fixture.location)['binding_signature']
        fixture.case[1] = fixture.binding
        fixture.boot()
        work, api = fixture.workflow, fixture.api
        work.head = api.commit = OLD
        work.public = Mock(return_value=True)
        found = owner.context(work, ISSUE)
        panel = panel_details(place)
        question = owner.make_question(found, 'maps_point', observation=dict(panel=panel, at=STAMP),
                                       reviewed_pin=None if ordinary else fixture.entry['verified_pin']['premises_review'])
        if change_question:
            change_question(question)
        fields = dict(found[1]['fields'], maps_point='checked_marker_disagreement', maps_name='primary_agrees',
                      maps_link='primary_agrees', postal_directions='check_directions' if remaining else 'primary_agrees')
        owner.update(work, found, status='owner_question', question=question, fields=fields,
                     google_material_hold=True, google_primary=owner.primary_report(
                         found, [panel], [], 'owner_question', ['Fictional marker comparison.']))
        reply_event = event(work, text)
        if queue:
            found = owner.context(work, ISSUE)
            self.assertEqual(capture(work, named_thread(work, found, reply_event['comment'])), 'interpretation-pending')
        api.mutations.clear()
        return work, reply_event, fields

    def advance(self, work):
        historical = {'directory-release.json': deepcopy(work.bundle), 'venue-registry.json': deepcopy(work.registry)}
        work.head = work.api.commit = HEAD
        work.bundle['release_id'] = 'b' * 64
        work.bundle['locations'][direct_fixture.SECOND]['lat'] = 51.4
        ancestry = Mock(return_value=SimpleNamespace(returncode=0))
        read = Mock(side_effect=lambda sha, path: json.dumps(historical[path]).encode() if sha == OLD else forbidden())
        return historical, ancestry, read

    def replay(self, work, incoming):
        return replay_maps(work, ISSUE, incoming['comment']['id'], None, forbidden, DAY)

    def test_real_issue_comment_route_and_repeat(self):
        from tests.test_maps_interpretation import Channel

        work, incoming, fields = self.seed(queue=False)
        channel = Channel(work, work.api)
        found = owner.context(work, ISSUE)
        self.assertIsNone(owner.scoped_reply('approve', found[1]['question']))
        self.assertEqual(owner.review(work, ISSUE, None, forbidden, DAY, scheduled=True), 'reply-scope-held')
        self.assertEqual(owner.handle_reply(work, found, incoming['comment'], None, forbidden, DAY),
                         'reviewed-pin-reply-held')
        self.assertEqual(work.api.mutations, [])
        before = deepcopy((work.bundle, work.registry))
        self.assertEqual(channel.intake(incoming), 'closed')
        assert_reviewed_retention(work, ISSUE, incoming['comment'], fields, before, 'closed')
        writes = deepcopy(work.api.mutations)
        self.assertEqual(channel.intake(incoming), 'already-recorded')
        self.assertEqual(work.api.mutations, writes)

    def test_scoped_replay_uses_original_release_and_drains_stale_collector(self):
        from tests.test_maps_interpretation import Channel

        work, incoming, fields = self.seed()
        _, ancestry, read = self.advance(work)
        reply = incoming['comment']
        found = owner.context(work, ISSUE)
        thread = named_thread(work, found, reply)
        _, proof = pending(found[2], reply, thread.key)
        self.assertNotEqual(evidence(work, thread, OLD), proof)
        self.assertEqual(owner.authenticated_reply(work, found), reply)
        self.assertEqual(owner.review(work, ISSUE, None, forbidden, DAY, scheduled=True), 'interpretation-held')
        _, result, job = next(jobs(work, True))
        self.assertEqual((result, job[0]['intent']), ('ready', {'action': 'maps-ai-hold', 'reason': 'stale'}))
        before = deepcopy((work.bundle, work.registry))
        with patch('bass_maps_interpretation.run', ancestry), patch('bass_maps_interpretation._git_bytes', read):
            self.assertEqual(Channel(work, work.api).intake(incoming), 'reviewed-pin-reply-held')
            self.assertEqual(work.api.mutations, [])
            self.assertEqual(self.replay(work, incoming), 'closed')
            assert_reviewed_retention(work, ISSUE, reply, fields, before, 'closed')
            writes = deepcopy(work.api.mutations)
            self.assertEqual(self.replay(work, incoming), 'ineligible-maps-reply')
            self.assertEqual(consume(work, job[0], forbidden), 'interpretation-recorded')
            self.assertTrue(all(item[2] is None for item in jobs(work, True)))
            self.assertEqual(work.api.mutations, writes)
        ancestry.assert_called_once_with(['git', 'merge-base', '--is-ancestor', OLD, HEAD], capture_output=True)
        self.assertEqual(read.call_count, 2)

    def test_other_unsettled_field_stays_open(self):
        work, incoming, fields = self.seed(remaining=True)
        before = deepcopy((work.bundle, work.registry))
        self.assertEqual(self.replay(work, incoming), 'publisher_review')
        assert_reviewed_retention(work, ISSUE, incoming['comment'], fields, before, 'publisher_review')
        self.assertEqual(list(jobs(work, True)), [(ISSUE, 'interpretation-recorded', None)])
        writes = deepcopy(work.api.mutations)
        self.assertEqual(self.replay(work, incoming), 'ineligible-maps-reply')
        self.assertEqual(work.api.mutations, writes)

    def test_pending_and_current_checks_fail_closed(self):
        guards = ('binding', 'ancestor', 'row', 'location', 'registry', 'edited-reply', 'edited-introduction',
                  'edited-pending', 'duplicate-pending', 'new-owner', 'new-outcome', 'publication')
        for guard in guards:
            with self.subTest(guard=guard):
                work, incoming, _ = self.seed()
                historical, ancestry, read = self.advance(work)
                venue = direct_fixture.VENUE
                api, reply = work.api, incoming['comment']
                comments = api.comments[ISSUE]
                introduction = owner.question_introduction(comments, owner.context(work, ISSUE)[1]['question'])
                if guard == 'binding':
                    historical['directory-release.json']['release_id'] = 'c' * 64
                if guard == 'ancestor':
                    ancestry.return_value.returncode = 1
                if guard == 'row':
                    historical['directory-release.json']['rows'][0]['pub_name'] = 'Changed'
                if guard == 'location':
                    historical['directory-release.json']['locations'][venue]['lat'] -= 0.01
                if guard == 'registry':
                    historical['venue-registry.json']['venues'][venue]['extra'] = True
                if guard.startswith('edited-'):
                    api.edited.add({'edited-reply': reply, 'edited-introduction': introduction,
                                    'edited-pending': comments[-1]}[guard]['id'])
                if guard == 'duplicate-pending':
                    api.request('POST', f'/{ISSUE}/comments', {'body': comments[-1]['body']})
                if guard == 'new-owner':
                    api.inject('Please wait')
                if guard == 'new-outcome':
                    found = owner.context(work, ISSUE)
                    thread = named_thread(work, found, reply)
                    _, proof = pending(found[2], reply, thread.key)
                    api.request('POST', f'/{ISSUE}/comments', {'body': audit(thread, proof, 'stale', 'Fictional outcome.')})
                if guard == 'publication':
                    work.public.return_value = False
                api.mutations.clear()
                with patch('bass_maps_interpretation.run', ancestry), patch('bass_maps_interpretation._git_bytes', read):
                    self.assertIn(self.replay(work, incoming), {'reviewed-pin-reply-held',
                                                                'ineligible-maps-reply', 'awaiting-readback'})
                self.assertEqual(api.mutations, [])

    def test_ordinary_comparison_and_other_replies_keep_existing_routing(self):
        from tests.test_maps_interpretation import Channel

        for ordinary, text, expected in ((True, 'approve', 'interpretation-pending'),
                                         (False, 'approve, but move the pin', 'interpretation-pending'),
                                         (False, 'I do not approve', 'interpretation-pending'),
                                         (False, 'request pin review', 'clarification-recorded')):
            with self.subTest(ordinary=ordinary, text=text):
                work, incoming, _ = self.seed(text, queue=False, ordinary=ordinary)
                self.assertEqual(Channel(work, work.api).intake(incoming), expected)
                self.assertIsNone(owner.context(work, ISSUE)[1].get('last_owner_disposition'))
        work, incoming, _ = self.seed(queue=False, change_question=lambda question: question.update(
            text=question['text'].replace('I recommend keeping', 'I recommend moving')))
        self.assertEqual(Channel(work, work.api).intake(incoming), 'reviewed-pin-reply-held')
        self.assertEqual(work.api.mutations, [])


def assert_reviewed_retention(work, number, reply, fields, before, result):
    api = work.api
    issue, comments = api.issues[number], api.comments[number]
    venue = owner.candidates(api, include_closed=True)[number]
    state = read_journal(issue, comments, venue)
    decision = state['last_owner_disposition']
    retained = [item for item in comments if 'Before and after are identical.' in item['body']]
    closed = result == 'closed'
    assert state['fields'] == dict(fields, maps_point='owner_retained')
    assert decision == dict(owner=receipt_key(issue, reply), field='maps_point', action='retained', url=reply['html_url'])
    assert state['maps_ai_result']['intent'] == owner.REVIEWED_PIN_RETAIN
    assert (work.bundle, work.registry) == before
    assert len(retained) == 1 and reply['html_url'] in retained[0]['body']
    assert [method for method, *_ in api.mutations] == (['POST', 'PATCH', 'POST'] if closed else ['POST'])
    assert issue['state'] == ('closed' if closed else 'open')
    if closed:
        assert issue['state_reason'] == 'completed' and 'GitHub readback verified closure' in comments[-1]['body']


def check_rehearsal(promotion, work, found, reply, panel, result, layouts, *, attempts=1):
    issue, _, _, row, location, entry = found
    number, venue = issue['number'], row['venue_id']
    if (result != 'closed' or promotion.calls != attempts or promotion.rechecked != attempts or layouts != [False, True]):
        raise AssertionError('Expected one revalidated pin candidate and completed desktop and mobile readback')
    live = promotion.reopen()
    checked_issue = live.api.issues[number]
    comments = live.api.comments[number]
    state = read_journal(checked_issue, comments, venue)
    key = receipt_key(issue, reply)
    stages = [(kind, sha) for comment in comments if bot(comment.get('user'))
              for kind, receipt, sha in RECEIPT.findall(comment['body'])
              if receipt == key and kind in ('staged', 'public')]
    if ((checked_issue['state'], checked_issue.get('state_reason')) != ('closed', 'completed')
            or not bot(checked_issue.get('closed_by')) or state.get('status') != 'complete'
            or state.get('last_owner_disposition') != dict(owner=key, field='maps_point', action='published',
                                                           url=reply['html_url'])
            or stages != [('staged', promotion.candidate), ('public', promotion.candidate)]):
        raise AssertionError('The original pin receipt or completed closure is missing')
    new_entry = live.registry['venues'][venue]
    history = entry.get('maps_point_approvals', [])
    approvals = new_entry.get('maps_point_approvals', [])
    if len(approvals) != len(history) + 1:
        raise AssertionError('Expected one appended pin approval')
    approval = approvals[-1]
    site = location.get('premises_precision') == 'site'
    if site or 'previous_override' in approval:
        prior = read_json(work.root / OVERRIDES)
        key = venue_key(row)
        override = prior['venues'].get(key)
        expected = dict(prior, venues={name: record for name, record in prior['venues'].items() if name != key})
        if ('previous_override' not in approval or approval['previous_override'] != override
                or json.loads(promotion.assets[OVERRIDES]) != expected
                or (key not in prior['venues'] and promotion.assets[OVERRIDES] != (work.root / OVERRIDES).read_bytes())):
            raise AssertionError('The exact previous automated override must be archived and only that key retired')
    expect_pin = dict(location, **panel['marker'], checked_at=approval['checked_at'])
    bundle = dict(work.bundle, release_id=live.bundle['release_id'],
                  locations=dict(work.bundle['locations'], **{venue: expect_pin}))
    registry = dict(work.registry, location_review=live.registry['location_review'],
                    venues=dict(work.registry['venues'], **{venue: new_entry}))
    entry_expected = dict(entry, verified_pin=new_entry['verified_pin'], maps_point_approvals=[*history, approval])
    if (live.bundle != bundle or live.registry != registry or new_entry != entry_expected
            or approval['review_url'] != reply['html_url'] or approval['comment_id'] != reply['id']
            or approval['google_point'] != panel['marker'] or approval['google_address'] != panel['address']
            or approval['source_url'] != panel['link'] or approval['previous_pin'] != entry['verified_pin']
            or live.bundle['release_id'] == work.bundle['release_id']
            or any(promotion.assets[name] != (work.root / name).read_bytes()
                   for name in (*RELEASE_FILES, *EXTRAS) if not ('previous_override' in approval and name == OVERRIDES) and name not in {
                       'venue-registry.json', 'directory-release.json', 'venue-coordinates.json',
                       'coordinate-verification.json', 'location-review.json'})):
        raise AssertionError('The candidate differs from the approved point or changes another release field')
    if location.get('google_listing'):
        pin = new_entry['verified_pin']
        if (approval['google_link'] != location['google_listing']
                or approval['previous_directions'] != location['directions_address']
                or pin['evidence'][:-1] != entry['verified_pin']['evidence']
                or (not site and 'premises_review' in pin)
                or state['fields']['postal_directions'] != ('source_preserved' if site else 'owner_retained')):
            raise AssertionError('The saved CID, retained directions or archived reference evidence changed')
        if site:
            expected_review = dict(venue_key=venue_key(row), precision='site', point=panel['marker'],
                                   sources=[panel['link']], checked_at=approval['checked_at'],
                                   basis='The owner approved the checked Maps business marker for the previously reviewed site.')
            expected_pin = dict(entry['verified_pin'], **panel['marker'], source='owner-reviewed-google-maps',
                                premises_review=expected_review, evidence=pin['evidence'])
            if (pin != expected_pin or len(pin['evidence']) != len(entry['verified_pin']['evidence']) + 1
                    or pin['evidence'][-1]['reference_coordinate'] != panel['marker']
                    or pin['evidence'][-1]['review_url'] != reply['html_url']
                    or pin['evidence'][-1]['provider_premises_id'] != panel['cid']):
                raise AssertionError('The approved site precision or archived premises evidence changed')
        with TemporaryDirectory() as temporary:
            rebuilt = Path(temporary) / 'rebuilt'
            candidate = Path(temporary) / 'source.csv'
            pdf = live.root / 'latest-bass-directory.pdf'
            write_rows(candidate, [listing_fields(item) for item in parse_pdf_rows(PdfReader(str(pdf)))])
            report = stage_import(candidate, live.root, rebuilt, check_sources=False, cached_postcodes_only=True)
            if not report['valid']:
                raise AssertionError(f'Offline reimport failed: {report["errors"]}')
            imported = read_json(rebuilt / 'venue-registry.json')
            if (imported['venues'][venue] != new_entry or
                    read_json(rebuilt / 'directory-release.json')['locations'][venue] != expect_pin):
                raise AssertionError('Reimport changed the pin, reference precision, directions or destination')
            if not new_entry.get('google_priority_pending') and targets(
                    [row], imported, live.bundle['rows'], DAY, previous_registry=live.registry):
                raise AssertionError('The same CID was queued again solely because the approved pin moved')
        errors = validate_release(live.root, work.root)
        if errors:
            raise AssertionError(f'Candidate release validation failed: {errors}')
    before = deepcopy(live.api.mutations)
    if (replay_maps(live, number, reply['id'], forbidden, forbidden, DAY) != 'already-recorded'
            or live.api.mutations != before or promotion.calls != attempts):
        raise AssertionError('Repeating the original caused a second publication or ticket write')


def saved_place(path):
    saved = read_json(path)
    place = NamedPlace(saved['cid'], saved['name'], saved['address'],
                       saved['marker']['lat'], saved['marker']['lng'], saved.get('place_id', ''))
    if panel_details(place, allow_country_suffix=True, allow_uk_suffix=True) != saved:
        raise ValueError('Supply the full structured checked panel')
    return place, saved


def rehearse_reviewed_retention(args, issues, comments):
    from tests.bass_acceptance import OfflineGuard

    if Path.cwd() != ROOT or not args.head or not re.fullmatch(r'[a-f0-9]{40}', args.head):
        raise ValueError('Run from the checkout root and supply its full current --head')
    api = ReplyApi(issues, comments, args.issue)
    api.edited.update(args.edited_comment)
    guard = OfflineGuard(ROOT / '.reviewed-pin-rehearsal-no-writes')
    guard.process = set()  # Git reads are permitted with remote transports disabled.
    sys.addaudithook(guard)
    try:
        with patch.dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1',
                        GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0'):
            api.commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
            shallow = subprocess.check_output(['git', 'rev-parse', '--is-shallow-repository'], text=True).strip()
            if api.commit != args.head or shallow != 'false':
                raise ValueError('Use a full clone checked out at the captured current head')
            with patch('venue_owner_workflow.public_assets_match',
                       side_effect=lambda assets: dict.fromkeys(assets, True)):
                work = workflow_at(api, api.commit)
                work.send = work.visitor = work.directions_visitor = forbidden
                found = owner.context(work, args.issue)
                reply = latest_owner(found[0], found[2]) if found else None
                if not reply or reply['id'] != args.comment:
                    raise ValueError('Supply an open case with the selected original owner reply')
                disk = public_snapshot()
                before = deepcopy((work.bundle, work.registry))
                first = replay_maps(work, args.issue, args.comment, None, forbidden, DAY)
                writes = deepcopy(api.mutations)
                repeat = replay_maps(work, args.issue, args.comment, None, forbidden, DAY)
                assert api.mutations == writes and public_snapshot() == disk and not guard.blocked
                print(json.dumps(dict(result=first, repeat=repeat, in_memory_ticket_writes=len(writes),
                                      public_verification='simulated', historical_git_reads='local')))
                if first not in ('closed', 'publisher_review') or repeat not in ('already-recorded', 'ineligible-maps-reply'):
                    return 1
                assert_reviewed_retention(work, args.issue, reply, found[1]['fields'], before, first)
                return 0
    finally:
        guard.active = False


def committed_rehearsal(work, found, reply, saved, fresh, temporary, guard):
    """Exercise real protected staging and recheck inside a disposable local clone."""
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('Committed rehearsal requires a clean source checkout')
    api = work.api
    parent = work.head
    number = found[0]['number']
    key = receipt_key(found[0], reply)
    venue = venue_key(found[3])
    clone = Path(temporary) / 'recheck'
    subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '--local', '--no-hardlinks',
                    '--no-checkout', str(ROOT), str(clone)], check=True, capture_output=True)
    os.chdir(clone)
    try:
        git('checkout', '--detach', parent)
        api.token = None
        attempts, checks, layouts = [], [], []
        pages_ready = True

        def public_assets(expected):
            return {path: pages_ready and value == _git_bytes(api.head(), path) for path, value in expected.items()}

        def promote(repository, token, execution, *, before_publish, owner_venue):
            nonlocal pages_ready
            candidate = git('rev-parse', 'HEAD')
            attempts.append(candidate)
            assert repository == REPOSITORY and owner_venue and token is None
            assert api.head() == parent == git('rev-parse', 'HEAD^')
            assert not git('status', '--porcelain', '--untracked-files=no')
            assert venue not in read_json(clone / OVERRIDES)['venues']
            assert receipts(api.comments[number])['staged', key] == candidate
            before_publish()
            checks.append(candidate)
            if len(attempts) == 1:
                raise InterruptedError('Offline interruption before promotion')
            assert candidate != attempts[0]
            api.commit = candidate
            pages_ready = False

        def publish_pending(**kwargs):
            assert kwargs['expected_commit'] == api.head()
            raise PagesReleaseError('Offline Pages readback pending')

        def primary(_row, _location, _entry, _registry, cid=None):
            assert cid == saved['cid']
            return fresh

        def publish(target, receipt, issue, payload, tag, case, row, scope, original, evidence, effect):
            assert issue == number and original == reply and receipt == key
            assert scope['previous_override'] == json.loads(_git_bytes(parent, OVERRIDES))['venues'][venue]
            assert baseline.authorize(payload, evidence=evidence)[2] == scope
            assert not baseline.authorize(dict(payload, head=OLD), evidence=evidence)
            return production_publish(baseline, {'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': str(len(attempts) + 1)},
                                      target, receipt, issue, payload, tag, case, row, scope, original, evidence, effect)

        with patch('venue_owner_workflow.public_assets_match', side_effect=public_assets), \
                patch('venue_owner_workflow.promote', side_effect=promote), \
                patch('venue_owner_workflow.publish_and_verify', side_effect=publish_pending):
            evidence = Evidence(opener=forbidden, primary=primary)
            baseline = workflow_at(api, parent)
            try:
                with patch.dict(os.environ, GIT_COMMITTER_DATE='2026-12-30T00:00:01Z'):
                    replay_maps(baseline, number, reply['id'], evidence, publish, DAY)
            except InterruptedError:
                pass
            except ValueError as error:
                print(json.dumps(dict(result='protected-recheck-rejected', error=str(error),
                                      staged=len(attempts), revalidated=len(checks))))
                return 1
            assert len(checks) == len(attempts) == 1 and api.head() == parent
            old_stage, = [deepcopy(item) for item in api.comments[number]
                          if ('staged', key, attempts[0]) in RECEIPT.findall(item['body'])]
            git('checkout', '--detach', parent)
            with patch.dict(os.environ, GIT_COMMITTER_DATE='2026-12-30T00:00:02Z'):
                result = replay_maps(baseline, number, reply['id'], evidence, publish, DAY)
            assert result == 'awaiting-readback' and checks == attempts and len(attempts) == 2
            new_stage, = [item for item in api.comments[number]
                          if ('staged', key, attempts[1]) in RECEIPT.findall(item['body'])]
            assert old_stage['id'] == new_stage['id'] and old_stage['updated_at'] != new_stage['updated_at']
            assert ('public', key) not in receipts(api.comments[number])
            pages_ready = True
            live = workflow_at(api, attempts[1])
            with patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                    row, loc, site, browser=renderer(live.bundle, layouts))):
                result = owner.recover(live, number, today=DAY + timedelta(days=1))
            promotion = SimpleNamespace(candidate=attempts[1], calls=len(attempts), rechecked=len(checks),
                                        assets={name: _git_bytes(attempts[1], name) for name in (*RELEASE_FILES, *EXTRAS)},
                                        reopen=lambda: live)
            check_rehearsal(promotion, work, found, reply, saved, result, layouts, attempts=2)
        assert not guard.blocked
        print(json.dumps(dict(result=result, staged=len(attempts), revalidated=len(checks), staged_receipt_replaced=True,
                              recovered=True, repeat='already-recorded', public_verification='simulated')))
        return 0
    finally:
        guard.active = False
        os.chdir(ROOT)


def rehearse(args):
    from tests.bass_acceptance import OfflineGuard

    issues, comments = load_fixture(args.issues, args.comments)
    if any(issue['comments'] != len(comments[str(issue['number'])]) for issue in issues):
        raise ValueError('Supply complete issue and comment captures')
    if args.committed_recheck and (not args.head or not args.panel or not args.fresh_panel):
        raise ValueError('Committed recheck requires the exact head and both panel captures')
    if not args.panel:
        return rehearse_reviewed_retention(args, issues, comments)
    api = PinFixtureApi(issues, comments, args.issue)
    api.clock = datetime.now(timezone.utc)
    api.edited.update(args.edited_comment)
    place, saved = saved_place(args.panel)
    fresh = saved_place(args.fresh_panel)[0] if args.fresh_panel else place

    def deny_network(name, values):
        if name.startswith('socket.'):
            raise AssertionError('Network is forbidden in the offline rehearsal')

    sys.addaudithook(deny_network)
    # Local Git object reads only. Prevent lazy fetch and all remote transports.
    with patch.dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1',
                    GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0'):
        api.commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        if args.head and args.head != api.commit:
            raise ValueError('The checkout must be the captured current head')
        work = fixture_work(api, ROOT)
        original = {name: (ROOT / name).read_bytes() for name in dict.fromkeys((*ASSETS, *ASSET_PATHS))}
        found = owner.context(work, args.issue)
        if not found or found[1].get('google_primary', {}).get('panels') != [saved]:
            raise AssertionError('The capture must contain the exact original observed panel')
        reply = latest_owner(found[0], found[2])
        if not reply or reply['id'] != args.comment:
            raise AssertionError('The capture must contain the latest original owner reply')
        with TemporaryDirectory(dir=ROOT) as temporary, patch('tempfile.tempdir', temporary):
            guard = OfflineGuard(Path(temporary))
            guard.process = set()  # Only the fixed Git reads and the local Node renderer can spawn.
            sys.addaudithook(guard)
            if args.committed_recheck:
                result = committed_rehearsal(work, found, reply, saved, fresh, temporary, guard)
                if original != {name: (ROOT / name).read_bytes() for name in original}:
                    raise AssertionError('Committed rehearsal modified the source checkout')
                return result
            promotion = Promotion(work, Path(temporary) / 'candidate')
            layouts = []

            def local_panel(_row, _location, _entry, _registry, cid=None):
                assert cid == saved['cid']
                return fresh

            holds = []

            def trace(frame, kind, value):
                module = frame.f_globals.get('__name__')
                if module not in {'bass_maps_owner_pin', 'venue_owner_candidate'}:
                    return None
                function = frame.f_code.co_name
                if ((kind == 'return' and function in {'scope', 'existing_cid_comparison', 'retained_directions'}
                     and not value) or (kind == 'exception' and function in {'pending_proof', 'fresh_panel', 'stage_owner_pin'})):
                    holds.append(f'{module}.{function}:{frame.f_lineno}')
                return trace

            with patch('bass_maps_owner_pin.verify_pin_only', side_effect=lambda row, loc, site: verify_pin_only(
                    row, loc, site, browser=renderer(promotion.reopen().bundle, layouts))):
                previous_trace = sys.gettrace()
                sys.settrace(trace)
                try:
                    result = replay_maps(work, args.issue, args.comment, Evidence(opener=forbidden, primary=local_panel),
                                         promotion, DAY)
                finally:
                    sys.settrace(previous_trace)
            if result != 'closed':
                print(json.dumps(dict(result=result, first_guard=next(iter(holds), None),
                                      staged=promotion.calls, revalidated=promotion.rechecked)))
                return 1
            check_rehearsal(promotion, work, found, reply, saved, result, layouts)
            if guard.blocked or original != {name: (ROOT / name).read_bytes() for name in original}:
                raise AssertionError('Offline rehearsal attempted a prohibited write')
            print(json.dumps(dict(result=result, staged=promotion.calls, revalidated=promotion.rechecked,
                                  repeat='already-recorded', in_memory_ticket_writes=len(api.mutations),
                                  public_verification='simulated', provider_verification='saved panel only')))
            return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path, required=True)
    parser.add_argument('--comments', type=Path, required=True)
    parser.add_argument('--panel', type=Path, help='Supply only for the coordinate-change rehearsal')
    parser.add_argument('--fresh-panel', type=Path)
    parser.add_argument('--issue', type=int, required=True)
    parser.add_argument('--comment', type=int, required=True)
    parser.add_argument('--head')
    parser.add_argument('--committed-recheck', action='store_true', help='Rehearse protected staging in a disposable local clone')
    parser.add_argument('--edited-comment', type=int, action='append', default=[])
    raise SystemExit(rehearse(parser.parse_args()))
