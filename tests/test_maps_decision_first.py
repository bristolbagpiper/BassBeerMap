"""Decision-first regressions using fictional cases and the production routes."""

from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from bass_maps_assessment import panel_details, published_details
from bass_maps_cases import PIN, digest
from bass_maps_followthrough import initial_state
from bass_maps_lifecycle import evidence_scope
from bass_maps_owner import context, publisher_batch, recover, review, update
from bass_pin_review import PAIR_FINDING, PAIR_OPENING, PAIR_PREVIOUS_OPENING, PAIR_QUESTION, PinCases, compare, proposal_for
from tests.rehearse_maps_decisions import Inventory, forbidden, unavailable, workflow
from venue_owner_evidence import Evidence
from venue_owner_intent import OWNER_ID, REPOSITORY
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import main
from venue_review_cases import BOT


DAY = date(2025, 4, 1)
AT = '2025-04-01T09:00:00+00:00'
NUMBER = 301
ISSUE_ID = 8301
VENUE = 'v-00000000-0000-4000-8000-000000000011'
OTHER = 'v-00000000-0000-4000-8000-000000000012'
PLACE = NamedPlace('5381', 'The Lantern Arms', '8 Lantern Road, Exampleford, AB1 2AF', 52.10012, -1.5)
ROW = dict(venue_id=VENUE, pub_name='Lantern Arms', place_name='Exampleford', postcode='AB1 2AE')
LOCATION = dict(lat=52.1, lng=-1.5, precision='venue',
                directions_address={'street': '8 Lantern Road', 'postcode': ROW['postcode']})
OWNER = dict(login=REPOSITORY.split('/')[0], id=OWNER_ID, type='User')


