"""Offline coverage of split directions and the single-case notice route."""

from copy import deepcopy
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import bass_maps_owner as owner
from bass_maps_assessment import panel_details, same_street
from bass_pin_review import compare
from directory_release import named_marker_approval, venue_key
from tests.rehearse_maps_decisions import Inventory, forbidden, workflow
from venue_inbox_maps import AUDIT_END, present
from venue_owner_candidate import stage_maps
from venue_owner_evidence import Evidence
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import main
from venue_review_cases import BOT


VENUE = 'v-00000000-0000-4000-8000-000000000203'
NUMBER = 703
ISSUE_ID = 98003
DAY = date(2026, 10, 6)
ROW = dict(venue_id=VENUE, pub_name='Kestrel Tap', place_name='Example Town', postcode='AB1 2CD')
STREET = '42 Kestrel Avenue West'
RAW = '42 Kestrel Ave, West, Example Town AB1 2CD'
PLACE = NamedPlace('481517', 'The Kestrel - Example Town', RAW, 52.000095, -1.5)
LOCATION = dict(lat=52.0, lng=-1.5, precision='venue', premises_precision='reference',
                directions_address=dict(street=STREET, postcode=ROW['postcode']),
                google_listing=dict(maps_url=PLACE.link))
OWNER = dict(login=REPOSITORY.split('/')[0], id=OWNER_ID, type='User')
PIN_REPLY = f'Move the pin to Maps CID {PLACE.cid}'
COORDINATES = dict(coordinates={ROW['postcode']: dict(lat=52.0, lng=-1.5)})


