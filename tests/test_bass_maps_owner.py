"""Offline publisher acceptance on the original Maps thread and protected readback."""

import copy
from datetime import date
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bass_maps_followthrough import journal_comment, read_journal
from bass_maps_owner import authorize, review
from bass_maps_cases import payloads, project
from tests.test_bass_maps_cases import BREWERY, NOW, OWNER, STRANGER, MemoryIssues, build_projection, public_at, run
from venue_owner_evidence import EvidenceHold
from directory_release import read_json, read_rows
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage
from venue_owner_intent import body_hash, receipt_key
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import Workflow
from venue_review_cases import BOT


DAY = date(2026, 12, 12)
FSA = 'https://ratings.food.gov.uk/business/4321'
ADDRESS = {'street': '248 Slag Lane', 'postcode': 'WA3 2ED', 'address': '248 Slag Lane, Lowton, WA3 2ED',
           'source_url': FSA, 'corroborating_source_url': 'https://camra.org.uk/pubs/170979'}


class OwnerApi(MemoryIssues):
    owner = OWNER['login']
    hidden_edits = ()
    url = lambda self, number: self.issues[number]['html_url']

    def request(self, method, endpoint, payload=None):
        if method == 'GET' and endpoint.startswith('/comments/'):
            return copy.deepcopy(self.comments[int(endpoint.split('/')[-1]) - 1])
        return super().request(method, endpoint, payload)

    def unedited(self, reply):
        return reply['id'] not in self.hidden_edits


class MapsOwnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = public_at()
        cls.rams = next(row['venue_id'] for row in cls.public[1]['rows']
                        if row['pub_name'] == 'Rams Head' and row['postcode'] == 'WA3 2EY')

    def setUp(self):
        self.api = OwnerApi(self.public[0]['source_commit'])
        work = self.work = Workflow.__new__(Workflow)
        work.head, work.api, work.root = self.api.commit, self.api, Path('.')
        work.registry, work.bundle = copy.deepcopy((self.public[2], self.public[1]))
        self.sent, self.visits = [], []
        self.is_public = True
        work.public = lambda: self.is_public
        work.pages_retry = None
        work.binding_time = lambda _: '2026-12-12T00:00:00Z'
        work.send = lambda email: self.sent.append(email) or 'accepted'
        work.visitor = lambda *values: self.visits.append(values)
        work.directions_visitor = lambda *values: self.visits.append(values)
        work.effect_on_main = lambda *_: False
        self.evidence = SimpleNamespace(maps_address=lambda *args, **kwargs: ADDRESS)
        self.published = []

    def case(self, venue=None, *, fields=None, url=None, initial='publisher_review'):
        venue = venue or self.rams
        evidence = (venue, 'ambiguous') if url is None else (venue, 'identity_conflict', url)
        current, observations, status = build_projection(self.public, ids=[evidence])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        row = run(self.api, payload, self.public)['cases'][0]
        state = row['followup']
        self.number = row['issue']
        if initial == 'closed':
            issue = self.api.issues[self.number]
            issue.update(state='closed', state_reason='completed', closed_by=BOT)
        state = dict(state, status='complete' if initial == 'closed' else initial,
                     due=None, revision=state['revision'] + 1, fields=dict(state['fields'], **(fields or {})))
        self.api.add_comment(self.number, journal_comment(state), BOT)
        return payload

    def review(self, *, mail=False, date=DAY):
        return review(self.work, self.number, self.evidence,
                      lambda *args: self.published.append(args) or 'promoted', date, allow_mail=mail)

    def state(self):
        issue = self.api.issues[self.number]
        return read_journal(issue, self.api.comments, self.rams if self.rams in issue['body'] else BREWERY)

    def reply(self, text, user=OWNER):
        return self.api.add_comment(self.number, text, user)

    def test_one_specific_question_and_only_a_new_unedited_owner_reply(self):
        self.case()
        self.reply('Leave the directions address blank')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)
        self.assertIn(self.api.url(self.number), self.sent[0]['body'])
        self.assertIn('Use directions address: 248 Slag Lane, Lowton, WA3 2ED', self.sent[0]['body'])
        self.reply('Leave the directions address blank', STRANGER)
        count = len(self.api.writes)
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.api.writes), count)
        self.reply('Change the PDF postcode and move the pin.')
        self.assertEqual(self.review(mail=True), 'unrecognised-reply')
        writes = list(self.api.writes)
        self.assertEqual(self.review(mail=True), 'unrecognised-reply')
        self.assertEqual(writes, self.api.writes)
        retained = self.reply('Leave the directions address blank.')
        self.api.hidden_edits = (retained['id'],)
        self.assertEqual(self.review(), 'edited-reply-held')
        self.assertEqual(self.state()['fields']['postal_directions'], 'independent_postal_evidence_needed')
        self.api.hidden_edits = ()
        self.reply('Leave the directions address blank.')
        self.assertEqual(self.review(), 'publisher_review')
        self.assertEqual(self.state()['fields']['postal_directions'], 'owner_retained')
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.published)

    def test_superseded_payload_and_bounded_retry_after_evidence_failure(self):
        self.case()
        self.review()
        approved = self.reply(f'Use directions address: {ADDRESS["address"]}')
        question = self.state()['question']
        payload = dict(head=self.work.head, issue=self.number, comment=approved['id'], hash=body_hash(approved['body']),
                       evidence=question['id'], intent={'action': 'maps-directions'})
        self.assertIsNotNone(authorize(self.work, payload))
        self.reply('Stop, do not apply the address.')
        self.assertIsNone(authorize(self.work, payload))
        self.assertEqual(self.review(), 'unrecognised-reply')
        self.reply(f'Use directions address: {ADDRESS["address"]}')
        with patch('venue_owner_candidate.stage', side_effect=EvidenceHold('maps-address-authoritative-sources-disagree')) as stage:
            self.assertEqual(self.review(), 'evidence-retry-due')
            self.assertEqual(self.review(), 'evidence-retry-due')
            self.assertEqual(self.review(date=DAY.replace(day=13)), 'evidence-retry-due')
            self.assertEqual(self.review(date=DAY.replace(day=14)), 'awaiting-new-evidence')
            self.assertEqual(self.review(date=DAY.replace(day=15)), 'awaiting-new-evidence')
            self.assertEqual(stage.call_count, 3)
        self.assertFalse(self.published)
        self.assertEqual(self.api.issues[self.number]['state'], 'open')

    def test_protected_effect_awaits_public_bytes_then_retries_closure(self):
        payload = self.case(fields={'maps_link': 'owner_retained', 'maps_name': 'owner_retained',
                                    'maps_point': 'approved_saved_point'})
        self.review()
        reply = self.reply(f'Use directions address: {ADDRESS["address"]}')
        with patch('venue_owner_candidate.stage', return_value={'directions_address': ADDRESS}):
            self.assertEqual(self.review(), 'promoted')
        effect = self.published[0]
        self.assertEqual(effect[7]['action'], 'maps-directions')
        self.assertEqual(effect[6]['postcode'], 'WA3 2EY')
        key = receipt_key(self.api.issues[self.number], reply)
        self.work.record(self.number, 'staged', key, 'Candidate staged', 'c' * 40)
        self.work.effect_on_main = lambda candidate, tag, actual: actual == key and candidate == 'c' * 40
        place = self.work.bundle['locations'][self.rams]
        place['directions_address'] = {'street': ADDRESS['street'], 'postcode': ADDRESS['postcode'], 'owner_reviewed': True}
        self.work.registry['venues'][self.rams]['reviewed_postal_address'] = dict(
            place['directions_address'], review_url=reply['html_url'])
        self.is_public = False
        self.assertEqual(self.review(), 'awaiting-readback')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.is_public = True
        original = self.api.request

        def fail_patch(method, endpoint, payload=None):
            if method == 'PATCH':
                raise OSError('close failed before write')
            return original(method, endpoint, payload)

        with patch.object(self.api, 'request', side_effect=fail_patch), self.assertRaises(OSError):
            self.review(date=DAY.replace(day=13))
        self.assertEqual(self.state()['status'], 'complete')
        self.assertEqual(self.review(), 'closed')
        self.assertEqual(len(self.published), 1)
        self.assertEqual(place['directions_address']['postcode'], 'WA3 2ED')
        writes = list(self.api.writes)
        published = (self.public[0], self.work.bundle, self.work.registry)
        self.assertEqual(run(self.api, payload, published)['cases'][0]['disposition'], 'closed_identical')
        self.assertEqual(self.api.writes, writes)

    def test_saved_cid_and_navigable_panel_require_rendered_exact_visitor_readback(self):
        url = ('https://www.google.com/maps/place/1852+Bar+%26+Grill/@53,-2,17z/'
               'data=!1s0x487766e565a5b7cb:0x9aea924a288f3298!8m2!3d52.5817592!4d-1.1222952')
        self.case(BREWERY, url=url)
        self.evidence.maps_address = lambda *args: dict(ADDRESS, postcode='LE18 2DH', address='2 Station Road, LE18 2DH')
        self.evidence.maps_place = lambda *args: NamedPlace('11162895473596904088', '1852 Bar & Grill',
            '2 Station Road, LE18 2DH', 52.5817592, -1.1222952)
        self.work.visitor = lambda *args: (_ for _ in ()).throw(MapsHold('wrong rendered visitor destination'))
        self.assertEqual(self.review(), 'awaiting-original-owner-reply')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.assertNotEqual(self.state()['fields']['maps_link'], 'exact_visitor_readback')
        self.assertFalse(self.published)

    def test_failed_rendered_readbacks_require_another_original_disposition(self):
        self.case(fields={'maps_link': 'owner_retained', 'maps_name': 'owner_retained', 'maps_point': 'approved_saved_point'})
        self.review()
        reply = self.reply(f'Use directions address: {ADDRESS["address"]}')
        with patch('venue_owner_candidate.stage', return_value={'directions_address': ADDRESS}):
            self.assertEqual(self.review(), 'promoted')
        key = receipt_key(self.api.issues[self.number], reply)
        self.work.record(self.number, 'staged', key, 'Candidate staged', 'c' * 40)
        self.work.effect_on_main = lambda *args: True
        place = self.work.bundle['locations'][self.rams]
        place['directions_address'] = {'street': ADDRESS['street'], 'postcode': ADDRESS['postcode'], 'owner_reviewed': True}
        self.work.registry['venues'][self.rams]['reviewed_postal_address'] = dict(
            place['directions_address'], review_url=reply['html_url'])
        self.work.directions_visitor = lambda *args: (_ for _ in ()).throw(MapsHold('wrong rendered address'))
        self.assertEqual(self.review(), 'awaiting-readback')
        self.assertEqual(self.review(date=DAY.replace(day=13)), 'awaiting-readback')
        self.assertEqual(self.review(date=DAY.replace(day=14)), 'publisher-review-after-readback')
        self.assertEqual(self.review(date=DAY.replace(day=15)), 'awaiting-original-owner-reply')
        self.assertEqual(self.state()['fields']['postal_directions'], 'readback_needs_confirmation')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.reply('Keep the published directions.')
        self.assertEqual(self.review(date=DAY.replace(day=15)), 'retained-awaiting-readback')
        self.assertEqual(self.review(date=DAY.replace(day=16)), 'retained-awaiting-readback')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.work.directions_visitor = lambda *args: None
        self.assertEqual(self.review(date=DAY.replace(day=17)), 'closed')
        self.assertEqual(len(self.published), 1)

    def test_stage_directions_with_distinct_postcode_keeps_pdf_pin_and_link(self):
        self.case()
        self.review()
        reply = self.reply(f'Use directions address: {ADDRESS["address"]}')
        root = Path(__file__).resolve().parents[1]
        row = next(item for item in self.public[1]['rows'] if item['venue_id'] == self.rams)
        with tempfile.TemporaryDirectory() as temporary:
            source, target = Path(temporary) / 'base', Path(temporary) / 'draft'
            for name in (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json'):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.suffix == '.pdf':
                    shutil.copyfile(root / name, path)
                else:
                    path.write_text((root / name).read_text(encoding='utf-8'), encoding='utf-8', newline='\n')
            effect = stage(source, target, ('maps-audit', self.rams, None), None, row,
                           {'action': 'maps-directions', 'address': ADDRESS['address'], 'fsa_id': ''},
                           self.evidence, reply, OWNER['login'], date.today())
            old = self.public[1]['locations'][self.rams]
            updated = read_json(target / 'directory-release.json')['locations'][self.rams]
            self.assertEqual(updated, dict(old, **effect))
            self.assertEqual(updated['directions_address']['postcode'], 'WA3 2ED')
            self.assertEqual(updated['directions_address']['directory_postcode'], 'WA3 2EY')
            for name in ('pubs.csv', 'latest-bass-directory.pdf', 'ingestion-decisions.json', 'trading-notices.json'):
                self.assertEqual((target / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual(read_rows(target / 'pubs.csv'), read_rows(source / 'pubs.csv'))

    def test_material_comparison_reopens_only_the_automatically_closed_issue(self):
        payload = self.case(initial='closed')
        self.assertEqual(run(self.api, payload, self.public)['cases'][0]['disposition'], 'closed_identical')
        current, observations, status = build_projection(self.public, ids=[(self.rams, 'identity_conflict')])
        changed = next(payloads(current, status, project(current, observations, status, self.public)))
        result = run(self.api, changed, self.public)['cases'][0]
        self.assertEqual(result['issue'], self.number)
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        writes = list(self.api.writes)
        run(self.api, dict(changed, audit='f' * 32), self.public)
        self.assertEqual(self.api.writes, writes)
