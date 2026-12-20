"""Offline checks for intake diagnostics and the pin/publisher address boundary."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import bass_maps_case_intake as intake
from bass_maps_assessment import different_directions, panel_details, same_street
from bass_maps_followthrough import initial_state
import bass_maps_owner as owner
from bass_maps_cases import AMBIGUOUS, signatures
from bass_pin_review import compare, material
from bass_pin_review_run import run
from hermes_bass_maps_cases import verify_receipt
from hermes_google_audit import MAIN_REF, PUBLIC_RELEASE, RAW_ROOT
from tests.test_bass_maps_owner import OwnerApi
from venue_owner_maps import NamedPlace, cid_url
from venue_owner_workflow import Workflow


VENUE = 'v-11111111-1111-4111-8111-111111111111'
HEAD = 'a' * 40
RELEASE = 'b' * 64
FIXTURE_CID = '1234567890123'
NOW = datetime(2030, 1, 2, tzinfo=timezone.utc)
INTAKE_API = intake.IntakeGitHub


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
