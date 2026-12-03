import copy
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from audit_map_health import apply_check, health_audit, select_batch
from coordinate_sources import name_matches, parse_camra, recheck_pin, resolve_new_pin
from directory_release import (build_bundle, build_ledger, permanent_id, read_json,
                               read_rows, reconcile, validate_release, venue_key, write_json, write_release, write_rows)
from ingest_directory import stage_import


def row(name='Example Inn', postcode='BS1 1AA'):
    return dict(country='England', area='Somerset', pub_name=name, place_name='Bristol', postcode=postcode,
                pg='Perm', last='2026 Q3', dispense='H', notes='')


def pin():
    return {'lat': 51.45, 'lng': -2.59, 'source': 'manual-review', 'evidence': [{
        'source': 'camra', 'url': 'https://camra.org.uk/pubs/example-123', 'checked_at': date.today().isoformat(),
        'reference_coordinate': {'lat': 51.45, 'lng': -2.59}, 'reference_postcode': 'BS1 1AA'}]}


def registry_for(rows):
    venues = {}
    for listing in rows:
        key = venue_key(listing)
        identifier = permanent_id(key)
        listing['venue_id'] = identifier
        venues[identifier] = {'aliases': [key], 'current_key': key, 'listing': copy.deepcopy(listing), 'verified_pin': pin()}
    return {'schema_version': 1, 'venues': venues}