class DecisionFirst(unittest.TestCase):
    def setUp(self):
        issue = dict(number=NUMBER, id=ISSUE_ID, body=f'<!-- bass-maps-audit-case:{VENUE}:named-listing -->',
                     title='Fictional Maps comparison', state='open', user=BOT, comments=0, locked=False,
                     labels=[{'name': 'Investigating'}], html_url=f'https://github.com/{REPOSITORY}/issues/{NUMBER}')
        self.api = Inventory([issue], {str(NUMBER): []}, NUMBER)
        self.sent = []
        self.work = workflow(self.api, dict(release_id='fixture', rows=[ROW], locations={VENUE: LOCATION}, trading_notices={}),
                             {'venues': {VENUE: {'listing': ROW}}}, self.sent)
        evidence_marker = f'<!-- bass-maps-audit-evidence:v1:{VENUE}:named-listing:{"b"*64} -->'
        self.api.issues[NUMBER]['body'] = f'{evidence_marker}\n{issue["body"]}'
        self.api.add_comment(NUMBER, f'{evidence_marker}\n'
                             f'<!-- bass-maps-audit-record:v1:{ISSUE_ID}:{VENUE}:named-listing -->', BOT)
        self.offline = Evidence(opener=forbidden, primary=unavailable)
        self.exact = Evidence(opener=forbidden, primary=lambda *_: PLACE)

    def journal(self, outcome='conflict', *, with_panel=True):
        found = context(self.work, NUMBER)
        fields = dict(found[1]['fields'], maps_point='checked_marker_disagreement')
        update(self.work, found, pin_review={'fingerprint': 'c' * 64, 'link': None}, status='publisher_review',
               fields=fields, google_material_hold=True,
               google_primary=dict(at=AT, outcome='google_primary_' + outcome,
                                   current=published_details(ROW, LOCATION),
                                   panels=[panel_details(PLACE)] if with_panel else [],
                                   problems=[], reasons=[], supplementary=[], supplementary_urls=[]),
               investigation=dict(scope=evidence_scope(*found[3:]), day=DAY.isoformat(), attempts=3, outcome=outcome))

    def notice(self):
        return review(self.work, NUMBER, self.offline, forbidden, DAY, allow_mail=True, notice_only=True)

    def reply(self, text, user=OWNER, *, app=None):
        reply = self.api.add_comment(NUMBER, text, user, app)
        return dict(action='created', sender=user, issue=deepcopy(self.api.issues[NUMBER]), comment=reply)

    def test_notice_adopts_exhausted_pin_journal_and_only_mails_once(self):
        self.journal()
        self.assertEqual(publisher_batch(self.work, DAY, allow_mail=True), ([], {NUMBER: 'decision'}))
        self.assertEqual(self.notice(), 'notice-accepted')
        state = context(self.work, NUMBER)[1]
        self.assertIn('AB1 2AE', state['question']['text'])
        self.assertIn('AB1 2AF', state['question']['text'])
        self.assertEqual(state['fields']['maps_point'], 'checked_marker_disagreement')
        self.assertEqual(self.notice(), 'notice-already-accepted')
        self.assertEqual(len(self.sent), 1)
        event = self.reply('Keep the current directions postcode.')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event), 'publisher_review')
        self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(context(self.work, NUMBER)[1]['question']['field'], 'maps_point')
        self.assertEqual(len(self.sent), 2)

    def test_unsupported_only_closure(self):
        self.journal('ambiguous', with_panel=False)
        update(self.work, context(self.work, NUMBER), investigation=None)
        self.assertEqual(self.notice(), 'closed')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.api.issues[NUMBER]['state_reason'], 'completed')

    def test_technical_failure_preserves_other_unresolved_fields(self):
        self.journal('technical')
        found = context(self.work, NUMBER)
        self.assertEqual(publisher_batch(self.work, DAY, allow_mail=True)[1][NUMBER], 'pin-review-owned')
        self.assertEqual(self.notice(), 'pin-review-awaiting-fresh-check')
        self.assertEqual(context(self.work, NUMBER), found)
        self.assertFalse(self.sent)

    def test_recurring_publisher_holds_checked_collision_until_scope_changes(self):
        self.journal()
        found = context(self.work, NUMBER)
        second = NamedPlace('5382', PLACE.title, '51 Bridge Road, Exampleford, AB1 2AE', 52.101, -1.5)
        report = dict(found[1]['google_primary'], panels=[panel_details(PLACE), panel_details(second)])
        update(self.work, found, pin_review=None, google_primary=report,
               investigation=dict(found[1]['investigation'], attempts=1))
        tomorrow = DAY + timedelta(days=1)
        self.assertEqual(publisher_batch(self.work, tomorrow, allow_mail=True),
                         ([], {NUMBER: 'checked-conflict-held'}))
        writes = list(self.api.writes)
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, tomorrow, scheduled=True),
                         'checked-conflict-held')
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(self.api.issues[NUMBER]['state'], 'open')
        self.work.bundle['locations'][VENUE]['directions_address']['street'] = '11 Lantern Road'
        self.assertEqual(publisher_batch(self.work, tomorrow, allow_mail=True), ([NUMBER], {NUMBER: 'assessment'}))

    def test_legal_name_expansion_requires_same_cid_street_and_pin(self):
        from bass_maps_direct import remaining

        row = dict(ROW, pub_name='Lantern Arms Ltd')
        location = dict(LOCATION, google_listing={'maps_url': PLACE.link})
        exact = NamedPlace(PLACE.cid, 'Lantern Arms Limited', '8 Lantern Road, Exampleford, AB1 2AE',
                           location['lat'], location['lng'])
        panel = panel_details(exact)

        def unresolved(candidate):
            state = dict(fields={}, material=[], google_primary={'panels': [candidate]})
            return remaining(state, row, location, set())

        self.assertEqual(unresolved(panel), [])
        for change in ({'name': 'Lantern Social Club Limited'}, {'name': 'Lantern Arms United Limited'},
                       {'street': '9 Lantern Road'},
                       {'marker': {'lat': PLACE.lat, 'lng': PLACE.lng}}, {'cid': '5382'}):
            with self.subTest(change=change):
                self.assertIn('maps_name', unresolved(dict(panel, **change)))

    def test_uncertain_delivery_is_sticky(self):
        self.journal()
        self.work.send = Mock(side_effect=OSError('Unknown delivery'))
        self.assertEqual(self.notice(), 'notice-uncertain')
        self.assertEqual(self.notice(), 'notice-uncertain')
        self.work.send.assert_called_once()

    def test_real_notice_main_checks_actor_and_dispatches_recorded_decision(self):
        self.journal()
        event = dict(repository={'full_name': REPOSITORY}, sender=OWNER, inputs={'maps_issue': str(NUMBER)})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            path.write_text(json.dumps(event), encoding='utf-8')
            env = dict(GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                       GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='workflow_dispatch',
                       GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(OWNER_ID), GH_TOKEN='')
            with (patch('sys.argv', ['venue_owner_workflow.py', 'maps-notice']),
                  patch('venue_owner_workflow.Evidence', return_value=self.offline),
                  patch('venue_owner_workflow.BassGitHub', return_value=self.api),
                  patch('venue_owner_workflow.git', return_value=self.work.head),
                  patch('venue_owner_workflow.workflow_at', return_value=self.work),
                  patch('venue_owner_workflow.production_publish', side_effect=forbidden) as publish):
                with self.assertRaisesRegex(ValueError, 'repository owner'):
                    main(dict(env, GITHUB_ACTOR_ID='17'))
                self.assertEqual(main(env), 0)
                self.assertEqual(main(env), 0)
                publish.assert_not_called()
        self.assertEqual(len(self.sent), 1)

    def test_no_change_closure_does_not_displace_due_owner_replies(self):
        from bass_maps_owner import MAX_CASES

        approvals = list(range(NUMBER + 1, NUMBER + 1 + MAX_CASES))
        decision = approvals[-1] + 1
        cohorts = {NUMBER: 'no-change', decision: 'decision', **{number: 'approval' for number in approvals}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            path.write_text('{}', encoding='utf-8')
            env = dict(GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                       GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='schedule', GH_TOKEN='')
            with (patch('sys.argv', ['venue_owner_workflow.py', 'intake']),
                  patch('venue_owner_workflow.Evidence', return_value=self.offline),
                  patch('venue_owner_workflow.BassGitHub', return_value=self.api),
                  patch('venue_owner_workflow.git', return_value=self.work.head),
                  patch('venue_owner_workflow.workflow_at', return_value=self.work),
                  patch('bass_maps_owner.publisher_batch', return_value=(approvals, cohorts)),
                  patch('bass_maps_owner.review', return_value='fixture') as processed):
                self.assertIsNone(main(env))
        self.assertEqual([call.args[1] for call in processed.call_args_list], [decision, *approvals, NUMBER])

    def test_notice_never_stages_a_reply_and_app_reply_is_held(self):
        self.journal()
        self.assertEqual(self.notice(), 'notice-accepted')
        event = self.reply('Use AB1 2AF', app={'slug': 'fixture'})
        stage = Mock(side_effect=forbidden)
        review(self.work, NUMBER, self.exact, stage, DAY, event=event)
        self.notice()
        stage.assert_not_called()
        self.assertEqual(self.api.issues[NUMBER]['state'], 'open')

    def test_approval_cannot_stage_after_the_panel_materially_changes(self):
        self.journal()
        self.notice()
        event = self.reply('Approve')
        changed = Evidence(opener=forbidden, primary=lambda *_: NamedPlace(
            PLACE.cid, PLACE.title, PLACE.address, PLACE.lat + 0.0001, PLACE.lng))
        with patch('venue_owner_candidate.stage', side_effect=forbidden) as stage:
            self.assertEqual(review(self.work, NUMBER, changed, forbidden, DAY, event=event), 'superseded')
        stage.assert_not_called()
        self.assertEqual(len(self.sent), 1)

    def test_exact_postcode_reply_is_staged_and_recovered_before_marker_question(self):
        self.journal()
        self.notice()
        event = self.reply('Use AB1 2AF')
        release = {'street': '8 Lantern Road', 'postcode': 'AB1 2AF', 'directory_postcode': ROW['postcode'],
                   'owner_reviewed': True}
        reply = event['comment']

        def stage(root, target, tag, case, row, scope, evidence, original, actor, day):
            self.assertEqual((scope['street'], scope['postcode'], scope['cid']), ('8 Lantern Road', 'AB1 2AF', PLACE.cid))
            self.assertEqual(original, reply)
            return {'directions_address': release}

        def publish(target, key, number, *_):
            self.work.record(number, 'staged', key, 'Fixture stage', 'd' * 40)
            self.work.bundle['locations'][VENUE]['directions_address'] = release
            self.work.registry['venues'][VENUE]['reviewed_postal_address'] = dict(release, review_url=reply['html_url'])
            self.work.effect_on_main = lambda sha, tag, actual: sha == 'd' * 40 and actual == key
            self.work.directions_visitor = Mock()
            return recover(self.work, number, today=DAY)

        with patch('venue_owner_candidate.stage', side_effect=stage) as staged:
            self.assertEqual(review(self.work, NUMBER, self.exact, publish, DAY, event=event), 'publisher_review')
            staged.assert_called_once()
        self.work.directions_visitor.assert_called_once()
        self.assertEqual((self.work.bundle['locations'][VENUE]['lat'], ROW['postcode']), (LOCATION['lat'], 'AB1 2AE'))
        self.assertEqual(self.notice(), 'notice-accepted')

    def test_pin_comparison_separates_absent_panel_from_verified_postcode(self):
        exact = compare(self.exact, ROW, LOCATION, {}, self.work.registry)
        self.assertTrue(exact['directions_differ'])
        self.assertEqual(proposal_for(self.work, ROW, LOCATION, exact['panel'])[0], 'postal_directions')
        problem = MapsHold('google-primary-ambiguous-different-business',
                           observation=dict(kind='business', marker=PLACE.point))
        lookup = Evidence(opener=forbidden, primary=Mock(side_effect=problem))
        result = compare(lookup, ROW, LOCATION, {}, self.work.registry)
        from bass_pin_review import material

        self.assertGreater(result['metres'], 10)
        self.assertFalse(material(result))

    def test_closed_diagnostic_reimport_only_reopens_for_new_material(self):
        self.journal('ambiguous', with_panel=False)
        before = context(self.work, NUMBER)
        self.notice()
        issue = self.api.issues[NUMBER]
        from bass_maps_followthrough import read_journal

        closed = read_journal(issue, self.api.comments[NUMBER], VENUE)
        case = [VENUE, closed['binding'], 'e' * 64, 0, []]
        self.assertEqual(initial_state(issue, case, *before[3:], closed), closed)
        url = ('https://www.google.com/maps/place/Lantern+Arms/@52.1,-1.5,17z/'
               'data=!1s0x111:0x1505!8m2!3d52.10012!4d-1.5')
        changed = [VENUE, closed['binding'], 'f' * 64, PIN, [[PIN, DAY.isoformat(), url]]]
        reassessed = initial_state(issue, changed, *before[3:], closed)
        self.assertTrue(reassessed['material'])
        self.assertNotEqual(reassessed['generation'], closed['generation'])

    def pair(self, *, legacy=False):
        issue = self.api.issues[NUMBER]
        issue['body'] = f'Original pair\n\n<!-- bass-pin-duplicate:v1:{VENUE}:{OTHER} -->'
        self.api.comments[NUMBER].clear()
        other_row = dict(ROW, venue_id=OTHER, pub_name='The Lantern Arms')
        self.work.bundle['rows'].append(other_row)
        self.work.bundle['locations'][OTHER] = deepcopy(LOCATION)
        self.work.registry['venues'][OTHER] = {'listing': other_row}
        finding = '- ' + PAIR_FINDING
        if legacy:
            finding += f'\n- The directory or a bound Google business panel associates CID {PLACE.cid} with both IDs.'
            issue['title'] = 'Check possible duplicate Bass directory listings'
            issue['body'] = (
                '**Next actor: directory publisher.** Compare the two PDF listings and their premises evidence. '
                'No owner reply is requested. Keep both listings and their current links pending review.\n\n'
                f'- Lantern Arms, AB1 2AE · `{VENUE}`\n- The Lantern Arms, AB1 2AE · `{OTHER}`\n\n'
                f'{finding}\n\n<!-- bass-pin-duplicate:v1:{VENUE}:{OTHER} -->')
        anchor = digest([(VENUE, OTHER), finding])
        self.api.add_comment(NUMBER, f'### Duplicate evidence recorded\n\n{finding}\n\n'
                             f'<!-- bass-pin-duplicate-record:v1:{ISSUE_ID}:{VENUE}:{OTHER}:{anchor} -->', BOT)
        if legacy:
            self.api.add_comment(NUMBER, f'Historical check.\n\n'
                                 f'<!-- bass-pin-duplicate-check:v1:{ISSUE_ID}:{"c" * 64}:{DAY}:1:duplicate -->', BOT)
        return issue

    def accepted_legacy_pair(self):
        issue = self.pair(legacy=True)
        original = issue['body']
        self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(issue['body'], original)
        self.assertEqual(issue['labels'], [{'name': 'Action required'}])
        self.assertEqual(len(self.api.comments[NUMBER]), 5)
        self.assertEqual(len(self.sent), 1)
        return issue

    def test_already_emailed_legacy_pair_repairs_only_header_and_replay_is_quiet(self):
        issue = self.accepted_legacy_pair()
        original = deepcopy(issue)
        comments = deepcopy(self.api.comments[NUMBER])
        question, = [item for item in comments if PAIR_QUESTION.search(item['body'])]
        suffix = issue['body'].partition('\n\n')[2]
        writes = list(self.api.writes)
        self.assertEqual(publisher_batch(self.work, DAY, allow_mail=True), ([], {NUMBER: 'decision'}))
        request = self.api.request

        def unexpected_patch_response(method, endpoint, payload=None):
            result = request(method, endpoint, payload)
            return {} if method == 'PATCH' and set(payload) == {'body'} else result

        event = dict(repository={'full_name': REPOSITORY}, sender=OWNER, inputs={'maps_issue': str(NUMBER)})
        env = dict(GITHUB_EVENT_PATH='fixture', GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                   GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='workflow_dispatch',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(OWNER_ID), GH_TOKEN='')
        with (patch.object(self.api, 'request', side_effect=unexpected_patch_response),
              patch('sys.argv', ['venue_owner_workflow.py', 'maps-notice']),
              patch('venue_owner_workflow.Path') as event_path,
              patch('venue_owner_workflow.Evidence', return_value=self.offline),
              patch('venue_owner_workflow.BassGitHub', return_value=self.api),
              patch('venue_owner_workflow.git', return_value=self.work.head),
              patch('venue_owner_workflow.workflow_at', return_value=self.work),
              patch('builtins.print') as output):
            event_path.return_value.read_text.return_value = json.dumps(event)
            self.assertEqual(main(env), 0)
            self.assertEqual(main(env), 0)
        self.assertEqual([json.loads(call.args[0])['result'] for call in output.call_args_list],
                         ['notice-already-accepted', 'notice-already-accepted'])
        self.assertEqual(issue['body'], (
            f'These listings may describe the same venue. See the [owner question](<{question["html_url"]}>) '
            f'and the latest decision below. Both listings remain published.\n\n{suffix}'))
        self.assertEqual(dict(issue, body=original['body']), original)
        self.assertEqual(self.api.comments[NUMBER], comments)
        self.assertEqual(self.api.writes, writes + ['pair-body'])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(publisher_batch(self.work, DAY, allow_mail=True), ([], {NUMBER: 'pair-held-or-settled'}))
        event = self.reply('Keep separate')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event), 'closed')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event), 'already-recorded')
        self.assertEqual(issue['body'].partition('\n\n')[2], suffix)

    def test_scheduled_publisher_preserves_edited_pair_text_and_title(self):
        issue = self.accepted_legacy_pair()
        original = deepcopy(issue)
        writes = list(self.api.writes)
        for edit in ({'body': original['body'].replace('No owner reply', 'My note: no owner reply')},
                     {'body': original['body'].replace('with both IDs.', 'with both IDs (edited).')},
                     {'title': 'Manually titled pair'}):
            with self.subTest(edit=edit):
                issue.update(original)
                issue.update(edit)
                before = deepcopy(issue)
                self.assertEqual(publisher_batch(self.work, DAY, allow_mail=True),
                                 ([], {NUMBER: 'pair-held-or-settled'}))
                self.assertEqual(self.notice(), 'notice-already-accepted')
                self.assertEqual(issue, before)
        self.assertEqual(self.api.writes, writes)
        self.assertEqual(len(self.sent), 1)

    def test_missing_pair_presentation_readback_never_resends_or_rewrites(self):
        issue = self.accepted_legacy_pair()
        original = issue['body']
        writes = list(self.api.writes)
        request = self.api.request
        missed = False

        def lose_readback(method, endpoint, payload=None):
            nonlocal missed
            if method == 'GET' and endpoint == f'/{NUMBER}' and issue['body'] != original and not missed:
                missed = True
                raise OSError('Fixture missed issue readback')
            return request(method, endpoint, payload)

        with patch.object(self.api, 'request', side_effect=lose_readback):
            self.assertEqual(self.notice(), 'pair-presentation-readback-held')
        self.assertTrue(missed)
        self.assertEqual(self.notice(), 'notice-already-accepted')
        self.assertEqual(self.api.writes, writes + ['pair-body'])
        self.assertEqual(len(self.sent), 1)

    def test_new_owner_reply_prevents_pair_body_edit(self):
        issue = self.accepted_legacy_pair()
        original = issue['body']
        writes = list(self.api.writes)
        events = []

        def arrive_at_preflight():
            events.append(self.reply('Keep separate'))

        with patch.object(self.work, 'assert_main', side_effect=arrive_at_preflight):
            self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, allow_mail=True, scheduled=True),
                             'pair-presentation-readback-held')
        self.assertEqual(issue['body'], original)
        self.assertEqual(self.api.writes, writes)
        event, = events
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event), 'closed')
        self.assertEqual(len(self.sent), 1)

    def test_lost_pair_create_recovers_exact_opening_templates(self):
        for template in ('legacy', 'previous', 'current'):
            with self.subTest(template=template):
                self.setUp()
                issue = self.pair(legacy=True)
                _, _, suffix = issue['body'].partition('\n\n')
                if template != 'legacy':
                    issue['title'] = 'Lantern Arms and The Lantern Arms (Exampleford) — possible duplicate'
                    intro = PAIR_PREVIOUS_OPENING if template == 'previous' else PAIR_OPENING
                    issue['body'] = f'{intro}\n\n{suffix}'
                self.api.comments[NUMBER].clear()
                issue['comments'] = 0
                body = issue['body']
                identity = {'release_id': self.work.bundle['release_id'], 'source_commit': self.work.head}
                cases = PinCases(self.work, identity, write=True, allow_mail=True)
                finding = {PAIR_FINDING,
                           f'The directory or a bound Google business panel associates CID {PLACE.cid} with both IDs.'}
                self.assertEqual(cases.duplicate((VENUE, OTHER), finding), (NUMBER, 'accepted'))
                self.assertEqual(issue['body'], body)
                self.assertEqual(self.notice(), 'notice-already-accepted')
                self.assertEqual(issue['body'].partition('\n\n')[2], suffix)
                if template == 'current':
                    self.assertEqual(issue['body'], body)
                else:
                    self.assertIn('[owner question](<', issue['body'].partition('\n\n')[0])
                self.assertEqual(self.api.writes.count('pair-body'), int(template != 'current'))
                self.assertEqual(len(self.sent), 1)

    def test_pair_notice_and_natural_keep_separate_keep_listings_and_body(self):
        issue = self.pair()
        body = issue['body']
        self.assertEqual(self.notice(), 'notice-accepted')
        self.assertEqual(self.notice(), 'notice-already-accepted')
        self.assertEqual(issue['labels'], [{'name': 'Action required'}])
        self.assertEqual(issue['body'], body)
        event = self.reply('They are two separate venues.')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event), 'closed')
        self.assertEqual(issue['labels'], [])
        self.assertEqual(len(self.work.bundle['rows']), 2)
        self.assertEqual(len(self.sent), 1)

    def test_pair_natural_reply_enters_existing_interpreter_without_publishing(self):
        self.pair()
        self.notice()
        event = self.reply('I checked both records and they describe one business.')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event),
                         'interpretation-pending')
        self.assertEqual(review(self.work, NUMBER, self.offline, forbidden, DAY, event=event),
                         'interpretation-recorded')
        self.assertEqual(self.notice(), 'no-owner-decision-needed')
        self.assertEqual(self.api.issues[NUMBER]['state'], 'open')
        self.assertEqual(len(self.sent), 1)


if __name__ == '__main__':
    unittest.main()
