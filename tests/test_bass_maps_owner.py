"""Offline publisher acceptance on the original Maps thread and protected readback."""

import copy
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from bass_maps_followthrough import accepted_cid, journal_comment, read_journal
from bass_maps_owner import (MAX_CASES, RAMS_HEAD, RAMS_HEAD_CLARIFICATION, RAMS_HEAD_REPLY, assess, authorize,
                             context, closed_reassessment_token, publisher_batch, publisher_order, question_scope,
                             reply_scope, retention, review, secondary_disagreements, update)
from bass_maps_cases import RECEIPT_VERSION, payloads, project
from tests.test_bass_maps_cases import BREWERY, NOW, OWNER, STRANGER, MemoryIssues, build_projection, public_at, run
from venue_owner_evidence import Evidence, EvidenceHold
from directory_release import build_bundle, read_json, read_rows, write_json
from hermes_bass_maps_cases import keep_followups, verify_receipt
from venue_owner_candidate import EXTRAS, RELEASE_FILES, stage, stage_maps
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash, digest, receipt_key, receipts
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import Workflow, main, production_publish
from venue_review_cases import BOT


DAY = date(2026, 12, 12)
FSA = 'https://ratings.food.gov.uk/business/4321'
ADDRESS = {'street': '248 Slag Lane', 'postcode': 'WA3 2ED', 'address': '248 Slag Lane, Lowton, WA3 2ED',
           'source_url': FSA, 'corroborating_source_url': 'https://camra.org.uk/pubs/170979'}
