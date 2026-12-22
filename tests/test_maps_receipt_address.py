"""Offline checks for intake diagnostics and the pin/publisher address boundary."""

from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import bass_maps_case_intake as intake
from bass_maps_assessment import different_directions, panel_details, published_postcode, same_street, visitor_approval
from bass_maps_followthrough import initial_state, read_journal, request_for
import bass_maps_owner as owner
from bass_maps_cases import AMBIGUOUS, signatures
from bass_pin_review import compare, material
from bass_pin_review_run import run
from hermes_bass_maps_cases import verify_receipt
from hermes_google_audit import MAIN_REF, PUBLIC_RELEASE, RAW_ROOT
from pin_review_clock import DAILY_TITLE, WORKFLOW_ID, WORKFLOW_PATH
from tests.test_bass_maps_owner import OwnerApi
from tests.test_venue_inbox import FakeAPI
from tests.rehearse_maps_decisions import Inventory, forbidden, rehearse_formatting, workflow
from venue_inbox import BRANCH, run_online, workflow_mode
from venue_inbox_maps import present
from venue_owner_intent import OWNER_ID, REPOSITORY
from venue_owner_maps import MapsHold, NamedPlace, cid_url
from venue_owner_workflow import Workflow, main as owner_main
from venue_review_cases import BOT


VENUE = 'v-11111111-1111-4111-8111-111111111111'
HEAD = 'a' * 40
RELEASE = 'b' * 64
FIXTURE_CID = '1234567890123'
NOW = datetime(2030, 1, 2, tzinfo=timezone.utc)
INTAKE_API = intake.IntakeGitHub


def legacy_different_directions(row, location, panel):
    current = (location.get('directions_address') or {}).get('street')
    return (published_postcode(row, location).replace(' ', '').upper() != panel['postcode'].replace(' ', '').upper()
            or bool(current and panel['street'] and not same_street(current, panel['street'],
                                                                   locality=row.get('place_name', ''))))


def example():
    row = dict(venue_id=VENUE, pub_name='Example Tap', place_name='Example Town', postcode='AB1 2CD')
    point = dict(lat=51.5, lng=-0.1)
    location = dict(point, precision='venue', directions_address=dict(street='4 Example Road North',
                    postcode=row['postcode']), google_listing=dict(maps_url=cid_url(FIXTURE_CID)))
    entry = dict(listing=row, location_approvals=[dict(approved_point=point)])
    identity = dict(source_commit=HEAD, release_id=RELEASE)
    return row, location, entry, identity


