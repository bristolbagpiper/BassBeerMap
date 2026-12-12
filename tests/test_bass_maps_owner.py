"""Offline publisher acceptance on the original Maps thread and protected readback."""

import copy
from datetime import date, datetime
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bass_maps_followthrough import journal_comment, read_journal
from bass_maps_owner import (MAX_CASES, RAMS_HEAD, RAMS_HEAD_CLARIFICATION, RAMS_HEAD_REPLY, authorize, context,
                             question_scope, reply_scope, review, update)
from bass_maps_cases import payloads, project
from tests.test_bass_maps_cases import BREWERY, NOW, OWNER, STRANGER, MemoryIssues, build_projection, public_at, run
from venue_owner_evidence import EvidenceHold
from directory_release import read_json, read_rows
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash, digest, receipt_key
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import Workflow, main, production_publish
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
            self.reads.append(endpoint)
            comment_id = int(endpoint.rsplit('/', 1)[-1])
            return copy.deepcopy(next(comment for comment in self.comments if comment['id'] == comment_id))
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
        def missing_place(*args):
            raise EvidenceHold('named-business-panel-missing-or-ambiguous')
        self.evidence.maps_place = missing_place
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

    def review(self, *, mail=False, date=DAY, notice_only=False, event=None):
        return review(self.work, self.number, self.evidence,
                      lambda *args: self.published.append(args) or 'promoted', date, allow_mail=mail,
                      notice_only=notice_only, event=event)

    def state(self):
        issue = self.api.issues[self.number]
        return read_journal(issue, self.api.comments, self.rams if self.rams in issue['body'] else BREWERY)

    def reply(self, text, user=OWNER):
        return self.api.add_comment(self.number, text, user)

    def original_rams_head_thread(self):
        self.api.seed(55, 'Other case', BOT)
        seed = self.api.seed

        def seed_original(*args, **kwargs):
            issue = seed(*args, **kwargs)
            issue['id'] = RAMS_HEAD[1]
            return issue

        with patch.object(self.api, 'seed', side_effect=seed_original):
            self.case()
        self.assertEqual(self.number, 56)
        found = context(self.work, 56)
        question = dict(id='1' * 64, field='postal_directions',
                        scope=question_scope(found[1], found[4], 'postal_directions'),
                        proposal={'action': 'retain', 'field': 'postal_directions'},
                        retain='Leave the directions address blank', text='Keep the directions address blank.')
        update(self.work, found, status='owner_question', question=question)
        reply = self.reply('Keep existing postcode. Omit number.')
        reply.update(id=RAMS_HEAD_REPLY, html_url=f'{self.api.url(56)}#issuecomment-{RAMS_HEAD_REPLY}',
                     created_at='2026-12-10T17:44:19Z', updated_at='2026-12-10T17:44:19Z')
        self.work.record(56, 'ack', receipt_key(self.api.issues[56], reply),
                         'Which change do you want for the directions street and postcode? '
                         'Please approve the recommendation above, keep the current setting, or give one correction for that field.',
                         question['id'])
        clarification = self.api.comments[-1]
        clarification.update(id=RAMS_HEAD_CLARIFICATION,
                             html_url=f'{self.api.url(56)}#issuecomment-{RAMS_HEAD_CLARIFICATION}',
                             created_at='2026-12-10T17:44:51Z', updated_at='2026-12-10T17:44:51Z')
        return reply, clarification

    def test_replay_dispatch_records_the_original_reply_once_after_the_clarification(self):
        reply, clarification = self.original_rams_head_thread()
        issue = copy.deepcopy(self.api.issues[56])
        earlier = copy.deepcopy(self.api.comments)
        state = self.state()
        data = copy.deepcopy((self.work.bundle, self.work.registry))
        self.api.writes.clear()
        self.api.reads.clear()
        inputs = {'maps_issue': '56', 'maps_reply_comment': str(RAMS_HEAD_REPLY), 'delivery_resolution': 'none'}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'event.json'
            event = {'repository': {'full_name': REPOSITORY}, 'sender': {'id': OWNER_ID}, 'inputs': inputs}
            env = {'GITHUB_EVENT_PATH': str(path), 'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                   'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID), 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                   'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_ACTOR_ID': str(OWNER_ID), 'GH_TOKEN': 'offline-fixture'}
            with patch('sys.argv', ['venue_owner_workflow.py', 'maps-replay']), \
                    patch('venue_owner_workflow.BassGitHub', return_value=self.api), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('venue_owner_workflow.production_publish') as publish, \
                    patch('builtins.print') as output:
                for extra in ({'maps_issue': '55'}, {'maps_reply_comment': '7595014845'}, {'owner_decision': 'mixed'}):
                    path.write_text(json.dumps(dict(event, inputs=dict(inputs, **extra))))
                    with self.assertRaises(ValueError):
                        main(env)
                path.write_text(json.dumps(event))
                for extra in ({'GITHUB_ACTOR_ID': '999'}, {'GITHUB_RUN_ATTEMPT': '2'}):
                    with self.assertRaises(ValueError):
                        main(dict(env, **extra))
                self.api.hidden_edits = (reply['id'],)
                self.assertEqual(main(env), 1)
                self.api.hidden_edits = ()
                clarification['user'] = STRANGER
                self.assertEqual(main(env), 1)
                clarification['user'] = BOT
                self.assertEqual(self.api.writes, [])
                self.assertEqual(main(env), 0)
                self.assertEqual(json.loads(output.call_args.args[0])['result'], 'retained')
                self.assertEqual(main(env), 0)
                self.assertEqual(json.loads(output.call_args.args[0])['result'], 'already-retained')
                publish.assert_not_called()
        self.assertEqual(self.api.writes, [('POST', '/56/comments')])
        self.assertTrue(all(route.startswith(('/56', f'/comments/{RAMS_HEAD_REPLY}')) for route in self.api.reads))
        self.assertEqual(self.api.comments[:-1], earlier)
        self.assertEqual(self.api.issues[56], issue)
        self.assertEqual(self.state()['revision'], state['revision'] + 1)
        self.assertEqual(self.state()['fields'], dict(state['fields'], postal_directions='owner_retained'))
        self.assertEqual(self.state()['last_owner_disposition'], dict(owner=receipt_key(issue, reply),
                         field='postal_directions', action='retained', url=reply['html_url']))
        self.assertEqual((self.work.bundle, self.work.registry), data)
        self.assertFalse(self.sent)
        self.assertFalse(self.visits)

    def test_one_specific_question_and_only_a_new_unedited_owner_reply(self):
        self.case()
        self.reply('Leave the directions address blank')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)
        self.assertIn(self.api.url(self.number), self.sent[0]['body'])
        self.assertIn('Show 248 Slag Lane, WA3 2ED as the directions address', self.sent[0]['body'])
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
        with patch('venue_owner_candidate.stage', side_effect=EvidenceHold('provider-unavailable')):
            self.assertEqual(self.review(), 'evidence-check-unavailable')
            self.assertIsNone(self.state().get('evidence_failure'))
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
        self.evidence.maps_address = lambda *args: dict(ADDRESS, street='2 Station Road', postcode='LE18 2DH',
                                                       address='2 Station Road, LE18 2DH')
        self.evidence.maps_place = lambda *args: NamedPlace('11162895473596904088', '1852 Bar & Grill',
            '2 Station Road, LE18 2DH', 52.5817592, -1.1222952)
        self.work.visitor = lambda *args: (_ for _ in ()).throw(MapsHold('wrong rendered visitor destination'))
        self.assertEqual(self.review(mail=True), 'closed')
        self.assertEqual(self.api.issues[self.number]['state'], 'closed')
        self.assertNotEqual(self.state()['fields']['maps_link'], 'exact_visitor_readback')
        self.assertFalse(self.published or self.sent)

    def test_no_checked_correction_closes_on_evidence_without_owner_authority(self):
        current, observations, status = build_projection(self.public, ids=[(self.rams, 'ambiguous')])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        initial = run(self.api, payload, self.public)['cases'][0]
        self.number = initial['issue']
        def conflicting_address(*args):
            raise EvidenceHold('maps-address-authoritative-sources-disagree')
        self.evidence.maps_address = conflicting_address
        request = initial['recheck']
        for attempt in (1, 2):
            self.api.writes.clear()
            self.assertEqual(self.review(mail=True), 'evidence-check-scheduled')
            self.assertFalse(self.api.writes or self.sent)
            self.assertEqual(request['attempt'], attempt)
            now = datetime.fromisoformat(request['due'])
            check = {field: request[field] for field in ('issue', 'issue_id', 'token', 'due')}
            check.update(observed=now.isoformat(), results=[['ambiguous', 'search']])
            checked = run(self.api, dict(payload, finished=now.isoformat(), recheck=check),
                          self.public, now=now)['cases'][0]
            request = checked['recheck']
        self.assertIsNone(request)
        self.api.writes.clear()
        self.assertEqual(self.review(mail=True), 'closed')
        state = self.state()
        self.assertEqual(state['fields']['postal_directions'], 'evidence_retained')
        self.assertEqual(state['fields']['maps_link'], 'evidence_retained')
        self.assertEqual((state['attempts'], state['visits']), (2, 2))
        self.assertIsNone(state['last_owner_disposition'])
        self.assertIsNone(state['question'])
        journal = self.api.comments[-1]['body']
        self.assertIn('Evidence-only disposition', journal)
        self.assertIn('https://camra.org.uk/pubs/170979', journal)
        self.assertIn('maps&#45;address&#45;authoritative&#45;sources&#45;disagree', journal)
        self.assertEqual(self.api.writes, [('POST', f'/{self.number}/comments'), ('PATCH', f'/{self.number}')])
        self.assertEqual(self.review(mail=True), 'ignored')
        self.assertFalse(self.sent or self.published)

    def test_settling_directions_advances_to_distinct_link_without_recalling_the_pin(self):
        self.case(fields={'maps_point': 'approved_saved_point'})
        alternative = NamedPlace('1221552436467286256', 'Rams Head', ADDRESS['address'], 53.476, -2.581)
        def checked_place(*args):
            if args[-1] == alternative.cid:
                return alternative
            raise EvidenceHold('named-business-panel-missing-or-ambiguous')
        self.evidence.maps_place = checked_place
        found = context(self.work, self.number)
        url = ('https://www.google.com/maps/place/The+Rams+Head/@53.475266,-2.5810367,17z/'
               'data=!1s0x487b069e079bb651:0x10f3d3780a2540f0!8m2!3d53.476!4d-2.581')
        update(self.work, found, result={'at': '2026-12-12T10:00:00Z', 'observations': [['identity_conflict', url]]})
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(self.state()['question']['field'], 'postal_directions')
        self.reply('Keep existing directions.')
        self.assertEqual(self.review(), 'publisher_review')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        question = self.state()['question']
        self.assertEqual(question['field'], 'maps_link')
        self.assertEqual(question['proposal']['cid'], alternative.cid)
        self.assertEqual(self.state()['fields']['postal_directions'], 'owner_retained')
        self.assertEqual(self.state()['fields']['maps_point'], 'approved_saved_point')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 2)
        comment = self.reply(f'Please use Maps CID {alternative.cid}.')
        event = {'issue': self.api.issues[self.number], 'comment': comment}
        with patch('venue_owner_candidate.stage', return_value={'google_listing': {'maps_url': alternative.link}}) as stage_link:
            self.assertEqual(self.review(event=event), 'promoted')
        self.assertEqual(stage_link.call_args.args[5], question['proposal'])
        self.assertEqual(self.published[0][8]['id'], comment['id'])

    def test_a_conflicting_link_question_requires_an_explicit_choice(self):
        self.case(fields={'postal_directions': 'owner_retained', 'maps_point': 'approved_saved_point'})
        base_url = ('https://www.google.com/maps/place/The+Rams+Head/@53.475266,-2.5810367,17z/'
                    'data=!1s0x487b069e079bb651:0x{}!8m2!3d53.476!4d-2.581')
        cids = [str(int(feature, 16)) for feature in ('10f3d3780a2540f0', '10f3d3780a2540f1')]
        checks = [{'at': f'2026-12-{day}T10:00:00Z', 'observations': [['identity_conflict', base_url.format(feature)]]}
                  for day, feature in zip((11, 12), ('10f3d3780a2540f0', '10f3d3780a2540f1'))]
        update(self.work, context(self.work, self.number), result=checks[-1], checks=checks, attempts=2, visits=2)
        def checked_place(*args):
            return NamedPlace(args[-1], 'Rams Head', ADDRESS['address'], 53.476, -2.581)
        self.evidence.maps_place = checked_place
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        question = self.state()['question']
        self.assertEqual(set(question['proposal']['choices']), set(cids))
        self.assertIn(self.api.url(self.number), self.sent[0]['body'])
        self.reply('Approve.')
        self.assertEqual(self.review(), 'unrecognised-reply')
        self.assertFalse(self.published)
        self.reply(f'Use Maps CID {cids[1]}.')
        with patch('venue_owner_candidate.stage', return_value={'google_listing': {}}) as stage_link:
            self.assertEqual(self.review(), 'promoted')
        self.assertEqual(stage_link.call_args.args[5], {'action': 'maps-link', 'cid': cids[1],
                                                      'named_place': question['proposal']['choices'][cids[1]]})

    def test_retired_notice_does_not_spend_later_actionable_delivery(self):
        self.case()
        number = self.number
        found = context(self.work, self.number)
        delivery = digest([digest([found[0]['id'], 'postal_directions']), 0])
        self.work.record(self.number, 'reserved', delivery, 'Legacy notice reservation.')
        self.work.record(self.number, 'mail', delivery, 'Legacy notice delivered.', 'accepted')
        update(self.work, context(self.work, self.number), status='complete', reconciled_field='postal_directions')
        self.api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed'})
        self.case(url=('https://www.google.com/maps/place/The+Rams+Head/@53.475266,-2.5810367,17z/'
                       'data=!1s0x487b069e079bb651:0x10f3d3780a2540f0!8m2!3d53.476!4d-2.581'))
        self.assertEqual(self.number, number)
        self.assertEqual(self.api.issues[number]['state'], 'open')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)

    def test_failed_rendered_readbacks_keep_the_original_approval(self):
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
        self.assertEqual(self.review(date=DAY.replace(day=14)), 'awaiting-readback')
        writes = list(self.api.writes)
        self.assertEqual(self.review(date=DAY.replace(day=15)), 'awaiting-rendered-readback')
        self.assertEqual(self.review(date=DAY.replace(day=16)), 'awaiting-rendered-readback')
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(self.state()['question']['field'], 'postal_directions')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.work.directions_visitor = lambda *args: None
        self.assertEqual(self.review(date=DAY.replace(day=17)), 'closed')
        self.assertEqual(len(self.published), 1)

    def test_stage_directions_with_distinct_postcode_keeps_pdf_pin_and_link(self):
        self.case()
        self.review()
        reply = self.reply('Approve')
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
            scope = reply_scope(reply['body'], self.state()['question'])
            effect = stage(source, target, ('maps-audit', self.rams, None), None, row,
                           scope, object(), reply, OWNER['login'], date.today())
            old = self.public[1]['locations'][self.rams]
            updated = read_json(target / 'directory-release.json')['locations'][self.rams]
            self.assertEqual(updated, dict(old, **effect))
            self.assertEqual(updated['directions_address']['postcode'], 'WA3 2ED')
            self.assertEqual(updated['directions_address']['directory_postcode'], 'WA3 2EY')
            for name in ('pubs.csv', 'latest-bass-directory.pdf', 'ingestion-decisions.json', 'trading-notices.json'):
                self.assertEqual((target / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual(read_rows(target / 'pubs.csv'), read_rows(source / 'pubs.csv'))

    def test_existing_ticket_checked_notice_and_explicit_correction_protected_readback(self):
        self.api.seed(55, 'Other open case', BOT)
        current, observations, status = build_projection(self.public, ids=[(self.rams, 'ambiguous')])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        result = run(self.api, payload, self.public)['cases'][0]
        self.number = result['issue']
        self.assertEqual(self.number, 56)
        issue = self.api.issues[56]
        self.assertEqual(issue['state'], 'open')
        body = issue['body']
        self.assertEqual(run(self.api, payload, self.public)['cases'][0]['issue_id'], issue['id'])
        update(self.work, context(self.work, 56), status='publisher_review')
        self.api.writes.clear()
        self.api.reads.clear()
        self.assertEqual(self.review(mail=True, notice_only=True), 'notice-accepted')
        question = self.state()['question']
        self.assertEqual(question['proposal'], {'action': 'maps-directions', 'street': '248 Slag Lane',
                                                 'postcode': 'WA3 2ED'})
        self.assertEqual(question['street'], '248 Slag Lane')
        self.assertIn('https://camra.org.uk/pubs/170979', self.sent[0]['body'])
        self.assertIn('WA3 2EY', self.sent[0]['body'])
        self.assertIn('Show 248 Slag Lane, WA3 2ED', self.sent[0]['body'])
        self.assertEqual(issue['body'], body)
        self.assertTrue(all(route == '/56/comments' for _, route in self.api.writes))
        self.assertTrue(all('/55' not in route for route in self.api.reads))
        writes = list(self.api.writes)
        self.reply('Approve', STRANGER)
        self.assertEqual(self.review(mail=True, notice_only=True), 'notice-already-accepted')
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.published)
        owner_reply = self.reply('Use 248 Slag Lane, Lowton, WA3 2ED.')
        self.assertEqual(self.review(mail=True, notice_only=True), 'existing-disposition-or-reply-held')
        self.assertEqual(self.api.writes, writes)

        root = Path(__file__).resolve().parents[1]
        candidate = 'c' * 40
        with tempfile.TemporaryDirectory() as temporary:
            self.work.root = Path(temporary)
            names = (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json')
            initial = {name: (root / name).read_bytes().replace(b'\r\n', b'\n') if not name.endswith('.pdf')
                       else (root / name).read_bytes() for name in names}
            for name, data in initial.items():
                path = self.work.root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(data)
            self.api.token = 'offline-fixture'
            visits = []

            def gate(repository, token, execution, *, before_publish, owner_venue):
                self.assertTrue(owner_venue)
                self.assertEqual(self.api.commit, self.work.head)
                self.assertEqual(issue['state'], 'open')
                before_publish()
                self.api.commit = candidate

            def loaded(api, sha):
                after = Workflow(api, self.work.root, sha, lambda: True,
                                 directions_visitor=lambda *args: visits.append(args))
                after.effect_on_main = lambda *args: args[0] == candidate
                return after

            with patch('venue_owner_workflow.git', side_effect=lambda *args: candidate if args[0] == 'rev-parse' else ''), \
                    patch('venue_owner_workflow._git_bytes', side_effect=lambda sha, name: (
                        (self.work.root / name).read_bytes() if sha == candidate else initial[name])), \
                    patch('venue_owner_workflow.public_assets_match', return_value={'assets': True}), \
                    patch('venue_owner_workflow.promote', side_effect=gate) as protected, \
                    patch('venue_owner_workflow.publish_and_verify') as release, \
                    patch('venue_owner_workflow.workflow_at', side_effect=loaded):
                env = {'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1'}
                result = review(self.work, 56, object(), lambda *args: production_publish(self.work, env, *args),
                                date.today(), event={'issue': issue, 'comment': owner_reply})
            self.assertEqual(result, 'publisher_review')
            protected.assert_called_once()
            release.assert_called_once()
            self.assertEqual(len(visits), 1)
            location = loaded(self.api, candidate).bundle['locations'][self.rams]
            self.assertEqual(location, dict(self.public[1]['locations'][self.rams],
                                            directions_address=location['directions_address']))
            self.assertEqual(location['directions_address']['postcode'], 'WA3 2ED')
            self.assertEqual((self.work.root / 'pubs.csv').read_bytes(), initial['pubs.csv'])
            self.assertEqual((self.work.root / 'latest-bass-directory.pdf').read_bytes(), initial['latest-bass-directory.pdf'])
            self.assertEqual(read_json(self.work.root / 'directory-release.json')['locations']['v-082c00f2-cff9-55ca-ac80-fb375cbc5f78'],
                             self.public[1]['locations']['v-082c00f2-cff9-55ca-ac80-fb375cbc5f78'])
            self.assertEqual(self.state()['fields']['postal_directions'], 'directions_readback')

    def test_material_change_invalidates_the_old_approve_without_a_second_notice(self):
        self.case()
        self.review(mail=True)
        old = self.state()['question']
        reply = self.reply('Approve')
        payload = dict(head=self.work.head, issue=self.number, comment=reply['id'], hash=body_hash(reply['body']),
                       evidence=old['id'], intent={'action': 'maps-directions'})
        self.assertIsNotNone(authorize(self.work, payload, self.evidence))
        current, observations, status = build_projection(self.public, ids=[(self.rams, 'identity_conflict')])
        changed = next(payloads(current, status, project(current, observations, status, self.public)))
        result = run(self.api, changed, self.public)['cases'][0]
        self.assertEqual(result['issue'], self.number)
        self.assertIsNone(authorize(self.work, payload))
        self.assertEqual(self.review(mail=True), 'evidence-check-scheduled')
        update(self.work, context(self.work, self.number), status='publisher_review', due=None)
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertNotEqual(old['id'], self.state()['question']['id'])
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.published)

    def test_stale_approve_cannot_use_a_changed_or_unverified_postal_proposal(self):
        self.case()
        self.review(mail=True)
        old = self.state()['question']
        reply = self.reply('Approve')
        payload = dict(head=self.work.head, issue=self.number, comment=reply['id'], hash=body_hash(reply['body']),
                       evidence=old['id'], intent={'action': 'maps-directions'})
        self.assertIsNotNone(authorize(self.work, payload, self.evidence))

        self.evidence.maps_address = lambda *args: (_ for _ in ()).throw(EvidenceHold('provider-unavailable'))
        self.assertIsNone(authorize(self.work, payload, self.evidence))
        self.assertEqual(self.review(mail=True), 'evidence-check-unavailable')
        self.assertEqual(self.state()['question'], old)

        self.evidence.maps_address = lambda *args: dict(ADDRESS, street='17 Oak Road', postcode='WA3 2AB')
        self.assertEqual(self.review(mail=True), 'superseded')
        question = self.state()['question']
        self.assertNotEqual(old['id'], question['id'])
        self.assertEqual(question['proposal'], {'action': 'maps-directions', 'street': '17 Oak Road', 'postcode': 'WA3 2AB'})
        self.assertIsNone(authorize(self.work, dict(payload, evidence=question['id']), self.evidence))
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.published)
        self.reply('Approve')
        with patch('venue_owner_candidate.stage', return_value={'directions_address': {}}) as stage:
            self.assertEqual(self.review(), 'promoted')
        self.assertEqual(stage.call_args.args[5], question['proposal'])

    def test_owner_event_retains_only_the_postal_field_and_repeated_event_does_not_write(self):
        self.case(fields={'maps_link': 'owner_retained', 'maps_name': 'owner_retained', 'maps_point': 'approved_saved_point'})
        self.review()
        state = self.state()
        reply = self.reply('Please keep the current directions postcode and leave out the house number.')
        event = dict(issue=self.api.issues[self.number], comment=reply)
        self.assertEqual(self.review(event=event), 'publisher_review')
        self.assertEqual(self.state()['fields'], dict(state['fields'], postal_directions='owner_retained'))
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        writes = list(self.api.writes)
        self.assertEqual(self.review(event=event), 'ignored')
        self.assertEqual(self.api.writes, writes)
        self.assertFalse(self.published or self.sent or self.visits)

    def test_omission_cannot_remove_a_published_number_or_hide_an_address_change(self):
        self.case()
        current = dict(ADDRESS, street='4-6 Oak Road', postcode='WA3 2EY')
        location = self.work.bundle['locations'][self.rams]
        location['directions_address'] = current
        self.review()
        body = 'Keep existing postcode. Omit number.'
        question = self.state()['question']
        self.assertIsNone(reply_scope(body, question, location=location))
        self.reply(body)
        self.assertEqual(self.review(), 'unrecognised-reply')
        self.assertEqual(self.state()['question'], question)
        self.assertEqual(location['directions_address'], current)
        unnumbered = {'directions_address': dict(current, street='Oak Road')}
        self.assertEqual(reply_scope(body, question, location=unnumbered), {'action': 'retain', 'field': 'postal_directions'})
        for extra in (' Use 15 Oak Road, WA3 2ED.', ' Change the directions postcode to WA3 2ED.', ' Move the pin.'):
            self.assertIsNone(reply_scope(body + extra, question, location=unnumbered))
        self.assertIsNone(reply_scope('Omit number.', question, location=unnumbered))
        self.assertFalse(self.published or self.sent)

    def test_plain_corrections_bind_to_the_active_field(self):
        self.case()
        self.review()
        question = self.state()['question']
        for body, street, code in (('Change the directions postcode to WA3 2EE.', '248 Slag Lane', 'WA3 2EE'),
                                   ('Actually, use 17 Oak Road, Lowton, WA3 2AB', '17 Oak Road', 'WA3 2AB')):
            self.assertEqual(reply_scope(body, question), {'action': 'maps-directions', 'street': street, 'postcode': code})
        for body in ('Use WA3 2ED and move the pin.', 'Keep the existing pin.', 'Change the PDF postcode to WA3 2ED.',
                     'Approve, and replace the Maps link.', 'Use 17 Oak Road or 20 Slag Lane, WA3 2AB'):
            self.assertIsNone(reply_scope(body, question))
        self.assertEqual(reply_scope('Reject', question), {'action': 'retain', 'field': 'postal_directions'})
        link = dict(question, field='maps_link', proposal={'action': 'retain', 'field': 'maps_link'})
        self.assertEqual(reply_scope('Please use https://www.google.com/maps?cid=1221552436467286256', link),
                         {'action': 'maps-link', 'cid': '1221552436467286256'})
        self.assertIsNone(reply_scope('Move the pin to Maps CID 1221552436467286256.', link))

    def test_legacy_anchor_is_adopted_and_approve_requires_the_visible_proposal(self):
        current, observations, status = build_projection(self.public, ids=[(self.rams, 'ambiguous')])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        self.api.seed(55, 'Other case', BOT)
        self.number = run(self.api, payload, self.public)['cases'][0]['issue']
        self.api.comments.pop()  # Retain the authentic intake anchor and omit the later journal in this fixture.
        self.assertEqual(self.review(), 'awaiting-original-owner-reply')
        self.assertEqual(self.state()['revision'], 1)
        self.assertEqual(self.number, 56)
        self.assertEqual(len(self.api.issues), 2)
        question = self.state()['question']
        notice = self.api.comments[-1]
        notice['body'] = notice['body'].replace(question['text'], 'Recommendation changed')
        self.reply('Approve')
        self.assertEqual(self.review(), 'edited-reply-held')
        self.assertFalse(self.published)

    def test_single_issue_dispatch_checks_actor_scope_and_skips_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'event.json'
            event = {'repository': {'full_name': REPOSITORY}, 'sender': {'id': OWNER_ID},
                     'inputs': {'maps_issue': '56', 'delivery_resolution': 'none'}}
            env = {'GITHUB_EVENT_PATH': str(path), 'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                   'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID), 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                   'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_ACTOR_ID': str(OWNER_ID), 'GH_TOKEN': 'offline-fixture'}
            with patch('sys.argv', ['venue_owner_workflow.py', 'maps-notice']), patch('venue_owner_workflow.BassGitHub'), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('bass_maps_owner.review', return_value='notice-accepted') as notice:
                for extra in ({'maps_issue': '56,57'}, {'owner_decision': 'mixed'}, {'issue_number': '56'},
                              {'delivery_resolution': 'confirm_sent'}):
                    path.write_text(json.dumps(dict(event, inputs=dict(event['inputs'], **extra))))
                    with self.assertRaisesRegex(ValueError, 'one original Maps case'):
                        main(env)
                path.write_text(json.dumps(event))
                with self.assertRaisesRegex(ValueError, 'repository owner'):
                    main(dict(env, GITHUB_ACTOR_ID='999'))
                notice.assert_not_called()
                self.assertEqual(main(env), 0)
                self.assertEqual(notice.call_args.args[1], 56)
                self.assertIsNone(notice.call_args.args[3])
                self.assertEqual(notice.call_args.kwargs, {'allow_mail': True, 'notice_only': True})

            with patch('sys.argv', ['venue_owner_workflow.py', 'maps-reconcile']), \
                    patch('venue_owner_workflow.BassGitHub'), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('bass_maps_owner.reconcile', return_value='closed') as reconcile, \
                    patch('bass_maps_owner.review') as notice:
                inputs = dict(event['inputs'], maps_issue='55', maps_reconcile='f' * 64)
                for extra in ({'maps_reconcile': ''}, {'maps_reconcile': 'a' * 63},
                              {'maps_reply_comment': str(RAMS_HEAD_REPLY)}):
                    path.write_text(json.dumps(dict(event, inputs=dict(inputs, **extra))))
                    with self.assertRaisesRegex(ValueError, 'one single-case Maps operation'):
                        main(env)
                path.write_text(json.dumps(dict(event, inputs=inputs)))
                with self.assertRaisesRegex(ValueError, 'repository owner'):
                    main(dict(env, GITHUB_ACTOR_ID='999'))
                reconcile.assert_not_called()
                self.assertEqual(main(env), 0)
                reconcile.assert_called_once_with(self.work, 55, 'f' * 64)
                notice.assert_not_called()

    def test_schedule_rotates_the_original_issues_in_a_bounded_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'event.json'
            path.write_text('{}')
            env = {'GITHUB_EVENT_PATH': str(path), 'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
                   'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID), 'GITHUB_EVENT_NAME': 'schedule', 'GH_TOKEN': 'fixture'}
            with patch('sys.argv', ['venue_owner_workflow.py', 'intake']), \
                    patch('venue_owner_workflow.BassGitHub', return_value=self.api), \
                    patch('venue_owner_workflow.workflow_at', return_value=self.work), \
                    patch('venue_owner_workflow.git', return_value=self.work.head), \
                    patch('venue_owner_workflow.today', side_effect=[DAY, DAY.replace(day=13)]), \
                    patch('bass_maps_owner.candidates', return_value={n: self.rams for n in range(55, 65)}), \
                    patch('bass_maps_owner.review', return_value='awaiting-original-owner-reply') as review_batch:
                main(env)
                main(env)
            self.assertEqual(len(review_batch.call_args_list), 2 * MAX_CASES)
            numbers = [call.args[1] for call in review_batch.call_args_list]
            self.assertEqual(len(set(numbers)), 2 * MAX_CASES)
            self.assertTrue(all(not call.kwargs['allow_mail'] for call in review_batch.call_args_list))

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