class IdentityTests(unittest.TestCase):
    def test_reviewed_postcode_correction_preserves_permanent_id_and_pin(self):
        before = row('GJ Muckers', 'SK11 6JL')
        registry = registry_for([before])
        after = dict(before, postcode='SK11 7NE')
        decision = {'identity_aliases': {venue_key(after): {
            'previous_key': venue_key(before), 'reason': 'same named address and physical location',
            'source_url': 'https://camra.org.uk/pubs/example', 'checked_at': date.today().isoformat(), 'reference_postcode': 'SK11 6JL'}}}
        rows, updated, report = reconcile([after], registry, decision)
        self.assertEqual(report['errors'], [])
        self.assertEqual(rows[0]['venue_id'], before['venue_id'])
        self.assertEqual(updated['venues'][before['venue_id']]['verified_pin']['lat'], 51.45)
        self.assertEqual(report['changes'][0]['type'], 'identity_change')

    def test_unreviewed_postcode_change_keeps_published_listing(self):
        before = row()
        registry = registry_for([before])
        incoming = dict(before, postcode='BS1 1AB')
        rows, reconciled, report = reconcile([incoming], registry, {}, [before])
        self.assertEqual(report['errors'], [])
        self.assertEqual(rows, [before])
        self.assertEqual(reconciled['venues'], registry['venues'])
        self.assertEqual(set(report['pdf_identity_holds']), {venue_key(incoming)})

    def test_possible_rename_at_same_address_is_quarantined(self):
        before = row()
        registry = registry_for([before])
        renamed = row('New Name')
        rows, _, report = reconcile([renamed], registry, {}, [before])
        self.assertEqual(rows, [before])
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['pdf_identity_holds'][venue_key(renamed)]['observations'][venue_key(renamed)], [renamed])

    def test_locality_change_with_ambiguous_prior_identities_requires_review(self):
        first = row()
        second = dict(first, place_name='Bristol Centre')
        registry = registry_for([first, second])
        after = dict(first, place_name='Bristol (label correction)')
        rows, updated, report = reconcile([after], registry, {}, [first, second])
        self.assertEqual(report['errors'], [])
        hold = report['pdf_identity_holds'][venue_key(after)]
        self.assertEqual(set(hold['candidates']), {first['venue_id'], second['venue_id']})
        self.assertCountEqual(rows, [first, second])
        self.assertEqual(updated['venues'], registry['venues'])
        self.assertEqual(report['changes'], [])

    def test_active_same_name_and_postcode_branch_allows_distinct_locality(self):
        before = row()
        registry = registry_for([before])
        branch = dict(before, place_name='Bristol Centre')
        rows, updated, report = reconcile([branch, before], registry, {})
        self.assertEqual(report['errors'], [])
        self.assertNotEqual(rows[0]['venue_id'], before['venue_id'])
        self.assertIsNone(updated['venues'][rows[0]['venue_id']]['verified_pin'])
        self.assertEqual(rows[1]['venue_id'], before['venue_id'])

    def test_postcode_spacing_cannot_bypass_locality_identity_review(self):
        before = row()
        registry = registry_for([before])
        after = dict(before, place_name='Bristol (label correction)', postcode='bs11aa')
        rows, updated, report = reconcile([after], registry, {}, [before])
        self.assertIn(venue_key(after), report['pdf_identity_holds'])
        self.assertEqual(rows, [before])
        self.assertEqual(updated['venues'], registry['venues'])

    def test_auto_equivalence_requires_one_published_premises_and_explicit_aka(self):
        before = dict(row('Fox Lodge (Back Bar)'), place_name='West End')
        registry = registry_for([before])
        original_pin = registry['venues'][before['venue_id']]['verified_pin']
        original_pin['premises_review'] = {'venue_key': venue_key(before), 'precision': 'site', 'basis': 'Reviewed site',
                                           'checked_at': date.today().isoformat(), 'point': {'lat': 51.45, 'lng': -2.59},
                                           'sources': ['https://camra.org.uk/pubs/example-123']}
        after = dict(row('Fox Lodge'), place_name='Westend', notes='AKA Back Bar')
        rows, updated, report = reconcile([after], registry, {}, [before])
        identifier = before['venue_id']
        self.assertEqual(rows, [dict(after, venue_id=identifier)])
        self.assertEqual(updated['venues'][identifier]['verified_pin'], registry['venues'][identifier]['verified_pin'])
        self.assertEqual(report['pdf_equivalences'][venue_key(after)]['search_aliases'], ['Back Bar'])
        later = dict(after, place_name='West  End', notes='')
        later_rows, later_registry, _ = reconcile([later], updated, {}, rows)
        ledger = build_ledger(later_rows, later_registry)
        self.assertEqual(ledger['records'][venue_key(later)]['premises_precision'], 'site')
        bundle = build_bundle(later_rows, {}, {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}}, ledger, registry=later_registry)
        self.assertEqual(bundle['locations'][identifier]['search_aliases'], ['Back Bar'])

        doubtful = dict(after, notes='Home of the Back Bar')
        rows, _, report = reconcile([doubtful], registry, {}, [before])
        self.assertEqual(rows, [before])
        self.assertIn(venue_key(doubtful), report['pdf_identity_holds'])

    def test_two_source_spellings_competing_for_one_premises_are_held_together(self):
        before = dict(row('Evening Inn'), place_name='West End')
        registry = registry_for([before])
        spellings = [dict(before, place_name='Westend', last='2026 Q4'), dict(before, last='2026 Q4')]
        rows, updated, report = reconcile(spellings, registry, {}, [before])
        self.assertEqual(rows, [before])
        self.assertEqual(updated['venues'], registry['venues'])
        self.assertEqual(len(report['pdf_identity_holds']), 1)
        self.assertEqual(set(next(iter(report['pdf_identity_holds'].values()))['observations']),
                         {venue_key(row) for row in spellings})

    def test_equal_name_without_place_or_postcode_evidence_remains_a_new_identity(self):
        before = row('Cross Keys')
        registry = registry_for([before])
        unrelated = dict(row('Cross Keys', 'BA1 1AA'), place_name='Bath')
        rows, _, report = reconcile([unrelated], registry, {}, [before])
        self.assertFalse(report['pdf_identity_holds'])
        self.assertNotEqual(rows[0]['venue_id'], before['venue_id'])

    def test_corrupt_alias_shared_by_two_ids_still_fails_the_gate(self):
        first, second = row('First Inn'), row('Second Inn')
        registry = registry_for([first, second])
        registry['venues'][second['venue_id']]['aliases'].append(venue_key(first))
        _, _, report = reconcile([first, second], registry, {}, [first, second])
        self.assertTrue(any('multiple venues' in message for message in report['errors']))

    def test_same_name_in_new_locality_and_different_full_postcode_is_new_venue(self):
        before = row()
        registry = registry_for([before])
        after = dict(before, place_name='Bristol Centre', postcode='BS1 1AB')
        rows, updated, report = reconcile([after], registry, {})
        self.assertEqual(report['errors'], [])
        self.assertNotEqual(rows[0]['venue_id'], before['venue_id'])
        self.assertIsNone(updated['venues'][rows[0]['venue_id']]['verified_pin'])

    def test_duplicate_agreement_collapses_and_historical_decision_stays_inactive(self):
        one, two = row('Black Lion'), dict(row('Black Lion'), pg='Guest', last='2026 Q2')
        decision = {'duplicate_resolutions': {venue_key(one): {'accepted': {'pg': 'Perm', 'last': '2026 Q3'},
                    'rejected': [{'pg': 'Guest', 'last': '2026 Q2'}], 'source_url': 'https://example.test/pdf',
                    'reason': 'reviewed conflicting older record', 'checked_at': date.today().isoformat()}}}
        rows, _, report = reconcile([one, one], {'venues': {}}, decision)
        self.assertEqual(rows, [dict(one, venue_id=permanent_id(venue_key(one)))])
        self.assertEqual(report['pdf_duplicates'][venue_key(one)]['observations'], [one, one])
        self.assertEqual(report['pdf_duplicates'][venue_key(one)]['disposition'], 'agreed')
        rows, updated, report = reconcile([one, two], {'venues': {}}, decision)
        self.assertEqual(rows, [])
        self.assertEqual(updated['venues'], {})
        self.assertEqual(report['pdf_duplicates'][venue_key(one)]['disposition'], 'withheld')

    def test_distinct_new_pub_gets_own_id_and_no_verified_pin(self):
        old = row()
        registry = registry_for([old])
        rows, updated, report = reconcile([old, row('Other Inn')], registry, {})
        self.assertEqual(report['errors'], [])
        self.assertNotEqual(rows[0]['venue_id'], rows[1]['venue_id'])
        self.assertIsNone(updated['venues'][rows[1]['venue_id']]['verified_pin'])


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / 'published'
        self.stage = Path(self.temporary.name) / 'candidate'
        self.rows = [row(f'Example Inn {i}') for i in range(20)]
        self.registry = registry_for(self.rows)
        self.metadata = {'directory_label': 'Test directory'}
        self.postcodes = {'BS1 1AA': {'lat': 51.46, 'lng': -2.58}}
        write_release(self.root, self.rows, self.registry, self.metadata, self.postcodes)

    def tearDown(self):
        self.temporary.cleanup()

    def test_offline_reimport_preserves_bound_business_listing_after_dispense_change(self):
        listing = self.rows[0]
        key = listing['venue_id']
        self.registry['venues'][key]['google_listing'] = dict(listing, maps_url='https://www.google.com/maps?cid=123')
        write_release(self.root, self.rows, self.registry, self.metadata, self.postcodes)
        candidate = self.root / 'input.csv'
        revised = [dict(r, notes='Updated dispense note') if r['venue_id'] == key else r for r in self.rows]
        write_rows(candidate, revised)
        result = stage_import(candidate, self.root, self.stage, check_sources=False)
        self.assertTrue(result['valid'], result['errors'])
        link = read_json(self.stage / 'directory-release.json')['locations'][key]['google_listing']
        self.assertEqual(link, {'maps_url': 'https://www.google.com/maps?cid=123'})

    def test_complete_consistent_release_passes(self):
        self.assertEqual(validate_release(self.root), [])

    def test_malformed_trading_notice_cannot_enter_a_release(self):
        identifier = self.rows[0]['venue_id']
        notice = {'venue_id': identifier, 'text': 'Operator update', 'published_at': '2026-11-25'}
        manifest = {'schema_version': 1, 'manual_hides': [], 'notices': [notice]}
        ledger = build_ledger(self.rows, self.registry)
        for change in [{'published_at': None}, {'published_at': '20261125'}, {'review_by': '2027-02-30'},
                       {'review_by': '2026-11-24'}]:
            with self.subTest(change=change):
                manifest['notices'] = [dict(notice, **change)]
                with self.assertRaisesRegex(ValueError, '[Tt]rading notice'):
                    build_bundle(self.rows, self.metadata, self.postcodes, ledger, manifest)

    def test_same_exact_point_cannot_be_reused_for_different_postcodes(self):
        rows = copy.deepcopy(self.rows)
        rows[-1]['postcode'] = 'BS1 1AB'
        registry = registry_for(rows)
        registry['venues'][rows[-1]['venue_id']]['verified_pin']['evidence'][0]['reference_postcode'] = 'BS1 1AB'
        write_release(self.stage, rows, registry, self.metadata, dict(self.postcodes, **{'BS1 1AB': {'lat': 51.46, 'lng': -2.58}}))
        self.assertTrue(any('exact point is reused' in error for error in validate_release(self.stage)))

    def test_wrong_address_evidence_cannot_verify_a_venue(self):
        registry = copy.deepcopy(self.registry)
        registry['venues'][self.rows[0]['venue_id']]['verified_pin']['evidence'][0]['reference_postcode'] = 'BS9 9ZZ'
        write_release(self.stage, self.rows, registry, self.metadata, self.postcodes)
        self.assertTrue(any('different address' in error for error in validate_release(self.stage)))

    def test_directions_address_uses_current_evidence_for_the_same_building(self):
        rows = [row()]
        registry = registry_for(rows)
        identifier = rows[0]['venue_id']
        venue_pin = registry['venues'][identifier]['verified_pin']
        evidence = venue_pin['evidence'][0]
        older = (date.today() - timedelta(days=1)).isoformat()
        venue_pin['evidence'] = [
            dict(evidence, reference_address='Wrong Postcode Road', reference_postcode='BS9 9ZZ'),
            dict(evidence, reference_address='Other Building Road', reference_coordinate={'lat': 51.46, 'lng': -2.58}),
            dict(evidence, reference_address='Old Address Road', disposition='superseded'),
            dict(evidence, reference_address='8 John Street', checked_at=older),
        ]
        bundle = build_bundle(rows, self.metadata, self.postcodes, build_ledger(rows, registry))
        self.assertEqual(bundle['locations'][identifier]['directions_address'], {
            'street': '8 John Street', 'postcode': 'BS1 1AA', 'checked_at': older,
        })

    def test_corrupt_ledger_or_map_bundle_is_rejected(self):
        path = self.root / 'coordinate-verification.json'
        ledger = read_json(path)
        ledger['records'][venue_key(self.rows[0])]['lat'] = 55
        write_json(path, ledger)
        self.assertTrue(any('ledger' in error for error in validate_release(self.root)))
        write_release(self.root, self.rows, self.registry, self.metadata, self.postcodes)
        path = self.root / 'directory-release.json'
        bundle = read_json(path)
        bundle['rows'].pop()
        write_json(path, bundle)
        self.assertTrue(any('Map release' in error for error in validate_release(self.root)))

    def test_verified_coordinate_move_requires_review_even_with_fresh_evidence(self):
        registry = copy.deepcopy(self.registry)
        point = registry['venues'][self.rows[0]['venue_id']]['verified_pin']
        point['lat'] += 0.02
        point['evidence'][0]['reference_coordinate']['lat'] += 0.02
        write_release(self.stage, self.rows, registry, self.metadata, self.postcodes)
        errors = validate_release(self.stage, self.root)
        self.assertTrue(any('moved more than 50' in error for error in errors))

    def test_source_outage_allows_new_approximate_pub_without_moving_existing_pins(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        write_rows(candidate, self.rows + [dict(row('New Inn'), venue_id='')])
        before = (self.root / 'directory-release.json').read_bytes()
        proposals = [{'name': 'New Inn', 'source_status': 'named_page_checked'}]
        with patch('ingest_directory.resolve_new_pin', side_effect=TimeoutError('source offline')), patch(
                'research_locations.discover', return_value=(proposals, {'complete': True})) as discover:
            report = stage_import(candidate, self.root, self.stage)
        discover.assert_called_once()
        discovered_row, discovered_centre = discover.call_args.args
        self.assertEqual(discovered_row['pub_name'], 'New Inn')
        self.assertEqual(discovered_centre, self.postcodes['BS1 1AA'])
        self.assertTrue(report['valid'], report['errors'])
        self.assertEqual(report['summary']['postcode_fallbacks'], 1)
        self.assertEqual(report['summary']['added_count'], 1)
        self.assertEqual((self.root / 'directory-release.json').read_bytes(), before)

    def test_selected_upload_pdf_is_staged_as_canonical_without_replacing_other_files(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        write_rows(candidate, self.rows)
        uploaded = Path(self.temporary.name) / 'source upload.pdf'
        uploaded.write_bytes(b'%PDF-upload')
        unrelated = self.root / 'reference.pdf'
        unrelated.write_bytes(b'%PDF-reference')
        canonical = self.root / 'latest-bass-directory.pdf'
        canonical.write_bytes(b'%PDF-old-canonical')
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        with patch('ingest_directory.validate_pdf_listings', return_value=[]):
            report = stage_import(candidate, self.root, self.stage, check_sources=False, source_pdf=uploaded)
        self.assertTrue(report['valid'], report['errors'])
        self.assertEqual((self.stage / 'latest-bass-directory.pdf').read_bytes(), b'%PDF-upload')
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)
        self.assertEqual(uploaded.read_bytes(), b'%PDF-upload')

    def test_failed_import_leaves_published_release_untouched(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        write_rows(candidate, self.rows + [dict(self.rows[0], pg='Invalid')])
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        report = stage_import(candidate, self.root, self.stage, check_sources=False)
        self.assertFalse(report['valid'])
        self.assertIn('invalid P/G', ' '.join(report['errors']))
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)

    def test_unreviewed_locality_edit_keeps_pin_and_other_changes_stage(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        rows = copy.deepcopy(self.rows)
        rows[0]['place_name'] += ' (label correction)'
        rows[1]['last'] = '2026 Q4'
        write_rows(candidate, rows)
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with patch('ingest_directory.resolve_new_pin', return_value=None) as resolver, patch(
                'ingest_directory.postcode_coordinates', return_value=self.postcodes) as coordinates:
            report = stage_import(candidate, self.root, self.stage)
        self.assertTrue(report['valid'], report['errors'])
        resolver.assert_not_called()
        coordinates.assert_called_once()
        published = read_rows(self.stage / 'pubs.csv')
        self.assertIn(self.rows[0], published)
        self.assertIn(rows[1], published)
        self.assertIn(venue_key(rows[0]), read_json(self.stage / 'location-review.json')['pdf_identity_reviews'])
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)

    def test_quarantine_does_not_hide_abnormal_source_growth(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        suspicious = [dict(self.rows[i], postcode=f'BS1 1A{letter}', venue_id='') for i, letter in enumerate('BEF')]
        write_rows(candidate, self.rows + suspicious)
        with patch('ingest_directory.postcode_coordinates') as lookup:
            result = stage_import(candidate, self.root, self.stage)
        self.assertFalse(result['valid'])
        self.assertIn('Row count changed too much', ' '.join(result['errors']))
        self.assertEqual(len(read_json(self.stage / 'reconciliation-report.json')['pdf_identity_holds']), 3)
        lookup.assert_not_called()

    def test_reviewed_locality_edit_preserves_identity_pin_and_downgrade_guard(self):
        candidate = Path(self.temporary.name) / 'raw.csv'
        rows = copy.deepcopy(self.rows)
        before = rows[0]
        rows[0] = dict(before, place_name=before['place_name'] + ' (label correction)')
        write_rows(candidate, rows)
        decision = {'identity_aliases': {venue_key(rows[0]): {
            'previous_key': venue_key(before), 'reason': 'reviewed locality label correction',
            'source_url': 'https://camra.org.uk/pubs/example', 'checked_at': date.today().isoformat(),
            'reference_postcode': before['postcode']}}}
        write_json(self.root / 'ingestion-decisions.json', decision)
        published = {p.name: p.read_bytes() for p in self.root.iterdir()}
        report = stage_import(candidate, self.root, self.stage, check_sources=False)
        self.assertTrue(report['valid'], report['errors'])
        self.assertEqual(report['summary']['accepted_reference_points'], len(rows))
        self.assertEqual(report['summary']['postcode_fallbacks'], 0)
        staged = read_json(self.stage / 'venue-registry.json')
        identifier = before['venue_id']
        self.assertEqual(staged['venues'][identifier]['current_key'], venue_key(rows[0]))
        self.assertEqual(staged['venues'][identifier]['verified_pin'], self.registry['venues'][identifier]['verified_pin'])
        self.assertEqual(staged['venues'][identifier]['identity_reviews'], [decision['identity_aliases'][venue_key(rows[0])]])
        staged_rows = read_json(self.stage / 'directory-release.json')['rows']
        self.assertEqual(staged_rows[0]['venue_id'], identifier)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, published)
        # Identity review must retain the existing pin-loss gate as well as the
        # current point. An approximate replacement under that ID is rejected.
        staged['venues'][identifier]['verified_pin'] = None
        write_release(self.stage, staged_rows, staged, self.metadata, self.postcodes)
        self.assertTrue(any('previously verified pin lost verification' in error
                            for error in validate_release(self.stage, self.root)))

    def test_old_reference_retains_best_point_without_claiming_building_precision(self):
        registry = copy.deepcopy(self.registry)
        registry['venues'][self.rows[0]['venue_id']]['verified_pin']['evidence'][0]['checked_at'] = (date.today() - timedelta(days=401)).isoformat()
        ledger = build_ledger(self.rows, registry)
        self.assertEqual(ledger['records'][venue_key(self.rows[0])]['display_precision'], 'venue')
        self.assertEqual(build_bundle(self.rows, self.metadata, self.postcodes, ledger)['locations'][self.rows[0]['venue_id']]['premises_precision'], 'reference')

    def test_reviewed_move_is_bound_to_original_location_venue_and_new_building(self):
        rows = self.rows
        identifier = rows[0]['venue_id']
        registry = copy.deepcopy(self.registry)
        position = registry['venues'][identifier]['verified_pin']
        previous = {k: position[k] for k in ('lat', 'lng')}
        position['lat'] += .002
        point = {k: position[k] for k in ('lat', 'lng')}
        position['evidence'][0]['reference_coordinate'] = point
        shape = 'https://www.openstreetmap.org/way/123'
        position['premises_review'] = dict(venue_key=venue_key(rows[0]), previous_point=previous,
            point=point, precision='building', sources=[shape, 'https://example.org/operator'],
            building_url=shape, geometry_feature='way/123', identity_sources=['https://example.org/operator'],
            checked_at=date.today().isoformat(), basis='Named and numbered building')
        from directory_release import premises_review_valid
        basemap = 'https://osdatahub.os.uk/downloads/open/OpenMapLocal'
        point_link = 'https://www.google.com/maps?q=51.1,-2.5'
        for invalid in ([], [shape], ['https://operator.invalid/unrecorded'], [basemap], [point_link]):
            review = dict(position['premises_review'], identity_sources=invalid)
            review['sources'] = review['sources'] + [basemap, point_link]
            self.assertFalse(premises_review_valid(rows[0], dict(position, premises_review=review)))
        council = 'https://www.planning.data.gov.uk/entity/123'
        outline_review = dict(position['premises_review'], sources=[council],
                              building_url=council, identity_sources=[council])
        self.assertFalse(premises_review_valid(rows[0], dict(position, premises_review=outline_review)))
        outline_review['external_premises_checks'] = {'council_premises_outline': [council]}
        self.assertTrue(premises_review_valid(rows[0], dict(position, premises_review=outline_review)))
        write_release(self.stage, rows, registry, self.metadata, self.postcodes)
        self.assertEqual(validate_release(self.stage, self.root), [])
        position['premises_review']['previous_point'] = point
        write_release(self.stage, rows, registry, self.metadata, self.postcodes)
        self.assertTrue(any('moved' in err for err in validate_release(self.stage, self.root)))
        position['premises_review']['previous_point'] = previous
        position['premises_review']['point'] = previous
        write_release(self.stage, rows, registry, self.metadata, self.postcodes)
        self.assertTrue(any('stale evidence' in err for err in validate_release(self.stage, self.root)))

    def test_weekly_confirmed_source_conflict_quarantines_pin_without_guessing_a_move(self):
        with patch('audit_map_health.recheck_pin', return_value={'status': 'conflict', 'reason': 'Source moved by 400 metres'}), patch('audit_map_health.time.sleep'):
            report = health_audit(self.root, self.stage, limit=1, check_live=False)
        self.assertTrue(report['valid'], report['errors'])
        self.assertTrue(report['notify'])
        locations = read_json(self.stage / 'directory-release.json')['locations']
        self.assertEqual(sum(p['precision'] == 'postcode' for p in locations.values()), 1)
        self.assertEqual(validate_release(self.stage, self.root, allow_review_downgrades=True), [])
        self.assertTrue(any('lost verification' in e for e in validate_release(self.stage, self.root)))

    def test_weekly_outage_retains_verified_pin_and_evidence_date(self):
        with patch('audit_map_health.recheck_pin', side_effect=TimeoutError('offline')), patch('audit_map_health.time.sleep'):
            report = health_audit(self.root, self.stage, limit=1, check_live=False)
        self.assertTrue(report['valid'])
        after = read_json(self.stage / 'venue-registry.json')
        for identifier, entry in self.registry['venues'].items():
            self.assertEqual(after['venues'][identifier]['verified_pin'], entry['verified_pin'])
        self.assertTrue(after['location_review']['active_count'])
        self.assertTrue(report['source_warnings'])

    def test_successful_unchanged_audit_stays_quiet(self):
        result = {'status': 'confirmed', 'evidence': pin()['evidence'][0]}
        with patch('audit_map_health.recheck_pin', return_value=result), patch('audit_map_health.time.sleep'):
            report = health_audit(self.root, self.stage, limit=1, check_live=False)
        self.assertTrue(report['valid'])
        self.assertFalse(report['notify'])


class SourceEvidenceTests(unittest.TestCase):
    def test_reviewed_reference_name_can_include_street_but_cannot_drift(self):
        reviewed = pin()
        reviewed['evidence'][0]['reference_name'] = 'Example Inn Rose Lane, Bristol'
        observed = dict(lat=51.45, lng=-2.59, postcode='BS1 1AA', address='Rose Lane',
                        name='Example Inn Rose Lane, Bristol')
        with patch('coordinate_sources.parse_camra', return_value=observed), patch('coordinate_sources.fetch_text'):
            self.assertEqual(recheck_pin(row(), reviewed)['status'], 'confirmed')
            observed['name'] = 'Example Inn Other Branch, Bristol'
            self.assertEqual(recheck_pin(row(), reviewed)['status'], 'conflict')

    def test_harmless_reference_name_variations_do_not_quarantine_correct_pins(self):
        self.assertTrue(name_matches('Pig and Pump', 'Pig & Pump, Chesterfield - Pub'))
        self.assertTrue(name_matches('Pestle and Mortar', 'Pestle & Mortar, Hinckley'))
        self.assertTrue(name_matches('GJ Muckers', 'G&j Muckers, Macclesfield - Pub'))
        self.assertTrue(name_matches('Barrels', 'Barrels Ale House, Berwick'))
        self.assertFalse(name_matches('Red Lion', 'Red Lion and Crown, Bristol'))
        self.assertTrue(name_matches('Boons', 'Boons Horbury, Horbury', 'Horbury'))
        self.assertFalse(name_matches('Boons', 'Boons Liverpool, Liverpool', 'Horbury'))
        self.assertTrue(name_matches('Bell', 'Bell at Standerwick, Standerwick - Quiz & Live Music', 'Standerwick'))
        self.assertFalse(name_matches('Bell', 'Bell at Rode, Rode', 'Standerwick'))

    def test_aged_evidence_and_source_outage_preserve_position(self):
        rows = [row()]
        registry = registry_for(rows)
        with tempfile.TemporaryDirectory() as directory:
            root, stage = Path(directory) / 'root', Path(directory) / 'stage'
            write_release(root, rows, registry, {}, {'BS1 1AA': {'lat': 51.46, 'lng': -2.58}})
            old_date = (date.today() - timedelta(days=401)).isoformat()
            # Ageing and an unreachable source cannot establish a physical move.
            registry['venues'][rows[0]['venue_id']]['verified_pin']['evidence'][0]['checked_at'] = old_date
            ledger = build_ledger(rows, registry, allow_expired=True)
            write_json(root / 'venue-registry.json', registry)
            write_json(root / 'coordinate-verification.json', ledger)
            write_json(root / 'directory-release.json', build_bundle(rows, {}, {'BS1 1AA': {'lat': 51.46, 'lng': -2.58}}, ledger))
            self.assertEqual(validate_release(root, allow_expired=True), [])
            with patch('audit_map_health.recheck_pin', side_effect=TimeoutError()), patch('audit_map_health.time.sleep'):
                report = health_audit(root, stage, limit=1, check_live=False)
            self.assertTrue(report['valid'], report['errors'])
            self.assertEqual(read_json(stage / 'directory-release.json')['locations'][rows[0]['venue_id']]['precision'], 'venue')

    def test_new_pin_requires_independent_agreement(self):
        match = {'lat': 51.45, 'lng': -2.59, 'fhrs_id': 123}
        centre = {'lat': 51.46, 'lng': -2.58}
        with patch('coordinate_sources.search', return_value=[]), patch('coordinate_sources.choose_match', return_value=match), patch('coordinate_sources.camra_reference', return_value=None):
            self.assertIsNone(resolve_new_pin(row(), centre=centre))
        reference = {'lat': 51.4501, 'lng': -2.59, 'url': 'https://camra.org.uk/pubs/1', 'name': 'Example Inn', 'postcode': 'BS1 1AA', 'address': '1 High Street'}
        with patch('coordinate_sources.search', return_value=[]), patch('coordinate_sources.choose_match', return_value=match), patch('coordinate_sources.camra_reference', return_value=reference):
            result = resolve_new_pin(row(), centre=centre)
        self.assertEqual(result['lat'], reference['lat'])
        self.assertEqual(result['evidence'][0]['source'], 'camra')

    def test_ordinary_successful_html_is_not_coordinate_evidence(self):
        with self.assertRaises(ValueError):
            parse_camra('<html><h1>Welcome</h1></html>')

    def test_camra_locality_is_preserved_when_street_address_is_missing(self):
        payload = {'@type': 'BarOrPub', 'name': 'Bell at Standerwick, Standerwick',
                   'address': {'addressLocality': 'Standerwick', 'postalCode': 'BA11 2PR'},
                   'geo': {'latitude': 51.25456, 'longitude': -2.26024}}
        page = '<script type="application/ld+json">' + json.dumps(payload) + '</script>'
        source = parse_camra(page)
        self.assertEqual(source['address'], '')
        self.assertEqual(source['locality'], 'Standerwick')

    def test_disputed_pin_cannot_be_automatically_restored(self):
        entry = {'verified_pin': dict(pin(), review_required=True, review_reason='address conflict')}
        apply_check(entry, {'status': 'confirmed', 'evidence': pin()['evidence'][0]})
        self.assertTrue(entry['verified_pin']['review_required'])

    def test_camra_recheck_requires_matching_identity_address_and_coordinate(self):
        payload = {'@type': 'BarOrPub', 'name': 'Example Inn, Bristol - Pub',
                   'address': {'postalCode': 'BS1 1AA'}, 'geo': {'latitude': 51.45, 'longitude': -2.59}}
        page = '<script type="application/ld+json">' + json.dumps(payload) + '</script>'
        with patch('coordinate_sources.fetch_text', return_value=page):
            result = recheck_pin(row(), pin())
        self.assertEqual(result['status'], 'confirmed')
        payload['geo']['latitude'] = 52
        page = '<script type="application/ld+json">' + json.dumps(payload) + '</script>'
        with patch('coordinate_sources.fetch_text', return_value=page):
            self.assertEqual(recheck_pin(row(), pin())['status'], 'conflict')


if __name__ == '__main__':
    unittest.main()