class DiagnosticsTests(TestCase):
    def test_http_labels_and_receipt_compatibility(self):
        row, location, entry, identity = example()
        case = [VENUE, signatures(row, location)['binding_signature'], 'c' * 64,
                AMBIGUOUS, [[AMBIGUOUS, NOW.date().isoformat(), 'search']]]
        payload = dict(v=4, source=HEAD, release=RELEASE, cases=[case], audit='a' * 32,
                       browser='b' * 32, part=1, parts=1, finished=NOW.isoformat())
        files = {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': HEAD}}
        bundle = dict(release_id=RELEASE, rows=[row], locations={VENUE: location}, trading_notices={},
                      metadata={'directory_month_year': 'January 2030'})
        registry = dict(venues={VENUE: entry})
        responses = {MAIN_REF: files, PUBLIC_RELEASE: bundle, RAW_ROOT + f'/{HEAD}/directory-release.json': bundle,
                     RAW_ROOT + f'/{HEAD}/venue-registry.json': registry}
        calls = []

        for failure, phase, endpoint in (
            ('main', 'baseline', 'main-ref'), ('raw', 'baseline', 'raw-input'),
            ('public', 'baseline', 'public-release'), ('lineage', 'initialization', 'source-lineage'),
            ('issues', 'census', 'issues'), ('comments', 'census', 'issue-comments'),
            ('write', 'case', 'issues'), ('', '', ''),
        ):
            with self.subTest(failure=failure):
                calls.clear()
                sent = dict(payload, source='d' * 40) if failure == 'lineage' else payload

                def error():
                    return HTTPError('https://private.invalid/secret', 429, 'private error',
                                     {'Authorization': 'protected header'}, BytesIO(b'private body'))

                def opener(request, **_):
                    url = request.full_url
                    method = request.get_method()
                    self.assertEqual(request.get_header('Authorization'), 'Bearer test-token')
                    kind = ('main' if url == MAIN_REF else 'lineage' if '/compare/' in url else
                            'write' if method == 'POST' else 'comments' if '/issues/comments?' in url else 'issues')
                    calls.append(kind)
                    if failure == kind:
                        raise error()
                    response = BytesIO(json.dumps(files if kind == 'main' else []).encode())
                    response.status = 200
                    response.geturl = lambda: url
                    return response

                def public(url):
                    if failure == 'raw' and url.startswith(RAW_ROOT) or failure == 'public' and url == PUBLIC_RELEASE:
                        raise error()
                    return responses[url]

                def one(worker, case):
                    if failure == 'write':
                        worker.api.request('POST', '', {'body': 'fixture'})
                    return dict(venue_id=case[0], kind='named-listing', evidence=case[2],
                                disposition='case_identity_conflict')

                output = StringIO()
                with (patch.object(intake, 'IntakeGitHub', side_effect=lambda token: INTAKE_API(token, opener=opener)),
                      patch.object(intake, 'event_payload', return_value=(sent, 'f' * 32)),
                      patch.object(intake, 'read_bytes', return_value=b'{}'),
                      patch('hermes_google_audit.validate_inputs'), patch.object(intake, 'public_json', public),
                      patch.object(intake.Intake, 'one', one), patch.object(Path, 'write_text') as write,
                      redirect_stdout(output)):
                    self.assertEqual(intake.main(dict(GITHUB_RUN_ID='10', GITHUB_EVENT_PATH='fixture',
                                                      GH_TOKEN='test-token')), bool(failure))
                result = json.loads(write.call_args.args[0])
                verify_receipt(result, sent, 10, 'f' * 32)
                self.assertEqual(output.getvalue(),
                                 f'Intake HTTP failure phase={phase} status=429 endpoint={endpoint}\n' if failure else '')
                self.assertEqual(result['state'], 'partial' if failure == 'write' else 'blocked' if failure else 'complete')
                if failure and failure != 'write':
                    self.assertEqual(result['reason'], 'HTTPError')
                    self.assertNotIn('known_outside_part', result)
                self.assertLessEqual(calls.count('write'), 1)


class AddressTests(TestCase):
    def setUp(self):
        self.row, self.location, self.entry, self.identity = example()
        self.work = Workflow.__new__(Workflow)
        self.work.head, self.work.api = HEAD, OwnerApi(HEAD)
        self.work.registry = dict(venues={VENUE: self.entry})
        self.work.bundle = dict(rows=[self.row], locations={VENUE: self.location}, release_id=RELEASE,
                                trading_notices={})
        self.work.public = Mock(return_value=True)
        self.work.visitor = Mock()
        self.work.send = Mock(return_value='accepted')

    def panel(self, street='4 Example Rd N', *, code='AB1 2CD', lat=51.500024, cid=FIXTURE_CID, name='Example Tap'):
        return NamedPlace(cid, name, f'{street}, Example Town {code}', lat, -0.1)

    def evidence(self, place):
        return Mock(maps_primary=Mock(return_value=place))

    def pin(self, place=None, *, allow_mail=True):
        return run(self.work, self.identity, [VENUE], mode='import', evidence=self.evidence(place or self.panel()),
                   allow_mail=allow_mail)[0][VENUE]

    def test_lexical_scope(self):
        for left, right in (('Glade Rd North', 'Glade Road N'), ('Glade Rd North-West', 'Glade Rd NW'),
                            ('4 Market Place', '4 Market Pl'), ('4 - 6 High Street', '4-6 High St.'),
                            ("King’s Road", "King's Rd."),
                            ('4 Market Place, Example Town', '4 Market Pl')):
            with self.subTest(left=left):
                self.assertTrue(same_street(left, right))
                self.assertTrue(same_street(right, left))
        for left, right in (('N Glade Road', 'North Glade Road'), ('St James Road', 'Street James Road'),
                            ('Market Pl Road', 'Market Place Road'), ('Flat W, Glade Rd', 'Flat West, Glade Rd'),
                            ('Unit 4 Glade Rd N', 'Unit 4 Glade Rd North'), ('Glade Rd', 'Glade Rd North'),
                            ('Glade Rd South', 'Glade Rd N'), ('4-6 Glade Rd', '4 Glade Rd'),
                            ('4 Glade Rd', 'Glade Rd'), ('5 Glade Rd', '4 Glade Rd'),
                            ('Glade Rd', 'Glade Way'), ('Flat 2 Glade Rd', 'Flat 3 Glade Road'),
                            ('Flat 2/4 Glade Rd', 'Flat 2-4 Glade Rd'),
                            ('Glade Road, North', 'Glade Rd'), ('Glade Road, Flat 2', 'Glade Rd')):
            with self.subTest(left=left):
                self.assertFalse(same_street(left, right))

    def test_full_panel_comparison_only_ignores_the_known_trailing_locality(self):
        self.location['directions_address']['street'] = '4 Example Road North Example Town'
        panel = panel_details(self.panel())
        self.assertFalse(different_directions(self.row, self.location, panel))
        self.assertTrue(different_directions(self.row, self.location,
                                             panel_details(self.panel('4 Example Rd'))))
        row = dict(self.row, place_name='North Town')
        self.location['directions_address']['street'] = '4 Example Road North Town'
        self.assertTrue(different_directions(row, self.location, panel_details(self.panel('4 Example Rd'))))

    def test_pin_no_case_and_publisher_no_question_on_repeat(self):
        for allow_mail in (False, True, True):
            self.assertEqual(self.pin(allow_mail=allow_mail)['disposition'], 'no-case')
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()
        self.assertEqual(self.publisher(self.panel())[0:2], ('complete', None))
        self.assertEqual(self.location, example()[1])

    def test_repeated_postcode_and_known_locality_need_no_case_or_mail(self):
        self.row['place_name'] = 'Example Town: North Park'
        place = NamedPlace(FIXTURE_CID, 'Example Tap', '4 Example Rd N, Example Town AB1 2CD',
                           self.location['lat'], self.location['lng'])
        for street in ('4 Example Road North Example Town AB1 2CD', '4 Example Road North, Example Town ab12cd',
                       '4 Example Road North, AB1 2CD'):
            with self.subTest(street=street):
                self.location['directions_address']['street'] = street
                before = deepcopy(self.work.bundle)
                for mode in ('import', 'repeat'):
                    result = run(self.work, self.identity, [VENUE], mode=mode, evidence=self.evidence(place),
                                 allow_mail=True)[0][VENUE]
                    self.assertEqual((result['status'], result['disposition']), ('within', 'no-case'))
                    self.assertEqual(result['metres'], 0)
                    self.assertFalse(material(result))
                self.assertEqual(self.publisher(place), ('complete', None))
                self.assertEqual(self.work.bundle, before)
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()

    def test_repeated_postcode_preserves_agreement_without_number_or_locality(self):
        for saved, observed in (
                ('4 Example Road North AB1 2CD', '4 Example Rd N AB1 2CD'),
                ('Example Road North, Example Town AB1 2CD', 'Example Rd N, Example Town AB1 2CD'),
                ('Example Road North AB1 2CD', 'Example Rd N, Example Town AB1 2CD')):
            with self.subTest(saved=saved, observed=observed):
                self.location['directions_address']['street'] = saved
                place = replace(self.panel(lat=self.location['lat']), address=observed)
                self.assertEqual(self.pin(place)['disposition'], 'no-case')
                self.assertEqual(self.publisher(place), ('complete', None))
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()

        self.row['place_name'] = 'Example T: Central'
        self.location['directions_address']['street'] = 'Example Road North, Example Town AB1 2CD'
        place = self.panel('Example Rd N', lat=self.location['lat'])
        self.assertEqual(self.publisher(place)[1]['field'], 'postal_directions')

    def test_matching_postcode_and_missing_panel_street_do_not_create_a_question(self):
        saved = '4 Example Road North, Example Town AB1 2CD'
        self.location['directions_address']['street'] = saved
        place = replace(self.panel(lat=self.location['lat']), address='Example Town AB1 2CD')
        panel = panel_details(place)
        self.assertEqual(panel['street'], '')
        self.assertEqual(self.pin(place)['disposition'], 'no-case')
        self.assertEqual(self.publisher(place), ('complete', None))
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()

        self.location['directions_address']['street'] = saved.replace('AB1 2CD', 'AB1 2EF')
        self.assertEqual(self.publisher(place)[1]['field'], 'postal_directions')
        self.location['directions_address']['street'] = saved
        different_code = replace(place, address='Example Town AB1 2EF')
        self.assertEqual(self.publisher(different_code)[1]['field'], 'postal_directions')
        self.assertTrue(different_directions(self.row, self.location,
                                             dict(panel, address='Example Town AB1 2EF AB1 2CD')))

    def test_repeated_postcode_does_not_erase_address_changes(self):
        for saved, observed in (
                ('20 Mill Street, Example Town AB1 2CD', 'Alder St'),
                ('8–10 Tern Street, Example Town AB1 2CD', '10 Tern St'),
                ('4/6 Tern Street, Example Town AB1 2CD', '4 Tern St'),
                ('Unit 2, 4 Example Road North, Example Town AB1 2CD', 'Unit 3 4 Example Rd N'),
                ('4 Example Road North, Example Town AB1 2CD', '4 Example Rd'),
                ('4 Example Road, North, Example Town AB1 2CD', '4 Example Rd'),
                ('4 Example Road North, Other Town AB1 2CD', '4 Example Rd N'),
                ('4 Example Road North, Example Town AB1 2EF', '4 Example Rd N'),
                ('4 Example Road North, Example Town AB1 2EF AB1 2CD', '4 Example Rd N'),
                ('4 Example Road North, Example Town AB1 2CD', '4 Example Rd N, Other Town')):
            with self.subTest(saved=saved, observed=observed):
                self.location['directions_address']['street'] = saved
                place = self.panel(observed)
                result = compare(self.evidence(place), self.row, self.location, self.entry, self.work.registry)
                self.assertTrue(material(result))
                self.assertEqual(self.publisher(place)[1]['field'], 'postal_directions')

        self.location['directions_address']['street'] = '4 Example Road, Example Town AB1 2CD'
        split = self.panel('4 Example Rd, West')
        self.assertEqual(panel_details(split)['street'], '4 Example Rd West')
        self.assertEqual(self.publisher(split)[1]['field'], 'postal_directions')

    def test_shorthand_needs_the_same_full_numbered_premises(self):
        self.row['place_name'] = 'Alder U-R: Central'
        self.location['directions_address']['street'] = '28-30 Reedbank Street, Alder-upon-Reed AB1 2CD'
        place = replace(self.panel(lat=self.location['lat']),
                        address='28-30 Reedbank St, Alder-upon-Reed AB1 2CD, United Kingdom')
        before = deepcopy(self.work.bundle)
        for mode in ('import', 'repeat'):
            result = run(self.work, self.identity, [VENUE], mode=mode, evidence=self.evidence(place),
                         allow_mail=True)[0][VENUE]
            self.assertEqual((result['status'], result['disposition']), ('within', 'no-case'))
            self.assertFalse(material(result))
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()
        self.assertEqual(self.work.bundle, before)

        for changed in ('28 Reedbank St, Alder-upon-Reed AB1 2CD', 'Reedbank St, Alder-upon-Reed AB1 2CD',
                        '28-30 Reedbank Lane, Alder-upon-Reed AB1 2CD',
                        '28-30 Reedbank St N, Alder-upon-Reed AB1 2CD',
                        '28-30 Reedbank St, Unit 2, Alder-upon-Reed AB1 2CD',
                        '28-30 Reedbank St, Alder-upon-Rye AB1 2CD',
                        '28-30 Reedbank St, Alder-upon-Reed, Central AB1 2CD',
                        '28-30 Reedbank St AB1 2CD', '28-30 Reedbank St, Alder-upon-Reed AB1 2EF'):
            with self.subTest(address=changed):
                changed_place = replace(place, address=changed)
                self.assertTrue(material(compare(self.evidence(changed_place), self.row, self.location,
                                                 self.entry, self.work.registry)))
                self.assertEqual(self.publisher(changed_place)[1]['field'], 'postal_directions')
        panel = panel_details(place)
        for address in (place.address.replace('AB1 2CD', 'AB1 2EF AB1 2CD'),
                        place.address.replace('AB1 2CD', 'AB1 2CD AB1 2EF')):
            with self.subTest(address=address):
                self.assertTrue(different_directions(self.row, self.location, dict(panel, address=address)))

    def test_formatting_agreement_keeps_independent_marker_and_listing_checks(self):
        self.location['directions_address']['street'] = '4 Example Road North, Example Town AB1 2CD'
        self.entry['location_approvals'] = []
        far = self.panel(lat=51.500091)
        result = compare(self.evidence(far), self.row, self.location, self.entry, self.work.registry)
        self.assertEqual(result['status'], 'gap')
        self.assertTrue(material(result))
        self.assertFalse(result['directions_differ'])
        self.assertEqual(self.publisher(far)[1]['field'], 'maps_point')
        self.assertEqual(self.publisher(self.panel(cid='1234567890124'))[1]['field'], 'maps_link')
        other = self.panel(cid='1234567890124', name='Another Tap')
        self.assertEqual(compare(self.evidence(other), self.row, self.location, self.entry,
                                 self.work.registry)['status'], 'ambiguous')

    def test_preexisting_delivered_directions_question_preserves_history(self):
        self.location['directions_address']['street'] = '4 Example Road North, Example Town AB1 2CD'
        with (patch('bass_pin_review.different_directions', legacy_different_directions),
              patch.object(owner, 'different_directions', legacy_different_directions)):
            first = self.pin()
        self.assertEqual(first['disposition'], 'accepted')
        issue = self.work.api.issues[first['issue']]
        history = deepcopy(self.work.api.thread_comments(first['issue']))
        self.assertEqual(read_journal(issue, history, VENUE)['question']['field'], 'postal_directions')
        self.work.api.writes.clear()
        self.work.send.reset_mock()
        self.assertEqual(self.pin()['disposition'], 'legacy-question-preserved')
        self.assertEqual(issue['state'], 'open')
        self.assertEqual(self.work.api.thread_comments(first['issue']), history)
        self.assertFalse(self.work.api.writes)
        self.work.send.assert_not_called()

    def test_panel_keeps_uk_suffix_and_rejects_a_foreign_suffix(self):
        place = self.panel()
        uk = replace(place, address=place.address + ', United Kingdom')
        self.assertEqual(panel_details(uk), dict(panel_details(place), address=uk.address))
        foreign = replace(place, address=place.address + ', France')
        for allow_country_suffix in (False, True):
            with self.subTest(allow_country_suffix=allow_country_suffix):
                with self.assertRaisesRegex(MapsHold, 'google-primary-ambiguous-invalid-panel-details'):
                    panel_details(foreign, allow_country_suffix=allow_country_suffix)

    def formatting_notice(self, observed_street='4 Example Rd N'):
        self.row['place_name'] = 'Example Town: North Park'
        self.location['directions_address']['street'] = '4 Example Road North, Example Town AB1 2CD'
        live = self.panel(observed_street, lat=self.location['lat'], name='Example Town Tap')
        old = replace(live, address=live.address + ', United Kingdom')
        self.entry['google_listing'] = dict(pub_name=self.row['pub_name'], place_name=self.row['place_name'],
                                           postcode=self.row['postcode'], matched_name=old.title, maps_url=old.link)
        with (patch('bass_pin_review.different_directions', legacy_different_directions),
              patch.object(owner, 'different_directions', legacy_different_directions)):
            result = self.pin(old)
        self.assertEqual(result['disposition'], 'accepted')
        self.work.send.assert_called_once()
        number = result['issue']
        thread = self.work.api.thread_comments(number)
        self.assertEqual(len(thread), 4)
        issue = dict(self.work.api.issues[number], comments=len(thread), labels=[], locked=False)
        card = present(issue, thread, self.work.bundle, self.work.registry)
        issue.update(title=card['title'], body=card['body'])
        api = Inventory([issue], {number: thread}, number)
        work = workflow(api, self.work.bundle, self.work.registry, [])
        work.public = Mock(return_value=True)
        work.send = forbidden
        work.visitor = Mock()
        return work, number, live

    def test_formatting_retirement_uses_original_delivery_and_fresh_evidence_once(self):
        work, number, live = self.formatting_notice()
        before = owner.context(work, number)
        token = owner.reconciliation_token(before)
        evidence = self.evidence(live)
        event = dict(repository={'full_name': REPOSITORY}, sender={'id': OWNER_ID},
                     inputs={'maps_issue': str(number), 'maps_reconcile': token})
        env = dict(GITHUB_EVENT_PATH='fixture', GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                   GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='workflow_dispatch',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(OWNER_ID), GH_TOKEN='')
        with (patch('sys.argv', ['venue_owner_workflow.py', 'maps-reconcile']),
              patch.object(Path, 'read_text', return_value=json.dumps(event)),
              patch('venue_owner_workflow.BassGitHub', return_value=work.api),
              patch('venue_owner_workflow.git', return_value=work.head),
              patch('venue_owner_workflow.workflow_at', return_value=work),
              patch.object(owner, 'Evidence', return_value=evidence), redirect_stdout(StringIO()) as output):
            self.assertEqual(owner_main(env), 0)
            self.assertEqual(owner_main(env), 0)
        self.assertEqual([json.loads(line)['result'] for line in output.getvalue().splitlines()],
                         ['closed', 'already-reconciled'])
        self.assertEqual(work.api.writes, ['comment', 'issue'])
        self.assertEqual(work.api.comments[number][:-1], before[2])
        result = read_journal(work.api.issues[number], work.api.comments[number], VENUE)
        self.assertEqual((result['status'], result['question'], result['attempts'], result['visits']),
                         ('complete', None, 0, 0))
        self.assertIsNone(result['last_owner_disposition'])
        self.assertFalse(result['google_material_hold'])
        self.assertEqual(result['fields']['maps_point'], 'approved_saved_point')
        self.assertEqual(result['fields']['maps_link'], 'exact_visitor_readback')
        self.assertEqual(result['google_primary']['panels'], [panel_details(live)])
        self.assertIn('no owner reply is needed', result['evidence_retention']['reasons'][0])
        self.assertEqual((work.bundle, work.registry), (self.work.bundle, self.work.registry))
        self.assertEqual([work.api.issues[number][key] for key in ('title', 'body')],
                         [before[0][key] for key in ('title', 'body')])
        evidence.maps_primary.assert_called_once_with(self.row, self.location, self.entry, self.work.registry, live.cid)
        work.public.assert_called()
        work.visitor.assert_called_once_with(self.row, self.location, visitor_approval(live), owner.LIVE_URL + '/',
                                             ordinary_directions=True)

    def test_formatting_retirement_holds_when_proof_or_live_comparison_changes(self):
        work, number, live = self.formatting_notice()
        token = owner.reconciliation_token(owner.context(work, number))
        evidence = self.evidence(live)
        self.assertEqual(owner.reconcile(work, number, 'f' * 64, evidence=evidence), 'reconciliation-held')
        work.api.edited.add(work.api.comments[number][-1]['id'])
        self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'reconciliation-held')
        work.api.edited.clear()
        evidence.maps_primary.assert_not_called()
        accepted = work.api.comments[number].pop()
        work.api.issues[number]['comments'] -= 1
        incomplete = owner.reconciliation_token(owner.context(work, number))
        self.assertEqual(owner.reconcile(work, number, incomplete, evidence=evidence), 'reconciliation-held')
        work.api.comments[number].append(accepted)
        work.api.issues[number]['comments'] += 1
        work.public.return_value = False
        self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'awaiting-readback')
        evidence.maps_primary.assert_not_called()
        work.public.return_value = True
        for changed, outcome in (
                (replace(live, title='Other Tap'), 'formatting-panel-changed'),
                (replace(live, title=live.title + ' UK', address=live.address + ', United Kingdom'),
                 'formatting-panel-changed'),
                (replace(live, lat=live.lat + 0.000001), 'formatting-panel-changed'),
                (replace(live, address=live.address.replace('Example Rd', 'Another Rd')), 'formatting-panel-changed'),
                (replace(live, address=live.address + ', France'), 'formatting-panel-unverified'),
                (replace(live, cid='42'), 'formatting-panel-unverified')):
            with self.subTest(changed=changed):
                self.assertEqual(owner.reconcile(work, number, token, evidence=self.evidence(changed)), outcome)
        work.visitor.assert_not_called()
        evidence.maps_primary.side_effect = MapsHold('google-primary-technical-browser-unavailable')
        self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'formatting-evidence-unavailable')
        work.visitor.side_effect = MapsHold('public-venue-google-button-mismatch')
        self.assertEqual(owner.reconcile(work, number, token, evidence=self.evidence(live)),
                         'formatting-visitor-readback-held')
        work.visitor.side_effect = None
        owner_user = dict(id=OWNER_ID, login=REPOSITORY.split('/')[0], type='User')
        work.api.add_comment(number, 'Keep existing', owner_user)
        new_token = owner.reconciliation_token(owner.context(work, number))
        self.assertEqual(owner.reconcile(work, number, new_token, evidence=self.evidence(live)), 'reconciliation-held')
        self.assertFalse(work.api.writes)

    def test_rehearsal_binds_the_token_to_the_copied_formatting_notice_only(self):
        for street, outcome in (('4 Example Rd N', 'closed'), ('8 Example Rd N', 'reconciliation-held')):
            with self.subTest(street=street):
                self.setUp()
                work, number, live = self.formatting_notice(street)
                before = owner.context(work, number)
                report = rehearse_formatting([before[0]], {str(number): before[2]}, number,
                                             work.bundle, work.registry, live)
                self.assertEqual(report['result'], outcome)
                self.assertEqual(report['token'], owner.reconciliation_token(before) if outcome == 'closed' else None)
                self.assertEqual(owner.context(work, number), before)
                self.assertFalse(work.api.writes)

    def test_formatting_retirement_guards_races_and_resumes_only_with_token(self):
        work, number, live = self.formatting_notice()
        token = owner.reconciliation_token(owner.context(work, number))
        evidence = self.evidence(live)
        with patch.object(work.api, 'head', side_effect=[work.head, 'b' * 40]):
            self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'superseded')
        self.assertFalse(work.api.writes)
        owner_user = dict(id=OWNER_ID, login=REPOSITORY.split('/')[0], type='User')
        work.visitor.side_effect = lambda *_, **__: work.api.add_comment(number, 'Please hold', owner_user)
        self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'superseded')
        self.assertFalse(work.api.writes)
        work.api.comments[number].pop()
        work.api.issues[number]['comments'] -= 1
        work.visitor.side_effect = None
        request = work.api.request

        def interrupted(method, path, payload=None):
            if method == 'PATCH':
                raise OSError('fixture interruption before issue close')
            return request(method, path, payload)

        with patch.object(work.api, 'request', side_effect=interrupted), self.assertRaises(OSError):
            owner.reconcile(work, number, token, evidence=evidence)
        self.assertEqual(work.api.writes, ['comment'])
        self.assertEqual(owner.review(work, number, evidence, forbidden, NOW.date()), 'reconciliation-held')
        self.assertEqual(owner.review(work, number, evidence, forbidden, NOW.date(), notice_only=True, allow_mail=True),
                         'existing-disposition-or-reply-held')
        self.assertEqual(owner.reconcile(work, number, token, evidence=evidence), 'closed')
        self.assertEqual(work.api.writes, ['comment', 'issue'])

    def test_partial_daily_failure_presents_the_delivered_decision(self):
        failed = 'v-22222222-2222-4222-8222-222222222222'
        other = dict(self.row, venue_id=failed, pub_name='Second Tap')
        self.work.bundle['rows'].append(other)
        self.work.bundle['locations'][failed] = dict(self.location, lat=51.6, google_listing=None)
        self.work.registry['venues'][failed] = dict(listing=other)
        place = self.panel('6 Example Rd N')

        def lookup(row, *_):
            if row['venue_id'] == failed:
                raise MapsHold('google-primary-technical-browser-unavailable')
            return place

        results, _ = run(self.work, self.identity, [failed, VENUE], mode='daily',
                         evidence=Mock(maps_primary=lookup), allow_mail=True, day=NOW.date())
        self.assertEqual(results[failed]['status'], 'technical')
        self.assertEqual(results[VENUE]['disposition'], 'accepted')
        number = results[VENUE]['issue']
        comments = deepcopy(self.work.api.thread_comments(number))
        issue = dict(self.work.api.issues[number], comments=len(comments), labels=[])
        self.assertEqual(read_journal(issue, comments, VENUE)['question']['field'], 'postal_directions')
        self.assertIn('No reply is needed until a decision is posted.', issue['body'])
        self.assertIn('6 Example Rd N', self.work.send.call_args.args[0]['body'])

        repo = dict(id=12, full_name=REPOSITORY, default_branch='main')
        actor = dict(id=intake.APP_ACTOR, login=intake.APP_LOGIN, type='Bot')
        event = dict(repository=repo, action='completed', workflow_run=dict(
            head_repository=repo, head_branch='main', event='workflow_dispatch', path=WORKFLOW_PATH,
            workflow_id=WORKFLOW_ID, run_attempt=1, actor=actor, triggering_actor=actor,
            status='completed', conclusion='failure', display_title=DAILY_TITLE + NOW.date().isoformat()))
        env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF=BRANCH,
                   GITHUB_EVENT_NAME='workflow_run')
        mode, only, expected = workflow_mode(env, event)
        api = FakeAPI([issue], {str(number): comments})
        with redirect_stdout(StringIO()):
            run_online(api, self.work.bundle, self.work.registry, (present,), mode, only, expected, HEAD)
            self.assertEqual([write[0] for write in api.writes], ['PATCH', 'POST'])
            presented = api.issues[number]
            self.assertEqual(presented['state'], 'open')
            self.assertEqual(presented['labels'], [{'name': 'Action required'}])
            self.assertIn('6 Example Rd N', presented['title'])
            opening = presented['body'].split('\n\n<details>', 1)[0]
            self.assertIn('6 Example Rd N', opening)
            self.assertNotIn('No reply is needed', opening)
            self.assertEqual(api.comments[str(number)], comments)
            api.writes.clear()
            run_online(api, self.work.bundle, self.work.registry, (present,), mode, only, expected, HEAD)
        self.assertFalse(api.writes)
        self.work.send.assert_called_once()

    def publisher(self, place):
        panel = panel_details(place)
        case = [VENUE, signatures(self.row, self.location)['binding_signature'], None, 0, []]
        issue = dict(number=701, id=81002)
        state = initial_state(issue, case, self.row, self.location, self.entry, None)
        found = (issue, state, [], self.row, self.location, self.entry)
        return owner.primary_decision(self.work, found, {place.cid: (place, panel)}, [], dict(state['fields']), [])

    def test_material_changes_remain(self):
        for place in (self.panel('6 Example Rd N'), self.panel('4 Example Rd S'), self.panel('4 Another Rd N'),
                      self.panel(code='AB1 2EF')):
            with self.subTest(place=place):
                self.assertTrue(material(compare(self.evidence(place), self.row, self.location, self.entry, {})))
                self.assertEqual(self.publisher(place)[1]['field'], 'postal_directions')
        self.assertEqual(self.publisher(self.panel(cid='1234567890124'))[1]['field'], 'maps_link')
        self.assertEqual(compare(self.evidence(self.panel(cid='1234567890124', name='Another Tap')),
                                 self.row, self.location, self.entry, {})['status'], 'ambiguous')
        self.entry['location_approvals'] = []
        self.assertEqual(self.publisher(self.panel(lat=51.500091))[1]['field'], 'maps_point')

    def test_nested_readback_error_is_safe_and_does_not_block_intake(self):
        worker = intake.Intake(self.work.api, dict(source=HEAD, release=RELEASE, part=1, cases=[]),
                               (self.identity, self.work.bundle, self.work.registry))
        key = (VENUE, 'named-listing')
        worker.index, worker.conflicts = {key: [1]}, {}
        worker.issues, worker.comments = {1: {'number': 1}}, {1: []}

        def fail(*_):
            raise HTTPError('https://private.invalid/secret', 503, 'private error',
                            {'X-Private': 'private header'}, BytesIO(b'private body'))
        receipt = {'cases': []}
        output = StringIO()
        with (patch.object(worker, 'census'),
              patch.object(intake, 'case_identity', return_value=({key}, True, {(*key, 'e' * 64)}, set())),
              patch.object(intake, 'read_journal', return_value={'status': 'complete', 'evidence_retention': True}),
              patch.object(worker, 'live_thread', side_effect=lambda *_: intake.http_call('issue-comments', fail)),
              redirect_stdout(output)):
            worker.run(receipt)
        self.assertEqual(receipt['state'], 'complete')
        self.assertNotIn('completed_followups', receipt)
        self.assertEqual(output.getvalue(), 'Intake HTTP failure phase=outside-part-readback status=503 endpoint=issue-comments\n')


