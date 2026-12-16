"""Exercise the production review, protected publisher handoff, audit and replay offline."""

from copy import deepcopy
from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote_plus

from bass_maps_assessment import panel_details, published_details
from bass_maps_case_intake import API_ISSUES, ISSUES, Intake
from bass_maps_cases import AMBIGUOUS, IDENTITY, PIN, RECEIPT_VERSION, digest, signatures
from bass_maps_direct import intent
from bass_maps_followthrough import initial_state, journal_comment, journal_states, read_journal, request_for
from bass_maps_owner import authorize, context, make_question, question_introduction, recover, reply_scope, review, update
from bass_pin_review import PinCases
from hermes_bass_maps_cases import keep_followups, verify_receipt
from tests.rehearse_direct_owner import ReplyApi, fixture_workflow, forbidden
from venue_owner_candidate import stage_maps
from venue_owner_evidence import Evidence
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash, receipt_key, receipts
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import main, replay_maps
from venue_review_cases import BOT


ISSUE = 213
VENUE = 'v-f0000000-0000-4000-8000-000000000001'
SECOND = 'v-f0000000-0000-4000-8000-000000000002'
POSTCODE = 'AB1 1XY'
NEW_STREET = '17 Sample Road'
NEW_POSTCODE = 'AB1 2XY'
DAY = date(2030, 1, 1)
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
OLD = '2029-12-31T12:00:00Z'


def row_for(venue, name):
    return dict(venue_id=venue, pub_name=name, place_name='Exampleton', postcode=POSTCODE, brewery='Example')


def issue_with(body):
    return dict(number=ISSUE, id=9200013, html_url=f'{ISSUES}/{ISSUE}', user=BOT, title='Fictional Maps review',
                body=body, labels=[{'name': 'Investigating'}], assignees=[], milestone=None, locked=False,
                comments=0, state='open')


def comment_with(identifier, body):
    return dict(id=identifier, node_id=f'fictional_{identifier}', user=BOT, body=body, created_at=OLD, updated_at=OLD,
                performed_via_github_app={'slug': 'github-actions'}, author_association='NONE',
                issue_url=f'{API_ISSUES}/{ISSUE}', html_url=f'{ISSUES}/{ISSUE}#issuecomment-{identifier}')