class SplitDirectionNoticeTests(unittest.TestCase):
    def setUp(self):
        release = 'a' * 64
        evidence = f'<!-- bass-maps-audit-evidence:v1:{VENUE}:named-listing:{"b" * 64} -->'
        audit = f'<!-- bass-maps-audit-browser:{"c" * 32} release:{release} -->'
        marker = f'<!-- bass-maps-audit-case:{VENUE}:named-listing -->'
        body = f'Fixture audit evidence.\n\n{AUDIT_END}\n\n{audit}\n\n{evidence}\n{marker}'
        issue = dict(number=NUMBER, id=ISSUE_ID, body=body, title='Fictional Maps audit', state='open',
                     user=BOT, comments=0, locked=False, html_url=f'https://github.com/{REPOSITORY}/issues/{NUMBER}')
        self.api = Inventory([issue], {NUMBER: []}, NUMBER)
        self.api.add_comment(NUMBER, f'{evidence}\n'
                             f'<!-- bass-maps-audit-record:v1:{ISSUE_ID}:{VENUE}:named-listing -->', BOT)
        self.sent = []
        self.bundle = dict(release_id=release, rows=[ROW], locations={VENUE: LOCATION}, trading_notices={})
        self.registry = dict(venues={VENUE: dict(listing=ROW, google_listing=dict(
            pub_name=ROW['pub_name'], place_name=ROW['place_name'], postcode=ROW['postcode'],
            matched_name=PLACE.title, maps_url=PLACE.link, checked_at=DAY.isoformat()))})
        self.work = workflow(self.api, self.bundle, self.registry, self.sent)
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.work.root = Path(root.name)
        self.write_pin_inputs(self.work.root)
        self.work.visitor = Mock()
        self.reader = Mock(return_value=PLACE)
        self.evidence = Evidence(opener=forbidden, primary=self.reader)

    def write_pin_inputs(self, path):
        (path / 'pub-coordinates.json').write_text(json.dumps(COORDINATES), encoding='utf-8')
        (path / 'venue-coordinate-overrides.json').write_text('{"venues": {}}', encoding='utf-8')

    def found(self):
        return owner.context(self.work, NUMBER)

    def notice(self, *, allow_mail=True):
        return owner.review(self.work, NUMBER, self.evidence, forbidden, DAY, allow_mail=allow_mail, notice_only=True)

    def reply(self, body, *, publish=forbidden):
        comment = self.api.add_comment(NUMBER, body, OWNER)
        event = dict(action='created', sender=OWNER, issue=deepcopy(self.api.issues[NUMBER]), comment=comment)
        return owner.review(self.work, NUMBER, self.evidence, publish, DAY, event=event)

    def legacy(self):
        found = self.found()
        owner.update(self.work, found, fields=dict(found[1]['fields'], maps_link='candidate_matches_saved_cid'))
        original = replace(PLACE, address=RAW + ', United Kingdom')
        old_panel = dict(panel_details(original), street='42 Kestrel Ave')
        with patch.object(owner, 'primary_panels', return_value=({original.cid: (original, old_panel)}, [])):
            self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(self.found()[1]['question']['proposal']['street'], '42 Kestrel Ave')
        self.reader.reset_mock()

    def assert_pin_only(self):
        issue, state, thread, *_ = self.found()
        self.assertEqual(issue['state'], 'open')
        self.assertEqual(state['fields'], dict(directory_postcode='source_preserved', postal_directions='primary_agrees',
                                              maps_name='primary_agrees', maps_link='exact_visitor_readback',
                                              maps_point='checked_marker_disagreement'))
        question = state['question']
        self.assertEqual(question['field'], 'maps_point')
        self.assertEqual(question['proposal']['action'], 'maps-point')
        self.assertTrue(question['proposal']['pin_review'])
        self.assertTrue(question['proposal']['explicit_pin_cid'])
        self.assertEqual(question['proposal']['cid'], PLACE.cid)
        self.assertEqual(owner.reply_scope('keep existing', question), dict(action='retain', field='maps_point'))
        self.assertIsNone(owner.reply_scope('Approve', question))
        self.assertIsNone(owner.reply_scope('Move the pin to Maps CID 481518', question))
        self.assertIn(PIN_REPLY, question['text'])
        card = present(issue, thread, self.work.bundle, self.work.registry)
        self.assertEqual(card['label'], 'Action required')
        self.assertTrue(card['title'].endswith('to the Maps marker?'))
        opening = card['body'].split('<details>', 1)[0]
        self.assertIn(PIN_REPLY, opening)
        self.assertNotIn('approve', opening.lower())
        self.assertIn(ROW['postcode'], question['text'])
        self.assertEqual((self.work.bundle, self.work.registry), (self.bundle, self.registry))

    def test_parser_and_pin_producer_keep_the_direction_and_real_gap(self):
        for direction in ('West', 'W', 'W.'):
            with self.subTest(direction=direction):
                place = replace(PLACE, address=RAW.replace(', West,', f', {direction},') + ', United Kingdom')
                self.assertTrue(same_street(panel_details(place)['street'], STREET))
                self.reader.return_value = place
                result = compare(self.evidence, ROW, LOCATION, self.registry['venues'][VENUE], self.registry)
                self.assertEqual(result['status'], 'gap')
                self.assertFalse(result['directions_differ'])
        for fragment, expected in (
                ('42 Kestrel Ave, West Example Town', '42 Kestrel Ave'),
                ('42 Kestrel Ave, West', '42 Kestrel Ave'),
                ('42 Kestrel Ave, West, East, Example Town', '42 Kestrel Ave'),
                ('42 Kestrel Ave E, West, Example Town', '42 Kestrel Ave E'),
                ('Unit 2 Kestrel Ave, W, Example Town', 'Unit 2 Kestrel Ave')):
            with self.subTest(fragment=fragment):
                panel = panel_details(replace(PLACE, address=f"{fragment} {ROW['postcode']}"))
                self.assertEqual(panel['street'], expected)
        ranged = panel_details(replace(PLACE, address=RAW.replace('42 ', '42-44 ')))
        self.assertTrue(same_street(ranged['street'], '42 - 44 Kestrel Avenue West'))
        self.assertFalse(same_street(ranged['street'], STREET))

    def test_first_pass_asks_only_about_the_pin(self):
        self.assertEqual(self.notice(), 'notice-accepted')
        question = self.found()[1]['question']
        self.assertEqual(question['field'], 'maps_point')
        self.assertEqual(question['proposal']['action'], 'compare')
        self.assertNotIn('Move the pin to', question['text'])
        self.reader.assert_called_once()
        self.work.visitor.assert_called_once()
        self.assertEqual(len(self.sent), 1)

    def test_legacy_repair_can_defer_mail_and_an_uncertain_delivery_is_sticky(self):
        self.legacy()
        self.assertEqual(self.notice(allow_mail=False), 'awaiting-original-owner-reply')
        self.assert_pin_only()
        self.assertEqual(len(self.sent), 1)
        self.work.send = Mock(side_effect=OSError('Unknown delivery'))
        self.assertEqual(self.notice(), 'notice-uncertain')
        writes = list(self.api.writes)
        self.assertEqual(self.notice(), 'notice-uncertain')
        self.work.send.assert_called_once()
        self.assertEqual(self.reader.call_count, 2)  # Repair check and fresh check before deferred delivery.
        self.assertEqual(self.api.writes, writes)

    def test_previously_mailed_question_is_replaced_once_via_real_notice_entry(self):
        self.legacy()
        issue, _, thread, *_ = self.found()
        previous_card = present(issue, thread, self.work.bundle, self.work.registry)
        self.api.issues[NUMBER].update(title=previous_card['title'], body=previous_card['body'])
        original = self.found()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            event = dict(repository={'full_name': REPOSITORY}, sender=OWNER, inputs={'maps_issue': str(NUMBER)})
            path.write_text(json.dumps(event), encoding='utf-8')
            env = dict(GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                       GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='workflow_dispatch',
                       GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(OWNER_ID), GH_TOKEN='')
            with (patch('sys.argv', ['venue_owner_workflow.py', 'maps-notice']),
                  patch('venue_owner_workflow.Evidence', return_value=self.evidence),
                  patch('venue_owner_workflow.BassGitHub', return_value=self.api),
                  patch('venue_owner_workflow.git', return_value=self.work.head),
                  patch('venue_owner_workflow.workflow_at', return_value=self.work),
                  patch('venue_owner_workflow.production_publish', side_effect=forbidden)):
                self.assertEqual(main(env), 0)
                writes = list(self.api.writes)
                self.assertEqual(main(env), 0)
        self.assert_pin_only()
        issue, state, thread, *_ = self.found()
        self.assertEqual(issue['body'], original[0]['body'])
        self.assertEqual(thread[:len(original[2])], original[2])
        self.assertEqual(state['attempts'], original[1]['attempts'])
        self.assertEqual(state['visits'], original[1]['visits'])
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0]['messageId'], self.sent[1]['messageId'])
        self.assertIn(PIN_REPLY, self.sent[1]['body'])
        self.reader.assert_called_once()
        self.assertEqual(self.reader.call_args.args[-1], PLACE.cid)
        self.work.visitor.assert_called_once()

    def test_matched_name_must_be_exact_and_bound_to_the_current_listing(self):
        registered = self.work.registry['venues'][VENUE]['google_listing']
        for drift in (dict(matched_name=PLACE.title.upper()), dict(matched_name='Other Tap'),
                      dict(maps_url=replace(PLACE, cid='481518').link), dict(place_name='Other Town'),
                      dict(pub_name='Other Kestrel'), dict(postcode='AB1 2CE')):
            with self.subTest(drift=drift):
                self.assertFalse(owner.split_pin_identity(ROW, LOCATION, {'google_listing': dict(registered, **drift)},
                                                          panel_details(PLACE)))
        registered['matched_name'] = PLACE.title.upper()
        self.legacy()
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.reader.assert_not_called()

    def test_pin_proposal_gate_rejects_an_override(self):
        self.legacy()
        overrides = {'venues': {venue_key(ROW): {}}}
        (self.work.root / 'venue-coordinate-overrides.json').write_text(json.dumps(overrides), encoding='utf-8')
        before = self.found()
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.assertEqual(self.found(), before)
        self.work.visitor.assert_not_called()

    def test_keep_reply_retains_only_the_pin_through_the_owner_handler(self):
        self.legacy()
        self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(self.reply('Keep existing'), 'closed')
        state = owner.read_journal(self.api.issues[NUMBER], self.api.comments[NUMBER], VENUE)
        self.assertEqual(state['last_owner_disposition']['field'], 'maps_point')
        self.assertEqual(state['fields']['maps_point'], 'owner_retained')
        self.assertEqual(state['fields']['postal_directions'], 'primary_agrees')
        self.assertEqual(state['fields']['maps_link'], 'exact_visitor_readback')
        self.assertEqual((self.work.bundle, self.work.registry), (self.bundle, self.registry))

    def test_move_reply_checks_the_exact_marker_and_reaches_simulated_publication(self):
        self.legacy()
        self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(self.reply('Approve'), 'unrecognised-reply')
        self.assertIn(PIN_REPLY, self.api.comments[NUMBER][-1]['body'])
        self.assert_pin_only()

        candidate_registry = deepcopy(self.registry)
        candidate_bundle = deepcopy(self.bundle)

        def candidate_read(path):
            if path.name == 'directory-release.json':
                return self.bundle if path.parent == self.work.root else candidate_bundle
            return {'venue-registry.json': self.registry, 'directory-meta.json': {}, 'pub-coordinates.json': COORDINATES}[path.name]

        def simulate_release(target, rows, registry, metadata, points, *, source_root):
            pin = registry['venues'][VENUE]['verified_pin']
            candidate_bundle['locations'][VENUE].update(lat=pin['lat'], lng=pin['lng'], checked_at=DAY.isoformat())

        def simulate_stage(root, target, tag, case, row, scope, evidence, reply, actor, day):
            self.write_pin_inputs(target)
            self.assertEqual(tag, ('maps-audit', VENUE, None))
            self.assertEqual(scope, dict(action='maps-point', cid=PLACE.cid, pin_review=True,
                                         named_place=owner.digest(owner.visitor_approval(PLACE))))
            return stage_maps(target, root, row, scope, evidence, reply, actor, day, candidate_registry, LOCATION)

        def simulate_publish(target, key, number, payload, tag, case, row, scope, reply, evidence, effect):
            self.assertEqual(reply['body'], PIN_REPLY)
            self.assertEqual(payload['intent'], {'action': 'maps-point'})
            self.assertEqual({axis: effect[axis] for axis in ('lat', 'lng')}, PLACE.point)
            self.assertEqual(candidate_bundle['rows'], [ROW])
            self.assertEqual(candidate_bundle['locations'][VENUE], dict(LOCATION, **PLACE.point, checked_at=DAY.isoformat()))
            receipt = named_marker_approval(ROW, candidate_registry['venues'][VENUE])
            self.assertEqual(receipt['comment_id'], reply['id'])
            self.assertEqual(receipt['previous_directions'], LOCATION['directions_address'])
            return 'simulated-publication'

        publish = Mock(side_effect=simulate_publish)
        with (patch('venue_owner_candidate.stage', side_effect=simulate_stage),
              patch('venue_owner_candidate.read_json', side_effect=candidate_read),
              patch('venue_owner_candidate.read_rows', return_value=[ROW]),
              patch('venue_owner_candidate.write_release', side_effect=simulate_release)):
            self.reader.return_value = replace(PLACE, lat=52.000096)
            self.assertEqual(self.reply(f'Move the pin to {PLACE.link}', publish=publish), 'evidence-retry-due')
            publish.assert_not_called()
            self.reader.return_value = PLACE
            self.assertEqual(self.reply(PIN_REPLY, publish=publish), 'simulated-publication')
        publish.assert_called_once()
        self.assertEqual((self.work.bundle, self.work.registry), (self.bundle, self.registry))

    def test_deferred_mail_revalidates_the_marker_and_preserves_the_held_question(self):
        self.legacy()
        self.assertEqual(self.notice(allow_mail=False), 'awaiting-original-owner-reply')
        question = self.found()[1]['question']
        self.reader.return_value = replace(PLACE, lat=52.000096)
        self.assertEqual(self.notice(), 'google-primary-ambiguous')
        self.assertEqual(self.found()[1]['question'], question)
        writes = list(self.api.writes)
        self.assertEqual(self.notice(), 'pin-review-awaiting-fresh-check')
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 1)

    def test_deferred_mail_holds_if_the_exact_registry_name_changes(self):
        self.legacy()
        self.assertEqual(self.notice(allow_mail=False), 'awaiting-original-owner-reply')
        question = self.found()[1]['question']
        self.work.registry['venues'][VENUE]['google_listing']['matched_name'] = PLACE.title.upper()
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.assertEqual(self.found()[1]['question'], question)
        self.reader.assert_called_once()
        self.assertEqual(len(self.sent), 1)

    def test_changed_panel_or_failed_reopen_or_visitor_readback_never_retires_question(self):
        self.legacy()
        before = self.found()
        writes = list(self.api.writes)
        for drift in (
                dict(address=RAW.replace('West', 'East')),
                dict(address=RAW.replace(', West,', ',')),
                dict(address=RAW.replace('42 ', '42-44 ')),
                dict(address=RAW.replace('42 ', 'Unit 2, 42 ')),
                dict(address=RAW.replace('Example Town', 'West Example Town')),
                dict(address=RAW.replace('AB1 2CD', 'AB1 2CE')),
                dict(cid='481518'), dict(title='Other Tap'), dict(lat=52.000096)):
            with self.subTest(drift=drift):
                self.reader.return_value = replace(PLACE, **drift)
                self.assertEqual(self.notice(), 'split-direction-question-held')
        self.reader.side_effect = MapsHold('google-primary-ambiguous-direct-cid-reopen-mismatch')
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.reader.side_effect = None
        self.reader.return_value = PLACE
        self.work.visitor.side_effect = MapsHold('public-venue-google-panel-changed')
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.assertEqual(self.found(), before)
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 1)

    def test_edited_receipt_and_late_external_comment_hold(self):
        self.legacy()
        self.api.edited.add(self.api.comments[NUMBER][-1]['id'])
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.api.edited.clear()
        self.api.add_comment(NUMBER, 'A spoofed receipt', dict(login='reader', id=31, type='User'))
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.reader.assert_not_called()
        self.assertEqual(len(self.sent), 1)

    def test_other_hold_is_preserved(self):
        self.legacy()
        found = self.found()
        owner.update(self.work, found, google_revalidation={
            'at': '2026-10-06T00:00:00+00:00',
            'problem': {'kind': 'technical', 'reason': 'google-primary-technical-fixture'},
        })
        before = self.found()
        self.assertEqual(self.notice(), 'split-direction-question-held')
        self.reader.assert_not_called()
        self.assertEqual(self.found(), before)
        self.assertEqual(len(self.sent), 1)

    def test_original_owner_reply_is_held_and_cannot_approve_truncated_street(self):
        self.legacy()
        question = self.found()[1]['question']
        reply = self.api.add_comment(NUMBER, 'Approve', OWNER)
        before = self.found()
        self.assertEqual(self.notice(), 'existing-disposition-or-reply-held')
        payload = dict(issue=NUMBER, head=self.work.head, evidence=question['id'], comment=reply['id'],
                       hash=body_hash(reply['body']), intent={'action': 'maps-directions'})
        self.assertIsNone(owner.authorize(self.work, payload, evidence=self.evidence))
        self.reader.assert_not_called()
        self.assertEqual(self.found(), before)
        self.assertEqual(len(self.sent), 1)

    def test_issue_body_is_checked_again_after_visitor_readback(self):
        self.legacy()
        writes = list(self.api.writes)
        self.work.visitor.side_effect = lambda *_: self.api.issues[NUMBER].update(title='Title changed during check')
        self.assertEqual(self.notice(), 'superseded')
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 1)