BEACH = 'v-25c8ed6f-bb10-5204-a12d-a706011d440d'
BENCH = 'v-58016f32-d341-575c-a2d9-875de0d14f22'
BLACK_BULL = 'v-39d9e9c3-3b34-5919-84db-1301c4022b08'
BLACK_LION_OSWESTRY = 'v-a53a96f3-3672-5b95-a6f6-c15ee1b976eb'
BLACK_LION_BUTTERTON = 'v-fce96a29-0814-5fc4-a21b-2b10bb5b9d1e'
BELL_FOUNDRY = 'v-7243c93a-08da-53c6-af08-c96618b6a371'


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
        work.head, work.api, work.root = self.api.commit, self.api, Path(__file__).resolve().parents[1]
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
        self.evidence = Evidence(opener=lambda *args, **kwargs: self.fail('External evidence is forbidden'),
                                 primary=self.rams_panel)
        self.published = []
        self.case_venue = self.rams

    def rams_panel(self, row, location, entry, registry, cid=None, *, address=ADDRESS['address']):
        return NamedPlace(cid or accepted_cid(location), row['pub_name'], address, location['lat'], location['lng'])

    def case(self, venue=None, *, fields=None, url=None, initial='publisher_review'):
        venue = venue or self.rams
        self.case_venue = venue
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
        return read_journal(issue, self.api.thread_comments(self.number), self.case_venue)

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
        self.assertEqual(self.state()['fields']['postal_directions'], 'checked_directions_change')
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

    def test_scheduled_technical_approval_retry_survives_journal_and_v4_receipt(self):
        payload = self.case()
        self.review(mail=True)
        question = self.state()['question']
        reply = self.reply(f'Use directions address: {ADDRESS["address"]}')
        original_key = receipt_key(self.api.issues[self.number], reply)
        with patch('venue_owner_candidate.stage', side_effect=EvidenceHold('provider-unavailable')) as stage:
            for index in range(3):
                day = DAY + timedelta(days=index)
                expected = 'awaiting-new-evidence' if index == 2 else 'evidence-retry-due'
                self.assertEqual(review(self.work, self.number, self.evidence, None, day,
                                        scheduled=True, allow_mail=True), expected)
                state = self.state()
                self.assertEqual(state['question'], question)
                self.assertEqual((state['evidence_failure']['owner'], state['evidence_failure']['attempts']),
                                 (original_key, index + 1))
                expected = 'approval-evidence-held' if index == 2 else 'approval-not-due'
                self.assertEqual(review(self.work, self.number, self.evidence, None, day,
                                        scheduled=True, allow_mail=True), expected)
            self.assertEqual(stage.call_count, 3)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.published)

        receipt = run(self.api, payload, self.public)
        followup = receipt['cases'][0]['followup']
        self.assertNotIn('approval_basis', followup)
        self.assertEqual(followup['evidence_failure'], state['evidence_failure'])
        receipt.update(v=RECEIPT_VERSION, run_id=1, correlation='offline', audit=payload['audit'],
                       browser=payload['browser'], part=payload['part'], payload_sha256=digest(payload))
        store = {}
        keep_followups(store, payload, verify_receipt(receipt, payload, 1, 'offline'))
        consumed = store[str(state['issue_id'])]
        self.assertEqual((consumed['status'], consumed['revision'], consumed['request']),
                         ('owner_question', state['revision'], None))

    def test_saved_cid_and_navigable_panel_require_rendered_exact_visitor_readback(self):
        url = ('https://www.google.com/maps/place/1852+Bar+%26+Grill/@53,-2,17z/'
               'data=!1s0x487766e565a5b7cb:0x9aea924a288f3298!8m2!3d52.5817592!4d-1.1222952')
        self.case(BREWERY, url=url)
        self.evidence.primary = lambda *args: NamedPlace('11162895473596904088', '1852 Bar & Grill',
            '2 Station Road, LE18 2DH', 52.5817592, -1.1222952)
        self.work.visitor = lambda *args: (_ for _ in ()).throw(MapsHold('wrong rendered visitor destination'))
        self.assertEqual(self.review(mail=True), 'google-primary-conflict')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.assertNotEqual(self.state()['fields']['maps_link'], 'exact_visitor_readback')
        self.assertFalse(self.published or self.sent)

    def complete_targeted_checks(self, venue=None):
        self.case_venue = venue or self.rams
        current, observations, status = build_projection(self.public, ids=[(self.case_venue, 'ambiguous')])
        payload = next(payloads(current, status, project(current, observations, status, self.public)))
        initial = run(self.api, payload, self.public)['cases'][0]
        self.number = initial['issue']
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

    def test_no_checked_correction_closes_on_evidence_without_owner_authority(self):
        self.evidence.primary = lambda *args: self.rams_panel(*args, address='248 Slag Lane, Lowton, WA3 2EY')
        self.complete_targeted_checks()
        self.api.writes.clear()
        self.assertEqual(self.review(mail=True), 'closed')
        state = self.state()
        self.assertEqual(state['fields']['postal_directions'], 'primary_agrees')
        self.assertEqual(state['fields']['maps_link'], 'exact_visitor_readback')
        self.assertEqual((state['attempts'], state['visits']), (2, 2))
        self.assertIsNone(state['last_owner_disposition'])
        self.assertIsNone(state['question'])
        journal = self.api.comments[-1]['body']
        self.assertIn('Evidence-only disposition', journal)
        self.assertIn('https://camra.org.uk/pubs/170979', journal)
        self.assertIn('agrees with the effective directions postcode', journal)
        self.assertEqual(state['google_primary']['panels'][0]['postcode'], 'WA3 2EY')
        self.assertEqual(self.api.writes, [('POST', f'/{self.number}/comments'), ('PATCH', f'/{self.number}')])
        self.assertEqual(self.review(mail=True), 'ignored')
        self.assertFalse(self.sent or self.published)

    def test_closed_evidence_reassessment_holds_on_failure_and_replays_unchanged(self):
        self.complete_targeted_checks()
        found = context(self.work, self.number)
        update(self.work, found, status='complete',
               fields=dict(found[1]['fields'], maps_link='evidence_retained', maps_name='evidence_retained',
                           maps_point='evidence_retained', postal_directions='evidence_retained'),
               evidence_retention=retention(found, ['Earlier comparison retained the visitor settings.']))
        issue = self.api.issues[self.number]
        issue.update(state='closed', state_reason='completed', closed_by=BOT, closed_at='2026-12-12T12:00:00Z')
        original = copy.deepcopy(self.api.comments)
        self.assertEqual(len(original), 5)
        fingerprint = closed_reassessment_token(issue, original)
        with patch('bass_maps_owner.CLOSED_REASSESSMENT', {self.number: fingerprint}):
            self.api.writes.clear()
            self.api.comments[-1]['body'] += '\nExtra text'
            self.assertEqual(self.review(notice_only=True), 'reassessment-held')
            self.assertFalse(self.api.writes)
            self.api.comments[:] = copy.deepcopy(original)
            self.evidence.primary = None
            with patch.dict('sys.modules', {'bass_maps_panel': None}):
                self.assertEqual(self.review(notice_only=True), 'google-primary-technical')
                self.assertEqual(self.review(notice_only=True), 'google-primary-technical')
                self.assertEqual(self.state()['google_primary']['problems'][0]['reason'],
                                 'google-primary-technical-reader-unavailable')
            self.assertEqual(self.api.writes, [('POST', f'/{self.number}/comments')])
            self.evidence.primary = lambda *args: self.rams_panel(*args, address='248 Slag Lane, Lowton, WA3 2EY')
            self.assertEqual(self.review(notice_only=True), 'closed-reassessed')
            self.assertEqual(self.review(notice_only=True), 'already-reassessed')
        self.assertEqual(self.api.comments[:5], original)
        self.assertEqual(self.api.writes, [('POST', f'/{self.number}/comments')] * 2)
        self.assertEqual(issue['state'], 'closed')
        self.assertFalse(self.published or self.sent)

    def test_settling_directions_advances_to_distinct_link_without_recalling_the_pin(self):
        self.case(fields={'maps_point': 'approved_saved_point'})
        alternative = NamedPlace('1221552436467286256', 'Rams Head', ADDRESS['address'], 53.476, -2.581)
        def checked_place(*args):
            if args[-1] == alternative.cid:
                return alternative
            raise MapsHold('google-primary-ambiguous-no-exact-panel')
        self.evidence.primary = checked_place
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
            if not args[-1]:
                raise MapsHold('google-primary-ambiguous-no-exact-panel')
            return NamedPlace(args[-1], 'Rams Head', ADDRESS['address'], 53.476, -2.581)
        self.evidence.primary = checked_place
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

    def test_ambiguous_provider_failure_and_material_panel_conflict_stay_distinct(self):
        url = ('https://www.google.com/maps/place/The+Rams+Head/@53.475266,-2.5810367,17z/'
               'data=!1s0x487b069e079bb651:0x10f3d3780a2540f0!8m2!3d53.476!4d-2.581')
        payload = self.case(url=url)
        for kind in ('ambiguous', 'technical', 'unavailable'):
            with self.subTest(kind=kind):
                self.evidence.primary = lambda *_: (_ for _ in ()).throw(MapsHold(f'google-primary-{kind}-test'))
                # Supplementary records remain visible, even when Google establishes no comparison.
                expected = f'google-primary-{kind}'
                self.assertEqual(self.review(mail=True), expected)
                writes = list(self.api.writes)
                self.assertEqual(self.review(mail=True), expected)
                self.assertEqual(self.api.writes, writes)
                self.assertFalse(self.state()['google_primary']['panels'])

        def conflicting(row, location, entry, registry, cid):
            return self.rams_panel(row, location, entry, registry, cid,
                                   address='16 Oak Road, Lowton, WA3 2AB' if cid else ADDRESS['address'])

        self.evidence.primary = conflicting
        self.assertEqual(self.review(mail=True), 'google-primary-conflict')
        record = self.state()['google_primary']
        self.assertEqual({panel['postcode'] for panel in record['panels']}, {'WA3 2AB', 'WA3 2ED'})
        self.assertEqual(record['current']['postcode'], 'WA3 2EY')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        self.assertFalse(self.sent or self.published)
        receipt = run(self.api, payload, self.public)
        followup = receipt['cases'][0]['followup']
        self.assertEqual(followup['status'], 'publisher_review')
        self.assertNotIn('google_primary', followup)
        self.assertNotIn('investigation', followup)
        receipt.update(v=RECEIPT_VERSION, run_id=21, correlation='offline-receipt', audit=payload['audit'],
                       browser=payload['browser'], part=payload['part'], payload_sha256=digest(payload))
        self.assertIs(verify_receipt(receipt, payload, 21, 'offline-receipt'), receipt)

    def test_partial_bench_panel_holds_without_full_readback_or_publication_authority(self):
        self.case(BENCH)
        self.evidence.primary = None
        row = dict(self.work.registry['venues'][BENCH]['listing'], venue_id=BENCH)
        location = self.work.bundle['locations'][BENCH]
        panel = NamedPlace('1857753559476672903', 'Bench & Bar',
                           'Bench & Bar, 93 Christchurch St, Fenton, Stoke-on-Trent ST4',
                           location['lat'], location['lng'])
        with patch('bass_maps_panel.observe_primary', return_value=panel) as reader:
            self.assertEqual(self.review(mail=True), 'google-primary-partial-agreement')
            reader.assert_called_once()
            state = self.state()
            record = state['google_primary']
            self.assertEqual(record['outcome'], 'google_primary_partial_agreement')
            self.assertEqual(record['panels'][0]['address'], panel.address)
            self.assertEqual(record['panels'][0]['outward_postcode'], 'ST4')
            self.assertIsNone(record['panels'][0]['postcode'])
            self.assertEqual(state['fields']['maps_link'], 'primary_partial_agrees')
            self.assertIsNone(state['question'])
            self.assertFalse(self.sent or self.published or self.visits)
            with tempfile.TemporaryDirectory() as temporary:
                scope = {'action': 'maps-point', 'cid': panel.cid}
                with self.assertRaisesRegex(EvidenceHold, 'outward-postcode-only'):
                    stage_maps(Path(temporary), self.work.root, row, scope, self.evidence,
                               {'html_url': self.api.url(self.number) + '#issuecomment-123'},
                               OWNER['login'], DAY, self.work.registry, location)

    def test_locality_only_cosmetic_street_and_street_expansion_need_no_question(self):
        for venue, title, address, expected_street in (
                (BLACK_LION_BUTTERTON, 'Black Lion Inn', 'Black Lion Inn, Butterton, Leek ST13 7SP', ''),
                (BEACH, 'Beach', 'Victoria Rd, Exmouth EX8 1DR', 'Victoria Rd'),
                (BELL_FOUNDRY, 'Bell Foundry', '18 Swan Street, Loughborough LE11 5BL', '18 Swan Street')):
            with self.subTest(venue=venue):
                self.setUp()
                self.case(venue)
                self.evidence.primary = lambda row, location, *_: NamedPlace(
                    accepted_cid(location), title, address, location['lat'], location['lng'])
                self.assertEqual(self.review(mail=True), 'closed')
                self.assertEqual(self.state()['google_primary']['panels'][0]['street'], expected_street)
                self.assertIsNone(self.state()['question'])
                self.assertFalse(self.sent or self.published)

    def test_salop_house_number_question_and_exact_single_field_revalidation(self):
        self.salop_baseline()
        self.case(BLACK_LION_OSWESTRY)
        location = self.work.bundle['locations'][self.case_venue]
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        question = self.state()['question']
        self.assertEqual(question['field'], 'postal_directions')
        self.assertIn('61 Salop Rd', self.sent[0]['body'])
        self.assertIn('CAMRA', self.sent[0]['body'])
        self.assertIn('59 Salop Road', self.sent[0]['body'])
        self.assertEqual(location['directions_address']['street'], '59 Salop Road')
        self.assertFalse(self.published)
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(len(self.sent), 1)
        reply = self.reply('Approve')
        row = dict(self.work.registry['venues'][self.case_venue]['listing'], venue_id=self.case_venue)
        with tempfile.TemporaryDirectory() as temporary:
            draft = Path(temporary) / 'draft'
            source = self.work.root
            effect = stage(source, draft, ('maps-audit', self.case_venue, None), None, row,
                           question['proposal'], self.evidence, reply, OWNER['login'], DAY)
            self.assertEqual(set(effect), {'directions_address'})
            self.assertEqual(effect['directions_address']['street'], '61 Salop Rd')
            self.assertEqual(read_json(draft / 'directory-release.json')['locations'][self.case_venue],
                             dict(location, **effect))
            self.assertEqual({name for name in (*RELEASE_FILES, *EXTRAS)
                              if (draft / name).read_bytes() != (source / name).read_bytes()},
                             {'venue-registry.json', 'directory-release.json'})
            self.evidence.primary = self.salop_panel(63)
            with self.assertRaisesRegex(EvidenceHold, 'named-maps-proposal-changed'):
                stage(source, draft, ('maps-audit', self.case_venue, None), None, row,
                      question['proposal'], self.evidence, reply, OWNER['login'], DAY)
        self.assertEqual(self.review(), 'superseded')
        self.assertEqual(self.state()['question']['proposal']['street'], '63 Salop Rd')
        self.assertFalse(self.published)

    def salop_baseline(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(temporary.name)
        checkout = self.work.root
        for name in (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json'):
            if name in ('directory-release.json', 'venue-registry.json'):
                continue
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = (checkout / name).read_bytes()
            path.write_bytes(data if path.suffix == '.pdf' else data.replace(b'\r\n', b'\n'))
        # Restore the pin-derived directions and keep the earlier CAMRA evidence and review history.
        registry = self.work.registry
        registry['venues'][BLACK_LION_OSWESTRY].pop('reviewed_postal_address', None)
        bundle = build_bundle(read_rows(source / 'pubs.csv'), read_json(source / 'directory-meta.json'),
                              read_json(source / 'pub-coordinates.json')['coordinates'],
                              read_json(source / 'coordinate-verification.json'),
                              read_json(source / 'trading-notices.json'), registry)
        write_json(source / 'venue-registry.json', registry)
        write_json(source / 'directory-release.json', bundle)
        self.public = public_at(source)
        self.work.root, self.work.bundle = source, bundle
        self.evidence.primary = self.salop_panel(61)

    def salop_panel(self, number):
        def observe(_row, location, *_):
            return NamedPlace(accepted_cid(location), 'Black Lion Barn Retreat (Best pub for Sports)',
                              f'{number} Salop Rd, Oswestry SY11 2RJ', location['lat'], location['lng'])
        return observe

    def test_salop_approved_directions_read_back_and_replay_without_another_question(self):
        self.salop_baseline()
        self.case(BLACK_LION_OSWESTRY, fields={'maps_name': 'primary_agrees', 'maps_link': 'exact_visitor_readback',
                                              'maps_point': 'approved_saved_point'})
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        reply = self.reply('Approve')
        issue = self.api.issues[self.number]
        event = {'issue': issue, 'comment': reply}
        key = receipt_key(issue, reply)
        candidate = 'c' * 40

        def publish(target, owner_key, number, payload, tag, case, row, scope, original, evidence, effect):
            self.assertEqual((owner_key, original), (key, reply))
            self.assertEqual(authorize(self.work, payload, evidence)[2], scope)
            self.assertEqual(set(effect), {'directions_address'})
            _, self.work.bundle, self.work.registry = public_at(target)
            self.api.commit = self.work.head = candidate
            self.work.record(number, 'staged', key, 'Candidate staged', candidate)
            self.work.effect_on_main = lambda sha, tag, decision: (sha, decision) == (candidate, key)
            return 'promoted'

        publisher = Mock(side_effect=publish)

        def review_event():
            return review(self.work, self.number, self.evidence, publisher, DAY, event=event, allow_mail=True)

        with patch.object(self.work, 'directions_visitor', wraps=self.work.directions_visitor) as visit:
            self.assertEqual(review_event(), 'promoted')
            found = context(self.work, self.number)
            self.assertEqual(found[4]['directions_address']['street'], '61 Salop Rd')
            self.assertIn('CAMRA records 59 Salop Road while the published directions use 61 Salop Rd.',
                          secondary_disagreements(*found[3:]))
            self.assertEqual(review_event(), 'closed')
            self.assertEqual(self.state()['fields']['postal_directions'], 'directions_readback')
            self.assertIsNone(self.state()['question'])
            self.assertEqual(receipts(self.api.comments).get(('public', key)), candidate)
            writes = list(self.api.writes)
            self.assertEqual(review_event(), 'ignored')
            self.assertEqual(self.review(mail=True), 'ignored')
            self.assertEqual(self.api.writes, writes)
            publisher.assert_called_once()
            visit.assert_called_once()
        self.assertEqual(len(self.sent), 1)

    def test_two_checks_do_not_finish_an_ambiguous_building_without_confirming_it(self):
        self.complete_targeted_checks(BLACK_BULL)
        observation = {'kind': 'building', 'name': '32 Post Street', 'address': '32 Post St, Godmanchester PE29 2AQ',
                       'cid': '123', 'marker': {'lat': 52.312, 'lng': -0.175}}
        def interrupted_discovery(*_):
            error = MapsHold('google-primary-technical-navigation-unavailable')
            raise MapsHold('google-primary-ambiguous-building-panel', observation=observation) from error

        self.evidence.primary = interrupted_discovery
        self.assertEqual(self.review(mail=True), 'google-primary-technical')
        self.assertEqual(self.api.issues[self.number]['state'], 'open')
        problem = self.state()['google_primary']['problems'][0]
        self.assertEqual(problem['reason'], 'google-primary-technical-navigation-unavailable')
        self.assertEqual(problem['observation'], observation)
        found = context(self.work, self.number)
        with patch('bass_maps_owner.references', return_value=[
                (('Food Standards Agency', FSA), 'Black Bull', '32 Post Street', 'PE29 2AB', None)]):
            self.assertEqual(secondary_disagreements(*found[3:]), [])
        self.evidence.primary = lambda *_: (_ for _ in ()).throw(
            MapsHold('google-primary-ambiguous-building-panel', observation=observation))
        self.assertEqual(self.review(mail=True), 'google-primary-ambiguous')
        record = self.state()['google_primary']
        self.assertEqual(record['outcome'], 'google_primary_ambiguous')
        self.assertEqual(record['problems'][0]['observation'], observation)
        self.assertFalse(record['panels'])
        self.assertEqual(self.state()['status'], 'publisher_review')
        self.assertTrue(any('Non-authoritative Google observation' in comment['body'] for comment in self.api.comments))
        self.assertEqual(self.review(mail=True), 'google-primary-ambiguous')
        self.assertFalse(self.sent or self.published)

    def test_google_only_link_approval_stages_exact_link_and_rejects_panel_drift(self):
        self.case(fields={'postal_directions': 'owner_retained', 'maps_point': 'approved_saved_point'})
        cid = '1221552436467286256'
        self.evidence.primary = lambda row, location, entry, registry, requested: NamedPlace(
            cid, row['pub_name'], '248 Slag Lane, Lowton, WA3 2EY', location['lat'], location['lng'],
            'ChIJabcdefghijklmnop')
        self.assertEqual(self.review(mail=True), 'awaiting-original-owner-reply')
        self.assertEqual(self.state()['question']['field'], 'maps_link')
        self.assertFalse(self.published)
        self.assertEqual(self.state()['google_primary']['panels'][0]['place_id'], 'ChIJabcdefghijklmnop')
        self.reply('Approve')
        baseline, head = self.work.root, self.work.head
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            for name in (*RELEASE_FILES, *EXTRAS, 'audit/closed-review-decisions.json'):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                data = (baseline / name).read_bytes()
                path.write_bytes(data if path.suffix == '.pdf' else data.replace(b'\r\n', b'\n'))
            self.work.root = source

            def publish(target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
                self.assertEqual(authorize(self.work, payload, evidence)[2], scope)
                self.assertEqual(effect, {'google_listing': {'maps_url': f'https://www.google.com/maps?cid={cid}'}})
                self.assertEqual(read_json(target / 'directory-release.json')['locations'][self.rams],
                                 dict(self.public[1]['locations'][self.rams], **effect))
                self.assertEqual((target / 'pubs.csv').read_bytes(), (source / 'pubs.csv').read_bytes())
                self.assertEqual((target / 'latest-bass-directory.pdf').read_bytes(),
                                 (source / 'latest-bass-directory.pdf').read_bytes())
                return 'protected-test-receipt'

            self.assertEqual(review(self.work, self.number, self.evidence, publish, date.today()),
                             'protected-test-receipt')
            self.evidence.primary = lambda row, location, entry, registry, requested: NamedPlace(
                cid, row['pub_name'], '249 Slag Lane, Lowton, WA3 2EY', location['lat'], location['lng'],
                'ChIJabcdefghijklmnop')
            self.assertEqual(self.review(), 'evidence-retry-due')
            self.assertFalse(self.published)
        self.assertEqual(self.work.head, head)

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
                           scope, self.evidence, reply, OWNER['login'], date.today())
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
        self.assertEqual({key: question['proposal'][key] for key in ('action', 'street', 'postcode')},
                         {'action': 'maps-directions', 'street': '248 Slag Lane', 'postcode': 'WA3 2ED'})
        self.assertEqual(question['street'], '248 Slag Lane')
        self.assertIn('https://www.google.com/maps?cid=1221552436467286255', self.sent[0]['body'])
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

        self.evidence.primary = lambda *args: (_ for _ in ()).throw(MapsHold('google-primary-technical-browser'))
        self.assertIsNone(authorize(self.work, payload, self.evidence))
        self.assertEqual(self.review(mail=True), 'evidence-check-unavailable')
        self.assertEqual(self.state()['question'], old)

        self.evidence.primary = lambda *args: self.rams_panel(*args, address='17 Oak Road, Lowton, WA3 2AB')
        self.assertEqual(self.review(mail=True), 'superseded')
        question = self.state()['question']
        self.assertNotEqual(old['id'], question['id'])
        self.assertEqual({key: question['proposal'][key] for key in ('action', 'street', 'postcode')},
                         {'action': 'maps-directions', 'street': '17 Oak Road', 'postcode': 'WA3 2AB'})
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
                for outcome, code in (('closed-reassessed', 0), ('already-reassessed', 0),
                                      ('existing-disposition-or-reply-held', 1), ('reassessment-held', 1),
                                      ('google-primary-technical', 1), ('google-primary-conflict', 1)):
                    notice.return_value = outcome
                    self.assertEqual(main(env), code)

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
        # Real anchored, open cases with actionable publisher assessment work.
        # Unbound numbers cannot be used to exercise the scheduled batch.
        for row in self.public[1]['rows'][:10]:
            self.case(row['venue_id'])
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
                    patch('bass_maps_owner.review', return_value='awaiting-original-owner-reply') as review_batch:
                main(env)
                main(env)
            self.assertEqual(len(review_batch.call_args_list), 2 * MAX_CASES)
            numbers = [call.args[1] for call in review_batch.call_args_list]
            self.assertEqual(len(set(numbers)), 2 * MAX_CASES)
            self.assertTrue(all(not call.kwargs['allow_mail'] for call in review_batch.call_args_list))
            self.assertTrue(all(call.kwargs['scheduled'] for call in review_batch.call_args_list))

    def test_publisher_priorities_and_bounded_legacy_technical_assessment(self):
        self.case()
        self.review()
        self.reply(f'Use directions address: {ADDRESS["address"]}')
        approval = self.number
        self.case(BEACH)
        windows = self.number
        update(self.work, context(self.work, windows), status='scheduled', due='2026-12-12T06:00:00+00:00')
        self.case(BENCH)
        technical = self.number
        update(self.work, context(self.work, technical), visits=2, attempts=2)
        self.evidence.primary = Mock(side_effect=MapsHold('google-primary-technical-browser-unavailable'))
        assess(self.work, context(self.work, technical), self.evidence, allow_mail=False, notice_only=False)
        self.assertNotIn('investigation', self.state())
        self.case(BLACK_BULL)
        ordinary = self.number
        order, cohorts = publisher_batch(self.work, DAY, allow_mail=True)
        self.assertEqual(order, [approval, technical, ordinary])
        self.assertEqual(cohorts[windows], 'windows-reserved')
        from tests.rehearse_investigation_lifecycle import report

        issues = list(self.api.issues.values())
        comments = {str(issue['number']): self.api.thread_comments(issue['number']) for issue in issues}
        projection = report(issues, comments, DAY, 4)
        self.assertEqual(projection['publisher_next'], order)
        self.assertIn(approval, projection['reply_proofs_needed'])
        self.assertEqual(projection['projection']['publisher_attempts'][technical], 3)

        for offset in range(3):
            day = DAY + timedelta(days=offset)
            self.assertEqual(review(self.work, technical, self.evidence, None, day, scheduled=True),
                             'google-primary-technical')
            state = context(self.work, technical)[1]
            self.assertEqual(state['investigation']['attempts'], offset + 1)
            self.assertEqual(state['visits'], 2)
            calls = self.evidence.primary.call_count
            held = review(self.work, technical, self.evidence, None, day, scheduled=True)
            self.assertEqual(held, 'investigation-exhausted' if offset == 2 else 'investigation-not-due')
            self.assertEqual(self.evidence.primary.call_count, calls)
        _, cohorts = publisher_batch(self.work, DAY + timedelta(days=3), allow_mail=True)
        self.assertEqual(cohorts[technical], 'investigation-exhausted')
        self.assertEqual(self.api.issues[technical]['state'], 'open')
        self.assertFalse(self.sent or self.published)

    def test_persistent_readbacks_leave_capacity_for_other_priority_groups(self):
        cohorts = dict.fromkeys(range(1, 7), 'readback')
        cohorts.update({7: 'technical', 8: 'assessment'})
        batches = [publisher_order(cohorts, DAY + timedelta(days=offset))[:MAX_CASES] for offset in range(2)]
        self.assertTrue(all(len(set(batch[:3])) == 3 and set(batch[:3]) <= set(range(1, 7)) for batch in batches))
        self.assertEqual({batch[-1] for batch in batches}, {7, 8})

    def test_alternating_reservations_cover_every_member_of_stable_groups(self):
        for size in (4, 8):
            with self.subTest(size=size):
                readbacks, technical, assessments = [set(range(start, start + size)) for start in (1, 11, 21)]
                cohorts = {**dict.fromkeys(readbacks, 'readback'), **dict.fromkeys(technical, 'technical'),
                           **dict.fromkeys(assessments, 'assessment')}
                reversed_cohorts = dict(reversed(list(cohorts.items())))
                orders = [publisher_order(cohorts, DAY + timedelta(days=offset)) for offset in range(2 * size)]
                for offset, order in enumerate(orders):
                    self.assertEqual(sorted(order), sorted(cohorts))
                    self.assertEqual(order, publisher_order(reversed_cohorts, DAY + timedelta(days=offset)))
                    self.assertTrue(set(order[:3]) <= readbacks)
                self.assertEqual({number for order in orders[:size] for number in order[:3]}, readbacks)
                first_turn, second_turn = ({order[3] for order in orders[start::2]} for start in (0, 1))
                self.assertIn(first_turn, (technical, assessments))
                self.assertEqual(second_turn, assessments if first_turn == technical else technical)

    def test_rotates_partial_allocations_with_and_without_a_reserved_slot(self):
        for size in (4, 8):
            for technical_size, technical_slots in ((1, 1), (size, 2)):
                with self.subTest(size=size, technical_size=technical_size):
                    technical = set(range(11, 11 + technical_size))
                    assessments = set(range(21, 21 + size))
                    cohorts = {1: 'readback', **dict.fromkeys(technical, 'technical'),
                               **dict.fromkeys(assessments, 'assessment')}
                    batches = [publisher_order(cohorts, DAY + timedelta(days=offset))[:MAX_CASES]
                               for offset in range(size)]
                    split = 1 + technical_slots
                    for batch in batches:
                        self.assertEqual(batch[0], 1)
                        self.assertTrue(set(batch[1:split]) <= technical)
                        self.assertTrue(set(batch[split:]) <= assessments)
                    self.assertEqual({number for batch in batches for number in batch[1:split]}, technical)
                    self.assertEqual({number for batch in batches for number in batch[split:]}, assessments)

    def test_single_stable_group_keeps_four_case_rotation(self):
        for size in (4, 8):
            with self.subTest(size=size):
                cohorts = dict.fromkeys(reversed(range(1, size + 1)), 'assessment')
                first, second = [publisher_order(cohorts, DAY + timedelta(days=offset))[:MAX_CASES]
                                 for offset in range(2)]
                self.assertEqual(first, sorted(first))
                self.assertEqual(second, sorted(second))
                self.assertEqual(set(first + second), set(cohorts))
                self.assertEqual(len(set(first) & set(second)), 8 - size)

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
