import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from approve_location import approve, parse_location_commands
from directory_release import permanent_id, read_json, reconcile, venue_key, write_release
from research_locations import candidate_score, research
from coordinate_sources import camra_reference
from tests.test_directory_release import row


class ResearchAndApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root, self.stage = Path(self.temp.name) / 'root', Path(self.temp.name) / 'stage'
        self.listing = row()
        self.identifier = permanent_id(venue_key(self.listing))
        self.listing['venue_id'] = self.identifier
        self.registry = {'schema_version': 1, 'venues': {self.identifier: dict(
            listing=self.listing, current_key=venue_key(self.listing), aliases=[venue_key(self.listing)])}}
        write_release(self.root, [self.listing], self.registry, {}, {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}})
        (self.root / 'latest-bass-directory.pdf').write_bytes(b'test source')
        self.url = 'https://camra.org.uk/pubs/example-inn-123'
        self.command = f'/verify-location {self.identifier} {self.url}'
        self.comment = {'id': 123, 'html_url': 'https://github.com/owner/repo/issues/21#issuecomment-123'}
        self.source = dict(lat=51.45, lng=-2.59, name='Example Inn, Bristol', postcode='BS1 1AA', address='1 High Street')

    def test_targeted_research_preserves_existing_reference_coordinates(self):
        from tests.test_directory_release import pin
        ref = pin()
        self.registry['venues'][self.identifier]['verified_pin'] = ref
        write_release(self.root, [self.listing], self.registry, {}, {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}})
        with patch('research_locations.discover', return_value=([], {})), patch('research_locations.resolve_new_pin') as resolve:
            result = research(self.root, self.stage, venue_id=self.identifier)
        self.assertEqual(result['checked'], [self.identifier])
        self.assertEqual(read_json(self.stage / 'venue-registry.json')['venues'][self.identifier]['verified_pin'], ref)
        resolve.assert_not_called()

    def stage_approval(self):
        approve(self.root, self.stage, parse_location_commands(self.command), self.comment, 'owner')

    def test_host_injection_and_duplicate_venue_commands_are_rejected(self):
        for body in [self.command.replace('camra.org.uk', 'evil.test'),
                     self.command + '\n' + self.command, self.command + '; echo unsafe']:
            with self.assertRaises(ValueError):
                parse_location_commands(body)

    def test_approval_stages_fresh_evidence_and_retains_permanent_id(self):
        before = (self.root / 'venue-registry.json').read_bytes()
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=self.source):
            self.stage_approval()
        entry = read_json(self.stage / 'venue-registry.json')['venues'][self.identifier]
        self.assertEqual(entry['verified_pin']['evidence'][0]['review_url'], self.comment['html_url'])
        self.assertEqual(read_json(self.stage / 'location-review.json')['unverified_count'], 0)
        self.assertEqual((self.root / 'venue-registry.json').read_bytes(), before)

    def test_distant_or_unrelated_sources_cannot_be_approved(self):
        for source in [dict(self.source, name='Unrelated Hotel, Bristol'), dict(self.source, lat=52.0)]:
            with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
                with self.assertRaises(ValueError):
                    self.stage_approval()
        self.assertFalse((self.stage / 'directory-release.json').exists())

    def test_reviewed_postcode_correction_is_remembered_for_the_next_pdf(self):
        source = dict(self.source, postcode='BS1 1AB')
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
            self.stage_approval()
        corrected = dict(self.listing, postcode='BS1 1AB')
        rows, registry, report = reconcile([corrected], read_json(self.stage / 'venue-registry.json'), {})
        self.assertEqual(report['errors'], [])
        self.assertEqual(rows[0]['venue_id'], self.identifier)
        self.assertNotIn('metadata_issue', registry['venues'][self.identifier]['verified_pin'])

    def test_pdf_catches_up_to_owner_review_with_current_listing_details(self):
        source = dict(self.source, postcode='BS1 1AB')
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
            self.stage_approval()
        approved = read_json(self.stage / 'venue-registry.json')
        corrected = dict(self.listing, postcode='BS1 1AB', last='2026 Q4', notes='Garden open')
        competing, _, report = reconcile([self.listing, corrected], approved, {}, [self.listing])
        self.assertEqual(competing, [self.listing])
        hold, = report['pdf_identity_holds'].values()
        self.assertEqual(set(hold['observations']), {venue_key(self.listing), venue_key(corrected)})

        rows, registry, report = reconcile([corrected], approved, {}, [self.listing])
        self.assertEqual(report['errors'], [])
        self.assertFalse(report['pdf_identity_holds'])
        self.assertEqual(rows, [corrected])
        entry = registry['venues'][self.identifier]
        original_entry = approved['venues'][self.identifier]
        pin = copy.deepcopy(original_entry['verified_pin'])
        del pin['metadata_issue']
        self.assertEqual(entry['verified_pin'], pin)
        self.assertEqual(entry['location_approvals'], original_entry['location_approvals'])

        replay, replay_registry, report = reconcile([corrected], registry, {}, rows)
        self.assertEqual(report['errors'], [])
        self.assertEqual(replay, rows)
        self.assertEqual(replay_registry, registry)

        removed, inactive, report = reconcile([], registry, {}, rows)
        self.assertEqual(report['errors'], [])
        self.assertEqual(removed, [])
        disputed, _, report = reconcile([self.listing], inactive, {}, removed)
        self.assertEqual(report['errors'], [])
        self.assertEqual(disputed, [])
        self.assertIn(venue_key(self.listing), report['pdf_identity_holds'])
        returned, _, report = reconcile([corrected], inactive, {}, removed)
        self.assertFalse(report['pdf_identity_holds'])
        self.assertEqual(returned, rows)

    def test_postcode_alias_without_active_owner_proof_stays_on_hold(self):
        source = dict(self.source, postcode='BS1 1AB')
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
            self.stage_approval()
        approved = read_json(self.stage / 'venue-registry.json')
        corrected = dict(self.listing, postcode='BS1 1AB')
        key = venue_key(corrected)
        for missing in ('inactive evidence', 'missing receipt', 'wrong point', 'wrong reference postcode',
                        'disputed pin', 'old address scope', 'directions only'):
            with self.subTest(missing=missing):
                registry = copy.deepcopy(approved)
                entry = registry['venues'][self.identifier]
                pin = entry['verified_pin']
                if missing == 'inactive evidence':
                    pin['evidence'][0]['disposition'] = 'superseded_by_source_refresh'
                    pin['evidence'].append(dict(pin['evidence'][0], disposition='rejected'))
                elif missing == 'missing receipt':
                    entry['location_approvals'] = []
                elif missing == 'wrong point':
                    entry['location_approvals'][0]['approved_point']['lat'] += 0.0001
                elif missing == 'wrong reference postcode':
                    pin['evidence'][0]['reference_postcode'] = 'BS1 1AD'
                elif missing == 'disputed pin':
                    pin['review_required'] = True
                elif missing == 'old address scope':
                    entry['reviewed_postal_address'] = {'venue_key': venue_key(self.listing),
                        'street': self.source['address'], 'postcode': self.listing['postcode']}
                else:
                    pin['metadata_issue']['use_reference_for_directions'] = True
                rows, held, report = reconcile([corrected], registry, {}, [self.listing])
                self.assertEqual(report['errors'], [])
                self.assertEqual(rows, [self.listing])
                self.assertIn(key, report['pdf_identity_holds'])
                self.assertEqual(held['venues'], registry['venues'])

    def test_owner_can_review_recorded_full_source_name_variant(self):
        source = dict(self.source, name='Example Inn Rose Lane, Bristol - Local Pub')
        self.registry['venues'][self.identifier]['location_research'] = {'proposals': [dict(source, url=self.url)]}
        write_release(self.root, [self.listing], self.registry, {}, {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}})
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
            self.stage_approval()
        self.assertEqual(read_json(self.stage / 'location-review.json')['unverified_count'], 0)

    def test_owner_can_approve_camra_with_matching_locality_but_no_street_address(self):
        source = dict(self.source, name='Example Inn at Bristol, Bristol - Local Pub',
                      address='', locality='Bristol')
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=source):
            self.stage_approval()
        entry = read_json(self.stage / 'venue-registry.json')['venues'][self.identifier]
        evidence = entry['verified_pin']['evidence'][0]
        self.assertEqual(evidence['reference_address'], '')
        self.assertEqual(evidence['reference_locality'], 'Bristol')
        self.assertEqual(evidence['match'], 'owner_reviewed_named_locality_and_map')
        self.assertEqual(read_json(self.stage / 'location-review.json')['unverified_count'], 0)

    def test_changed_candidate_coordinate_requires_research_again(self):
        self.registry['venues'][self.identifier]['location_research'] = {'proposals': [dict(self.source, url=self.url)]}
        write_release(self.root, [self.listing], self.registry, {}, {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}})
        with patch('approve_location.fetch_text'), patch('approve_location.parse_camra', return_value=dict(self.source, lat=51.451)):
            with self.assertRaisesRegex(ValueError, 'changed since research'):
                self.stage_approval()
        self.assertFalse((self.stage / 'directory-release.json').exists())

    def test_fsa_outage_does_not_prevent_independent_candidate_research(self):
        candidate = dict(self.source, url=self.url, town='Bristol')
        with patch('research_locations.resolve_new_pin', side_effect=TimeoutError()), patch('research_locations.discover', return_value=([candidate], {'complete': True})) as lookup, patch('research_locations.time.sleep'):
            report = research(self.root, self.stage)
        lookup.assert_called_once()
        self.assertTrue(report['valid'])
        self.assertEqual(report['new_reference_points'], [])
        entry = read_json(self.stage / 'venue-registry.json')['venues'][self.identifier]
        self.assertNotIn('verified_pin', entry)
        self.assertEqual(entry['location_research']['proposals'][0]['url'], self.url)

    def test_candidate_name_variants_are_suggestions_without_becoming_evidence(self):
        self.assertEqual(candidate_score('Black Cat', 'Black Cat Rose Lane'), 2)
        self.assertEqual(candidate_score('Example Inn', ''), 0)
        self.assertEqual(candidate_score('Red Lion', 'Blue Boar'), 0)

    def test_omitted_map_postcode_uses_named_page_address_instead_of_failing_match(self):
        map_venue = dict(Name='Example Inn', IncID=123, Latitude=51.45, Longitude=-2.59, Postcode=None)
        with patch('audit.fetch_camra.fetch', return_value={'venues': [map_venue]}), patch('coordinate_sources.camra_page', return_value=self.source):
            match = camra_reference(self.listing, {'lat': 51.45, 'lng': -2.59})
        self.assertIsNotNone(match)
        self.assertEqual(match['postcode'], 'BS1 1AA')
        self.assertEqual(match['address'], '1 High Street')

    def test_missing_map_postcode_cannot_override_an_actual_page_address_conflict(self):
        map_venue = dict(Name='Example Inn', IncID=123, Latitude=51.45, Longitude=-2.59, Postcode=None)
        with patch('audit.fetch_camra.fetch', return_value={'venues': [map_venue]}), patch('coordinate_sources.camra_page', return_value=dict(self.source, postcode='BS1 1AB')):
            self.assertIsNone(camra_reference(self.listing, {'lat': 51.45, 'lng': -2.59}))