class DirectOwnerTests(unittest.TestCase):
    def setUp(self):
        self.row = row_for(VENUE, 'Example Arms')
        second = row_for(SECOND, 'Example Arms (directory alias)')
        self.location = dict(lat=51.5, lng=-0.1, precision='venue')
        self.entry = dict(listing={k: v for k, v in self.row.items() if k != 'venue_id'},
                          location_approvals=[{'approved_point': {'lat': 51.5, 'lng': -0.1}}])
        self.release = dict(release_id='e' * 64, rows=[self.row, second], trading_notices={},
                            locations={VENUE: self.location, SECOND: self.location.copy()})
        self.registry = dict(venues={VENUE: self.entry,
                                     SECOND: {'listing': {k: v for k, v in second.items() if k != 'venue_id'}}})
        self.binding = signatures(self.row, self.location)['binding_signature']
        self.case = [VENUE, self.binding, 'a' * 64, AMBIGUOUS, [[AMBIGUOUS, '2029-12-31', 'search']]]
        self.anchor = f'<!-- bass-maps-audit-evidence:v1:{VENUE}:named-listing:{self.case[2]} -->'

    def boot(self, *, scheduled=False, **changes):
        issue = issue_with(f'{self.anchor}\n<!-- bass-maps-audit-case:{VENUE}:named-listing -->')
        state = initial_state(issue, self.case, self.row, self.location, self.entry, None)
        state.update(status='scheduled' if scheduled else 'publisher_review', visits=0 if scheduled else 2,
                     attempts=0 if scheduled else 2, checks=[],
                     due='2030-01-01T06:00:00+00:00' if scheduled else None)
        state.update(changes)
        record = f'<!-- bass-maps-audit-record:v1:{issue["id"]}:{VENUE}:named-listing -->'
        self.install(issue, [comment_with(1001, f'{self.anchor}\n{record}'), comment_with(1002, journal_comment(state))])
        return state

    def named_observation(self, cid='1161', name='Example Arms', code=POSTCODE):
        label = quote_plus(f'{name}, {code}')
        url = (f'https://www.google.com/maps/place/{label}/@51.5,-0.1,20z/'
               f'data=!1s0x23:0x{int(cid):x}!8m2!3d51.501!4d-0.1')
        return [VENUE, self.binding, self.case[2], PIN, [[PIN, '2029-12-31', url]]]

    def install(self, issue, comments):
        issue['comments'] = len(comments)
        self.api = ReplyApi([issue], {str(ISSUE): comments}, ISSUE)
        self.workflow = fixture_workflow(self.api, self.release, self.registry)

    def latest(self):
        return read_journal(self.api.issues[ISSUE], self.api.comments[ISSUE], VENUE)

    def review(self, event=None, *, evidence=None, publish=forbidden):
        return review(self.workflow, ISSUE, evidence, publish, DAY, event=event, allow_mail=True)

    def receipt(self, cases=(), **kwargs):
        identity = dict(source_commit=self.workflow.head, release_id=self.release['release_id'])
        payload = dict(source=self.workflow.head, release=identity['release_id'], cases=list(cases), audit='b' * 32,
                       browser='c' * 32, part=1, finished=NOW.isoformat(), **kwargs)
        receipt = dict(v=RECEIPT_VERSION, correlation='fictional', run_id=1, audit=payload['audit'],
                       browser=payload['browser'], part=1, payload_sha256=digest(payload), cases=[])
        Intake(self.api, payload, (identity, self.workflow.bundle, self.workflow.registry), now=NOW).run(receipt)
        return payload, receipt

    def test_full_decision_resumes_close_and_credits_v4_without_mutating_listing(self):
        original = self.boot(scheduled=True)
        event = self.api.inject('  eVeRyThInG  is correct! ')
        self.api.fail_close = True
        with self.assertRaisesRegex(OSError, 'closure'):
            self.review(event)
        self.assertEqual(self.latest()['direct_decision']['action'], 'keep-listing')
        self.assertIn('existing verification status', self.api.comments[ISSUE][-1]['body'])
        self.api.fail_close = False
        self.assertEqual(replay_maps(self.workflow, ISSUE, event['comment']['id'], None, forbidden, DAY), 'closed')
        self.assertEqual(self.review(event), 'already-recorded')
        self.assertEqual([method for method, *_ in self.api.mutations], ['POST', 'PATCH'])
        self.assertEqual((self.workflow.bundle, self.workflow.registry), (self.release, self.registry))
        payload, receipt = self.receipt()
        store = {str(original['issue_id']): dict(issue=ISSUE, revision=1, case=self.case,
                                                 request=request_for(original), status='scheduled')}
        keep_followups(store, payload, verify_receipt(receipt, payload, 1, 'fictional'))
        self.assertIsNone(store[str(original['issue_id'])]['request'])
        _, future = self.receipt([self.case])
        self.assertEqual(future['cases'][0]['disposition'], 'closed_identical')
        self.assertNotIn('direct_decision', future['cases'][0]['followup'])
        self.assertEqual(len(self.api.mutations), 2)

    def test_issue_comment_workflow_routes_a_named_direct_reply(self):
        self.boot()
        event = self.api.inject('Everything is correct')
        event.update(action='created', sender=event['comment']['user'], repository={'full_name': REPOSITORY})
        env = {'GITHUB_EVENT_NAME': 'issue_comment', 'GITHUB_EVENT_PATH': 'fictional-event',
               'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID),
               'GITHUB_REF': 'refs/heads/main', 'GH_TOKEN': 'unusable-fixture'}
        with patch('sys.argv', ['venue_owner_workflow.py', 'intake']), \
                patch('venue_owner_workflow.Path') as event_path, \
                patch('venue_owner_workflow.BassGitHub', return_value=self.api), \
                patch('venue_owner_workflow.git', return_value=self.workflow.head), \
                patch('venue_owner_workflow.workflow_at', return_value=self.workflow), \
                patch('venue_owner_workflow.production_publish', side_effect=forbidden) as publish, \
                patch('builtins.print') as output:
            event_path.return_value.read_text.return_value = json.dumps(event)
            main(env)
        output.assert_called_once_with('closed')
        publish.assert_not_called()

    def test_pin_changes_only_pin_disposition_and_later_full_reply_is_usable(self):
        fields = dict(directory_postcode='source_preserved', postal_directions='no_discrepancy',
                      maps_point='check_marker_disagreement', maps_name='check_named_business',
                      maps_link='checked_destination_change')
        self.boot(scheduled=True, fields=fields)
        self.assertEqual(self.review(self.api.inject('The pin is correct.')), 'publisher_review')
        self.assertEqual(self.latest()['fields'], dict(fields, maps_point='owner_retained'))
        self.assertIsNone(request_for(self.latest()))
        self.assertEqual(self.latest()['direct_decision']['remaining'], ['maps_link'])
        self.assertIn('Still open: visitor Maps link', self.api.comments[ISSUE][-1]['body'])
        _, receipt = self.receipt([self.case], recheck={'issue': ISSUE})
        self.assertEqual(receipt['cases'][0]['disposition'], 'recheck_held')
        checker = PinCases(self.workflow, {'source_commit': self.workflow.head, 'release_id': self.release['release_id']},
                           write=False, allow_mail=False)
        self.assertEqual(checker.named(VENUE, dict(status='ambiguous', metres=None, at=OLD), False), (ISSUE, 'unchanged'))
        self.assertEqual(self.review(self.api.inject('Everything is correct')), 'closed')

    def test_same_multiword_name_stays_settled_in_both_review_routes(self):
        place = NamedPlace('1161', self.row['pub_name'], f'{NEW_STREET}, {POSTCODE}', 51.501, -0.1)
        self.location['google_listing'] = {'maps_url': place.link}
        panel = panel_details(place)
        observation = self.named_observation()

        # An exact panel on the case and a browser observation of it are the same evidence.
        assessment = dict(at=OLD, current=published_details(self.row, self.location), panels=[panel],
                          problems=[], reasons=[], supplementary=[], outcome='google_primary_conflict')
        self.boot(google_primary=assessment)
        self.assertEqual(self.review(self.api.inject('The pin is correct')), 'closed')
        _, repeated = self.receipt([observation])
        self.assertEqual(repeated['cases'][0]['disposition'], 'closed_identical')
        self.assertEqual([method for method, *_ in self.api.mutations], ['POST', 'PATCH'])

        # A fresh pin panel matches the compact name saved by the browser route.
        self.case = observation
        self.boot()
        self.assertEqual(self.latest()['material'][0][2], 'examplearms')
        self.assertEqual(self.review(self.api.inject('The pin is correct')), 'closed')
        result = dict(status='gap', metres=111, at=OLD, panel=panel, proposal=(None, {}, None))
        checker = PinCases(self.workflow, {'source_commit': self.workflow.head, 'release_id': self.release['release_id']},
                           write=False, allow_mail=False)
        self.assertEqual(checker.named(VENUE, result, False), (ISSUE, 'closed-preserved'))

    def test_pin_retention_leaves_distinct_cid_postcode_and_name_conflicts_open(self):
        self.location['google_listing'] = {'maps_url': 'https://www.google.com/maps?cid=1161'}
        for cid, name, code, field in (
                ('1162', 'Example Arms', POSTCODE, 'maps_link'),
                ('1161', 'Example Arms', NEW_POSTCODE, 'postal_directions'),
                ('1161', 'Other Arms', POSTCODE, 'maps_name')):
            with self.subTest(field=field):
                self.case = self.named_observation(cid, name, code)
                original = self.boot()
                self.assertEqual(self.review(self.api.inject('The pin is correct')), 'publisher_review')
                self.assertEqual(self.latest()['direct_decision']['remaining'], [field])
                self.assertEqual(self.latest()['fields'], dict(original['fields'], maps_point='owner_retained'))
                self.assertEqual(self.api.issues[ISSUE]['state'], 'open')

    def test_dismissal_applies_to_same_evidence_and_new_identity_can_reopen(self):
        self.boot()
        self.assertEqual(self.review(self.api.inject('Ignore this discrepancy')), 'closed')
        _, repeat = self.receipt([self.case])
        self.assertEqual(repeat['cases'][0]['disposition'], 'closed_identical')
        # An actual new named candidate is materially different. Let this one
        # offline intake reopen the same issue using a constrained in-memory response.
        base_request = self.api.request

        def request(method, endpoint, payload=None):
            if method == 'PATCH' and endpoint == f'/{ISSUE}' and payload == {'state': 'open'}:
                self.api.issues[ISSUE].update(payload)
                return deepcopy(self.api.issues[ISSUE])
            return base_request(method, endpoint, payload)

        url = 'https://www.google.com/maps/place/Other/@51.5,-0.1,20z/data=!1s0x23:0x489!8m2!3d51.51!4d-0.1'
        changed = [VENUE, self.binding, 'd' * 64, IDENTITY, [[IDENTITY, '2030-01-01', url]]]
        with patch.object(self.api, 'request', side_effect=request):
            _, result = self.receipt([changed])
        self.assertEqual(result['cases'][0]['disposition'], 'changed_closed_for_review')
        self.assertEqual(self.api.issues[ISSUE]['state'], 'open')

    def test_unauthorized_edited_stale_and_ambiguous_replies_have_no_effect(self):
        for body in ('Approve', '> Everything is correct', 'Not everything is correct', 'Everything is correct?',
                     'I said “The pin is correct”', 'The pin is correct, move it'):
            self.assertIsNone(intent(body))
            self.boot()
            self.assertEqual(self.review(self.api.inject(body)), 'ignored')
            self.assertEqual(self.api.mutations, [])
        for scenario in ('locked', 'edited', 'foreign', 'pr', 'automation', 'event-mismatch', 'superseded',
                         'early-reply', 'stale-listing', 'edited-anchor', 'conflicting-case'):
            with self.subTest(scenario=scenario):
                self.boot()
                event = self.api.inject('Everything is correct')
                live = self.api.comments[ISSUE][-1]
                if scenario == 'locked':
                    self.api.issues[ISSUE]['locked'] = True
                if scenario == 'edited':
                    self.api.edited.add(live['id'])
                if scenario == 'foreign':
                    live['user'] = event['comment']['user'] = dict(id=7, login='fictional-other', type='User')
                if scenario == 'pr':
                    self.api.issues[ISSUE]['pull_request'] = {}
                if scenario == 'automation':
                    live['performed_via_github_app'] = event['comment']['performed_via_github_app'] = {'id': 1}
                if scenario == 'event-mismatch':
                    event['comment']['body'] = 'The pin is correct'
                if scenario == 'superseded':
                    self.api.inject('Wait for my next reply.')
                if scenario == 'early-reply':
                    live['created_at'] = live['updated_at'] = '2029-12-30T12:00:00Z'
                    event['comment'] = deepcopy(live)
                if scenario == 'stale-listing':
                    self.workflow.bundle['locations'][VENUE]['google_listing'] = {'maps_url': 'https://www.google.com/maps?cid=1161'}
                if scenario == 'edited-anchor':
                    self.api.comments[ISSUE][0]['updated_at'] = '2029-12-31T13:00:00Z'
                if scenario == 'conflicting-case':
                    duplicate = dict(self.api.issues[ISSUE], number=ISSUE + 1, id=31, html_url=f'{ISSUES}/{ISSUE + 1}')
                    self.api.issues[ISSUE + 1] = duplicate
                self.assertIn(self.review(event), {'direct-reply-held', 'superseded'})
                self.assertEqual(self.api.mutations, [])

    def test_clarification_once_for_missing_address_or_second_listing(self):
        self.boot()
        for body in ('Use this address instead.', 'These are duplicates'):
            self.assertEqual(self.review(self.api.inject(body)), 'clarification-recorded')
            self.assertEqual(self.review(self.api.inject(body)), 'already-recorded')
        self.assertEqual([method for method, *_ in self.api.mutations], ['POST', 'POST'])
        self.assertIn('second directory listing', self.api.comments[ISSUE][-2]['body'])

    def test_pair_records_choice_and_dismisses_without_touching_either_record(self):
        pair = f'<!-- bass-pin-duplicate:v1:{VENUE}:{SECOND} -->'
        issue = issue_with(pair)
        anchor = f'<!-- bass-pin-duplicate-record:v1:{issue["id"]}:{VENUE}:{SECOND}:{"a" * 64} -->'
        self.install(issue, [comment_with(1001, anchor)])
        self.assertEqual(self.review(self.api.inject(f'Keep listing {VENUE} as the survivor')), 'duplicate-survivor-held')
        event = self.api.inject('These are duplicates.')
        self.assertEqual(self.review(event), 'duplicate-proposed')
        self.assertEqual(self.review(event), 'already-recorded')
        prompt = self.api.comments[ISSUE][-1]['body']
        self.assertIn(VENUE, prompt)
        self.assertIn(SECOND, prompt)
        self.assertEqual(self.review(self.api.inject(f'Keep listing {SECOND} as the survivor')), 'duplicate-confirmed')
        self.assertEqual(self.api.issues[ISSUE]['state'], 'open')
        self.assertEqual(self.review(self.api.inject('Ignore this discrepancy')), 'closed')
        self.assertEqual((self.workflow.bundle, self.workflow.registry), (self.release, self.registry))

    def test_pair_confirmation_is_bound_to_both_public_listings(self):
        issue = issue_with(f'<!-- bass-pin-duplicate:v1:{VENUE}:{SECOND} -->')
        anchor = f'<!-- bass-pin-duplicate-record:v1:{issue["id"]}:{VENUE}:{SECOND}:{"a" * 64} -->'
        self.install(issue, [comment_with(1001, anchor)])
        self.assertEqual(self.review(self.api.inject('These are duplicates')), 'duplicate-proposed')
        self.workflow.bundle['locations'][SECOND]['lat'] += 0.001
        choice = self.api.inject(f'Keep listing {VENUE} as the survivor')
        self.assertEqual(self.review(choice), 'duplicate-survivor-held')
        self.assertEqual([method for method, *_ in self.api.mutations], ['POST'])

    def test_existing_question_still_accepts_the_original_retain_reply(self):
        self.boot()
        found = context(self.workflow, ISSUE)
        question = make_question(found, 'postal_directions', address=dict(street=NEW_STREET, postcode=NEW_POSTCODE))
        update(self.workflow, found, question=question, status='owner_question')
        event = self.api.inject(question['retain'])
        self.assertEqual(self.review(event), 'publisher_review')
        self.assertEqual(self.latest()['fields']['postal_directions'], 'owner_retained')
        self.assertIsNone(self.latest().get('direct_decision'))

    def test_pin_reply_keeps_the_existing_link_question_and_its_introduction(self):
        self.boot()
        found = context(self.workflow, ISSUE)
        place = NamedPlace('1161', self.row['pub_name'], f'{NEW_STREET}, {POSTCODE}', 51.5, -0.1)
        question = make_question(found, 'maps_link', checked={place.cid: place})
        update(self.workflow, found, question=question, status='owner_question')
        introduction = question_introduction(self.api.comments[ISSUE], question)
        pin_reply = self.api.inject('The pin is correct')
        self.assertEqual(self.review(pin_reply), 'owner_question')
        retained = deepcopy(self.api.comments[ISSUE][-1])
        self.assertEqual(self.latest()['question'], question)
        self.assertEqual(question_introduction(self.api.comments[ISSUE], question), introduction)
        self.assertEqual(self.review(self.api.inject('Keep existing')), 'closed')
        states = journal_states(self.api.issues[ISSUE], self.api.comments[ISSUE], VENUE)
        self.assertEqual(states[-2]['last_owner_disposition']['owner'], receipt_key(self.api.issues[ISSUE], pin_reply['comment']))
        self.assertEqual(states[-1]['fields']['maps_link'], 'owner_retained')
        self.assertEqual(states[-1]['fields']['maps_point'], 'owner_retained')
        self.assertIn(retained, self.api.comments[ISSUE])
        self.assertEqual(question_introduction(self.api.comments[ISSUE], question), introduction)

    def test_uncertain_addresses_cannot_supply_authority(self):
        self.boot()
        question = make_question(context(self.workflow, ISSUE), 'postal_directions',
                                 address=dict(street=NEW_STREET, postcode=NEW_POSTCODE))
        for street in ('Maybe 17 Sample Road', '17 Sample Road if open', '17 Sample Road but check',
                       'Not 17 Sample Road', "Don't use 17 Sample Road", '17 Sample Road or 19 Sample Road'):
            with self.subTest(street=street):
                self.assertEqual(intent(f'Use this address instead: {street}, {NEW_POSTCODE}'),
                                 {'action': 'invalid-address'})
                self.assertIsNone(reply_scope(f'Use directions address: {street}, {NEW_POSTCODE}', question))
        first = self.api.inject(f'Use this address instead: maybe {NEW_STREET}, {NEW_POSTCODE}')
        self.assertEqual(self.review(first), 'clarification-recorded')
        self.assertIsNone(self.latest().get('direct_directions'))

    def test_directions_use_canonical_panel_and_require_public_and_rendered_readback(self):
        self.boot()
        primary = Mock(return_value=NamedPlace('1161', self.row['pub_name'], f'{NEW_STREET}, {NEW_POSTCODE}',
                                               self.location['lat'], self.location['lng']))
        evidence = Evidence(opener=forbidden, primary=primary)
        expected = dict(street=NEW_STREET, postcode=NEW_POSTCODE, directory_postcode=POSTCODE,
                        owner_reviewed=True, checked_at=DAY.isoformat())

        def stage(root, target, tag, case, row, scope, sources, reply, actor, day):
            def release_writer(*args, **kwargs):
                self.assertEqual(registry['venues'][VENUE]['reviewed_postal_address']['street'], NEW_STREET)

            def read(path):
                return {'venues': self.registry['venues']} if path.name == 'venue-registry.json' else (
                    dict(locations={VENUE: dict(self.location, directions_address=expected)})
                    if path.name == 'directory-release.json' else {'coordinates': {}})

            registry = deepcopy(self.registry)
            with patch('venue_owner_candidate.read_rows', return_value=[self.row]), \
                    patch('venue_owner_candidate.read_json', side_effect=read), \
                    patch('venue_owner_candidate.write_release', side_effect=release_writer):
                return stage_maps(target, root, row, scope, sources, reply, actor, day, registry, self.location)

        publish = Mock(return_value='awaiting-readback')
        with patch('venue_owner_candidate.stage', side_effect=stage) as candidate_stage:
            rejected = self.api.inject(f'Use this address instead: 99 Bogus Road, {NEW_POSTCODE}')
            self.assertEqual(self.review(rejected, evidence=evidence, publish=publish), 'directions-evidence-held')
            publish.assert_not_called()
            self.assertEqual((self.workflow.bundle, self.workflow.registry), (self.release, self.registry))
            previous = dict(issue=ISSUE, head=self.workflow.head, evidence=digest(self.latest()['direct_directions']),
                            comment=rejected['comment']['id'], hash=body_hash(rejected['comment']['body']),
                            intent={'action': 'maps-directions'})

            live = self.workflow.bundle['locations'][VENUE]
            live['directions_address'] = dict(street='41 Other Road', postcode=POSTCODE)
            self.assertEqual(self.review(rejected, evidence=evidence, publish=publish), 'superseded')
            self.assertIsNone(authorize(self.workflow, previous, evidence))
            live.pop('directions_address')
            candidate_stage.assert_called_once()

            event = self.api.inject(f'Use this address instead:\n{NEW_STREET}\n{NEW_POSTCODE}.')
            self.assertEqual(intent(event['comment']['body'])['action'], 'maps-directions')
            self.assertIsNone(authorize(self.workflow, previous, evidence))
            self.assertEqual(self.review(event, evidence=evidence, publish=publish), 'awaiting-readback')
            self.assertEqual(self.review(rejected, evidence=evidence, publish=publish), 'direct-reply-held')
            self.assertEqual(candidate_stage.call_count, 2)

        _, key, number, payload, tag, *_ = publish.call_args.args
        self.assertIsNotNone(authorize(self.workflow, payload, evidence))
        self.workflow.record(number, 'staged', key, 'Fictional candidate staged', 'a' * 40)
        self.workflow.effect_on_main = lambda candidate, actual_tag, actual_key: (
            candidate, actual_tag, actual_key) == ('a' * 40, tag, key)
        entry = self.workflow.registry['venues'][VENUE]
        live['directions_address'] = dict(expected, postcode=POSTCODE)
        entry['reviewed_postal_address'] = dict(live['directions_address'], review_url=event['comment']['html_url'],
                                                scope='maps-directions')
        self.assertIsNone(recover(self.workflow, ISSUE, today=DAY))
        self.assertIsNone(authorize(self.workflow, payload, evidence))

        live['directions_address'] = expected
        entry['reviewed_postal_address'].update(expected)
        self.assertIsNone(authorize(self.workflow, payload, evidence))
        self.api.commit = self.workflow.head = 'a' * 40
        self.assertIsNone(authorize(self.workflow, dict(payload, head=self.workflow.head), evidence))
        self.workflow.public = lambda: False
        self.workflow.binding_time = lambda *_: '2030-01-01T00:00:00+00:00'
        self.assertEqual(recover(self.workflow, ISSUE, today=DAY), 'awaiting-readback')
        self.assertEqual(self.api.issues[ISSUE]['state'], 'open')
        self.assertEqual(self.review(event, evidence=evidence, publish=publish), 'awaiting-readback')
        publish.assert_called_once()
        self.workflow.public = lambda: True
        self.workflow.directions_visitor = Mock(side_effect=MapsHold('fictional rendered address mismatch'))
        self.assertEqual(recover(self.workflow, ISSUE, today=DAY.replace(day=2)), 'awaiting-readback')

        retry_issues, retry_comments = deepcopy((self.api.issues, self.api.comments))
        self.workflow.directions_visitor = Mock()
        self.assertEqual(recover(self.workflow, ISSUE, today=DAY.replace(day=3)), 'closed')
        self.workflow.directions_visitor.assert_called_once()
        self.assertEqual(receipts(self.api.comments[ISSUE])['public', key], self.workflow.head)

        self.api.issues, self.api.comments = retry_issues, retry_comments
        self.workflow.directions_visitor = Mock()
        self.api.fail_close = True
        with self.assertRaisesRegex(OSError, 'closure'):
            recover(self.workflow, ISSUE, today=DAY.replace(day=3))
        self.assertEqual(receipts(self.api.comments[ISSUE])['public', key], self.workflow.head)
        self.assertEqual(self.latest()['fields']['postal_directions'], 'directions_readback')
        self.assertEqual(self.latest()['basis'], initial_state(
            self.api.issues[ISSUE], self.case, self.row, live, entry, None)['basis'])
        self.assertEqual(self.latest()['last_owner_disposition']['owner'],
                         receipt_key(self.api.issues[ISSUE], event['comment']))
        before_close = deepcopy(self.api.comments[ISSUE])
        self.api.fail_close = False
        self.assertEqual(replay_maps(self.workflow, ISSUE, event['comment']['id'], evidence, publish, DAY), 'closed')
        self.assertEqual(self.api.comments[ISSUE], before_close)
        self.workflow.directions_visitor.assert_called_once()
        publish.assert_called_once()


if __name__ == '__main__':
    unittest.main()