class PublisherDirectionsTests(TestCase):
    number = 702

    def setUp(self):
        self.row, self.location, self.entry, identity = example()
        self.row['place_name'] = 'Alder U-R: Central'
        self.location['directions_address']['street'] = '28-30 Reedbank Street, Alder-upon-Reed AB1 2CD'
        self.place = NamedPlace(FIXTURE_CID, self.row['pub_name'],
                                '28-30 Reedbank St, Alder-upon-Reed AB1 2CD, United Kingdom',
                                self.location['lat'], self.location['lng'])
        self.entry['google_listing'] = dict(self.row, matched_name=self.place.title, maps_url=self.place.link)
        bundle = dict(rows=[self.row], locations={VENUE: self.location}, release_id=RELEASE, trading_notices={})
        registry = dict(venues={VENUE: self.entry})
        issue = dict(number=self.number, id=81003, title='', body='', comments=0, locked=False,
                     state='open', user=BOT, html_url=f'https://github.com/{REPOSITORY}/issues/{self.number}')
        self.api = Inventory([issue], {self.number: []}, self.number)
        self.work = workflow(self.api, bundle, registry, [])
        self.work.visitor = Mock()
        self.work.send = Mock(return_value='accepted')
        self.evidence = Mock(maps_primary=Mock(return_value=self.place))

        binding = signatures(self.row, self.location)['binding_signature']
        case = [VENUE, binding, 'c' * 64, AMBIGUOUS, [[AMBIGUOUS, NOW.date().isoformat(), 'search']]]
        payload = dict(source=HEAD, release=RELEASE, cases=[case], browser='d' * 32, finished=NOW.isoformat())
        worker = intake.Intake(self.api, payload, (identity, bundle, registry), now=NOW)
        title, readable = worker.render(case, {})
        kind = 'named-listing'
        evidence = f'<!-- bass-maps-audit-evidence:v1:{VENUE}:{kind}:{case[2]} -->'
        presentation = f'<!-- bass-maps-audit-presentation:v2:{intake.presentation_key(case)}:review -->'
        self.api.issues[self.number].update(title=title, body=f'{readable}\n\n{evidence}\n{presentation}\n'
                                             f'<!-- bass-maps-audit-case:{VENUE}:{kind} -->')
        worker.census()
        worker.evidence_comment(issue, (VENUE, kind), f'Audit evidence recorded for this case.\n\n{evidence}\n{presentation}')
        result = dict(issue=self.number)
        worker.followthrough(case, result)
        for _ in range(2):
            request = request_for(owner.context(self.work, self.number)[1])
            observed = datetime.fromisoformat(request['due']) + timedelta(hours=2)
            check = {key: request[key] for key in ('issue', 'issue_id', 'token', 'due')}
            check.update(observed=observed.isoformat(), results=[['ambiguous', 'search']])
            worker.now = observed + timedelta(minutes=1)
            payload['finished'] = worker.now.isoformat()
            worker.followthrough(case, result, check)
        self.day = worker.now.date()
        self.api.writes.clear()

    def invoke(self, *, token=None):
        event = dict(repository={'full_name': REPOSITORY}, sender={'id': OWNER_ID})
        if token:
            event['inputs'] = {'maps_issue': str(self.number), 'maps_reconcile': token}
        mode = 'maps-reconcile' if token else 'intake'
        env = dict(GITHUB_EVENT_PATH='fixture', GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF='refs/heads/main',
                   GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_NAME='workflow_dispatch' if token else 'schedule',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_ACTOR_ID=str(OWNER_ID), GH_TOKEN='', BASS_MAPS_OWNER_EMAIL='1')
        with (patch('sys.argv', ['venue_owner_workflow.py', mode]),
              patch.object(Path, 'read_text', return_value=json.dumps(event)),
              patch('venue_owner_workflow.BassGitHub', return_value=self.api),
              patch('venue_owner_workflow.git', return_value=self.work.head),
              patch('venue_owner_workflow.workflow_at', return_value=self.work),
              patch('venue_owner_workflow.today', return_value=self.day),
              patch('venue_owner_workflow.Evidence', return_value=self.evidence),
              patch.object(owner, 'Evidence', return_value=self.evidence),
              patch('venue_owner_workflow.production_publish', side_effect=forbidden), redirect_stdout(StringIO()) as output):
            owner_main(env)
        return json.loads(output.getvalue().splitlines()[-1])

    def delivered(self):
        with patch.object(owner, 'different_directions', legacy_different_directions):
            self.assertEqual(self.invoke()['maps_owner_cases'], {str(self.number): 'awaiting-original-owner-reply'})
        self.work.send.assert_called_once()
        self.work.send = Mock(side_effect=forbidden)
        self.api.writes.clear()
        found = owner.context(self.work, self.number)
        self.assertEqual(len(found[2]), 7)
        self.assertNotIn('pin_review', found[1])
        return found, owner.reconciliation_token(found)

    def test_scheduled_publisher_closes_first_encounter_without_question_or_mail(self):
        before = deepcopy((self.work.bundle, self.work.registry))
        self.work.send.side_effect = forbidden
        self.assertEqual(self.invoke()['maps_owner_cases'], {str(self.number): 'closed'})
        self.assertEqual(self.invoke()['maps_owner_cases'], {})
        self.assertEqual(self.api.writes, ['comment', 'issue'])
        state = read_journal(self.api.issues[self.number], self.api.comments[self.number], VENUE)
        self.assertEqual((state['status'], state['question']), ('complete', None))
        self.assertNotIn('bass-maps-owner-question:', self.api.comments[self.number][-1]['body'])
        self.assertEqual((self.work.bundle, self.work.registry), before)
        self.work.send.assert_not_called()
        self.evidence.maps_primary.assert_called_once()

    def test_real_locality_conflict_still_reaches_publisher_question_and_mail(self):
        self.evidence.maps_primary.return_value = replace(self.place,
                                                         address=self.place.address.replace('Alder-upon-Reed', 'Alder-upon-Rye'))
        self.assertEqual(self.invoke()['maps_owner_cases'], {str(self.number): 'awaiting-original-owner-reply'})
        self.assertEqual(owner.context(self.work, self.number)[1]['question']['field'], 'postal_directions')
        self.work.send.assert_called_once()

    def test_single_issue_rehearsal_and_guarded_retirement_preserve_the_seven_comments(self):
        recorded_place = replace(self.place, address=self.place.address.removesuffix(', United Kingdom'))
        self.evidence.maps_primary.return_value = recorded_place
        found, token = self.delivered()
        self.evidence.maps_primary.return_value = self.place
        before = deepcopy((self.work.bundle, self.work.registry, found[0], found[2]))
        preview = rehearse_formatting([found[0]], {str(self.number): found[2]}, self.number,
                                      self.work.bundle, self.work.registry, self.place)
        self.assertEqual((preview['token'], preview['result'], preview['repeat']), (token, 'closed', 'already-reconciled'))
        self.assertFalse(self.api.writes)
        self.evidence.maps_primary.reset_mock()

        with (patch.object(owner, 'checked_panel', wraps=owner.checked_panel) as checked,
              patch.object(owner, 'visitor_approval', wraps=owner.visitor_approval) as approval):
            self.assertEqual(self.invoke(token=token)['result'], 'closed')
        checked.assert_called_once_with(self.evidence, self.row, self.location, self.entry, self.work.registry,
                                        self.place.cid, full=True, allow_country_suffix=True)
        self.assertEqual(approval.call_args_list[-1].args, (self.place,))
        self.assertEqual(approval.call_args_list[-1].kwargs, {'allow_country_suffix': True})
        self.assertEqual(self.invoke(token=token)['result'], 'already-reconciled')
        self.assertEqual(self.api.writes, ['comment', 'issue'])
        self.assertEqual(self.api.comments[self.number][:-1], before[3])
        self.assertEqual(self.api.issues[self.number]['body'], before[2]['body'])
        self.assertEqual((self.work.bundle, self.work.registry), before[:2])
        final = read_journal(self.api.issues[self.number], self.api.comments[self.number], VENUE)
        self.assertEqual((final['status'], final['question'], final['checks'], final['last_owner_disposition']),
                         ('complete', None, found[1]['checks'], None))
        self.assertEqual(final['google_primary']['panels'], [panel_details(self.place, allow_country_suffix=True)])
        self.evidence.maps_primary.assert_called_once_with(self.row, self.location, self.entry, self.work.registry, self.place.cid)
        self.work.visitor.assert_called_once_with(self.row, self.location, visitor_approval(self.place), owner.LIVE_URL + '/',
                                                  ordinary_directions=True)
        self.work.send.assert_not_called()

    def test_stale_token_edited_comment_reply_or_changed_panel_cannot_retire_it(self):
        _, token = self.delivered()
        self.evidence.maps_primary.reset_mock()
        self.assertEqual(self.invoke(token='f' * 64)['result'], 'reconciliation-held')
        self.api.edited.add(self.api.comments[self.number][0]['id'])
        self.assertEqual(self.invoke(token=token)['result'], 'reconciliation-held')
        self.api.edited.clear()
        self.evidence.maps_primary.assert_not_called()

        self.evidence.maps_primary.return_value = replace(self.place, lat=self.place.lat + 0.000001)
        self.assertEqual(self.invoke(token=token)['result'], 'formatting-panel-changed')
        self.evidence.maps_primary.return_value = replace(self.place,
                                                         address=self.place.address.replace('United Kingdom', 'France'))
        self.assertEqual(self.invoke(token=token)['result'], 'formatting-panel-unverified')
        self.work.visitor.assert_not_called()
        self.assertFalse(self.api.writes)

        reply = dict(id=OWNER_ID, login=REPOSITORY.split('/')[0], type='User')
        self.api.add_comment(self.number, 'Keep existing', reply)
        replied = owner.reconciliation_token(owner.context(self.work, self.number))
        self.assertEqual(self.invoke(token=replied)['result'], 'reconciliation-held')
        self.assertFalse(self.api.writes)
        self.work.send.assert_not_called()

    def test_interrupted_closure_requires_the_same_token_and_fresh_readback(self):
        _, token = self.delivered()
        request = self.api.request

        def interrupted(method, endpoint, payload=None):
            if method == 'PATCH':
                raise OSError('fixture interruption before closure')
            return request(method, endpoint, payload)

        with patch.object(self.api, 'request', side_effect=interrupted), self.assertRaises(OSError):
            self.invoke(token=token)
        self.assertEqual(self.api.writes, ['comment'])
        self.assertEqual(self.invoke(token='f' * 64)['result'], 'reconciliation-held')
        self.work.public = Mock(return_value=False)
        self.assertEqual(self.invoke(token=token)['result'], 'awaiting-readback')
        self.assertEqual(self.api.writes, ['comment'])
        self.work.public.return_value = True
        self.assertEqual(self.invoke(token=token)['result'], 'closed')
        self.assertEqual(self.api.writes, ['comment', 'issue'])
        self.assertEqual(self.work.visitor.call_count, 2)
        self.work.send.assert_not_called()
