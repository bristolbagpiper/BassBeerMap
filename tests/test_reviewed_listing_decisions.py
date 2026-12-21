import copy
import hashlib
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from directory_release import (build_bundle, build_ledger, permanent_id, read_json, read_rows, reconcile,
                               validate_pdf_listings, venue_key, write_json, write_release, write_rows)
from ingest_directory import stage_import


def listing(name='Example Inn', postcode='BS1 1AA', notes=''):
    return dict(country='England', area='Somerset', pub_name=name, place_name='Bristol', postcode=postcode,
                pg='Perm', last='2026 Q3', dispense='H', notes=notes)


def registry_for(*rows):
    venues = {}
    for row in rows:
        key = venue_key(row)
        identifier = permanent_id(key)
        snapshot = dict(row, venue_id=identifier)
        venues[identifier] = {'aliases': [key], 'current_key': key,
                              'listing': snapshot, 'verified_pin': {'lat': 51.45, 'lng': -2.59,
                              'source': 'reviewed', 'evidence': []}}
    return {'schema_version': 1, 'venues': venues}


def review(**extra):
    return dict(reason='checked against the source directory', source_url='https://example.test/source',
                checked_at=date.today().isoformat(), **extra)


class ReviewedListingDecisionTests(unittest.TestCase):
    def test_reviewed_postcode_correction_round_trips_exact_pdf(self):
        source = listing(notes='Original sourcing notes')
        key = venue_key(source)
        identifier = permanent_id(key)
        original = dict(source, venue_id=identifier)
        corrected = dict(original, postcode='BS1 1AB')
        corrected_key = venue_key(corrected)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / 'latest-bass-directory.pdf'
            pdf.write_bytes(b'fixture release')
            digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
            correction = review(pdf_sha256=digest, venue_id=identifier, observation=source,
                                postcode='BS1 1AB', address='Example Street, Bristol BS1 1AB',
                                reviewed_by='Example owner', review_url='https://example.test/review')
            decisions = {'pdf_postcode_corrections': {key: correction}}
            coordinates = {code: {'lat': 51.45, 'lng': -2.59} for code in ('BS1 1AA', 'BS1 1AB')}
            metadata = {'new_or_returning': [key]}
            registry = registry_for(source)
            write_release(root, [original], registry, metadata, coordinates)
            write_json(root / 'ingestion-decisions.json', decisions)
            observations = root / 'observations.csv'
            write_rows(observations, [source])
            stage = root / 'candidate'

            def parse_fixture(_pdf, highlights):
                highlights.append(key)
                return [source]

            with patch('convert_pdf_to_csv.PdfReader'), patch('convert_pdf_to_csv.parse_pdf_rows', side_effect=parse_fixture):
                result = stage_import(observations, root, stage, check_sources=False)
                self.assertTrue(result['valid'], result['errors'])
                applied = read_json(stage / 'venue-registry.json')
                self.assertEqual(read_rows(stage / 'pubs.csv'), [corrected])
                self.assertEqual(applied['pdf_postcode_corrections'], {key: correction})
                self.assertEqual(applied['venues'][identifier]['aliases'], [key, corrected_key])
                self.assertEqual(applied['venues'][identifier]['verified_pin'], registry['venues'][identifier]['verified_pin'])
                self.assertTrue(read_json(stage / 'directory-release.json')['locations'][identifier]['new_or_returning'])
                published_pdf = stage / pdf.name
                self.assertEqual(published_pdf.read_bytes(), pdf.read_bytes())
                self.assertEqual(validate_pdf_listings(published_pdf, [corrected], metadata, registry=applied), [])
                self.assertEqual(validate_pdf_listings(published_pdf, [corrected], metadata, registry=applied,
                                                       previous=([original], registry), decisions=decisions), [])
                altered = dict(corrected, notes='Altered after the review')
                self.assertTrue(validate_pdf_listings(published_pdf, [altered], metadata, registry=applied))
                published_pdf.write_bytes(b'different fixture release')
                self.assertIn('postcode correction evidence',
                              validate_pdf_listings(published_pdf, [corrected], metadata, registry=applied)[0])

            again, replay, report = reconcile([source], applied, decisions, [corrected], pdf_sha256=digest)
            self.assertFalse(report['errors'])
            self.assertEqual(again, [corrected])
            self.assertEqual(replay, applied)
            future, future_registry, report = reconcile([source], applied, decisions, [corrected], pdf_sha256='b' * 64)
            self.assertFalse(report['errors'])
            self.assertEqual(future, [corrected])
            self.assertNotIn('pdf_postcode_corrections', future_registry)
            self.assertEqual(future_registry['pdf_postcode_correction_history'], {key: correction})
            self.assertIn(key, report['pdf_identity_holds'])
            self.assertEqual(future_registry['venues'][identifier]['aliases'], [key, corrected_key])
            held_bundle = build_bundle(future, metadata, coordinates, build_ledger(future, future_registry),
                                       registry=future_registry)
            self.assertEqual(held_bundle, read_json(stage / 'directory-release.json'))

    def test_held_postcode_highlight_requires_unique_current_source_and_reviewed_id(self):
        source, other = listing(), listing(name='Separate Inn', postcode='BS1 1AB')
        key, other_key = venue_key(source), venue_key(other)
        identifier, other_id = permanent_id(key), permanent_id(other_key)
        digest = 'a' * 64
        correction = review(pdf_sha256=digest, venue_id=identifier, observation=source,
                            postcode=other['postcode'], address='Example Street, Bristol BS1 1AB',
                            reviewed_by='Example owner', review_url='https://example.test/review')
        decisions = {'pdf_postcode_corrections': {key: correction}}
        original = registry_for(source, other)
        before, applied, report = reconcile([source, other], original, decisions, pdf_sha256=digest)
        self.assertFalse(report['errors'])
        current = dict(source, last='2026 Q4')
        rows, registry, report = reconcile([current, other], applied, decisions, before, pdf_sha256='b' * 64)
        self.assertFalse(report['errors'])
        self.assertEqual(rows, before)
        hold = registry['pdf_identity_holds'][key]
        self.assertEqual(hold['observations'], {key: [current]})
        coordinates = {other['postcode']: {'lat': 51.45, 'lng': -2.59}}

        def highlighted(state, source_keys):
            bundle = build_bundle(rows, {'new_or_returning': source_keys}, coordinates, build_ledger(rows, state),
                                  registry=state)
            return {venue for venue, location in bundle['locations'].items() if location.get('new_or_returning')}

        self.assertEqual(highlighted(registry, [key]), {identifier})
        self.assertEqual(highlighted(registry, []), set())
        self.assertEqual(highlighted(registry, [other_key]), {other_id})

        reviewer = hold['candidates'][identifier]
        unrelated = dict(reviewer, listing=other)
        for label, altered_hold in (
                ('multiple source keys', dict(hold, observations={key: [current], other_key: [other]})),
                ('repeated source row', dict(hold, observations={key: [current, current]})),
                ('wrong source row', dict(hold, observations={key: [other]})),
                ('multiple candidates', dict(hold, candidates={identifier: reviewer, other_id: unrelated})),
                ('unrelated candidate', dict(hold, candidates={other_id: unrelated})),
                ('withheld candidate', dict(hold, candidates={identifier: dict(reviewer, published=False)})),
        ):
            with self.subTest(label=label):
                altered = dict(registry, pdf_identity_holds={key: altered_hold})
                self.assertEqual(highlighted(altered, [key]), set())
        self.assertEqual(highlighted(dict(registry, pdf_postcode_correction_history={}), [key]), set())
        wrong_id = dict(registry, pdf_postcode_correction_history={key: dict(correction, venue_id=other_id)})
        self.assertEqual(highlighted(wrong_id, [key]), set())
        wrong_target = dict(registry, pdf_postcode_correction_history={key: dict(
            correction, postcode='BS1 1AD', address='Example Street, Bristol BS1 1AD')})
        self.assertEqual(highlighted(wrong_target, [key]), set())

    def test_reviewed_postcode_correction_rejects_stale_or_conflicting_evidence(self):
        source = listing()
        key = venue_key(source)
        identifier = permanent_id(key)
        digest = 'a' * 64
        registry = registry_for(source)
        correction = review(pdf_sha256=digest, venue_id=identifier, observation=source,
                            postcode='BS1 1AB', address='Example Street, Bristol BS1 1AB',
                            reviewed_by='Example owner', review_url='https://example.test/review')
        competing = dict(source, postcode='BS1 1AB')
        for observations, existing, decision in (
            ([source, source], registry, correction),
            ([dict(source, notes='New observation')], registry, correction),
            ([source, competing], registry, correction),
            ([source], registry_for(source, competing), correction),
            ([source], registry, dict(correction, venue_id='different-id')),
            ([source], registry, dict(correction, review_url='http://example.test/review')),
            ([source], registry, dict(correction, postcode='not a postcode')),
        ):
            with self.subTest(observations=observations, decision=decision):
                before = copy.deepcopy(existing)
                _, _, report = reconcile(observations, existing, {'pdf_postcode_corrections': {key: decision}},
                                         pdf_sha256=digest)
                self.assertTrue(report['errors'])
                self.assertEqual(existing, before)

    def test_historical_corrections_cannot_overwrite_source_and_remain_searchable(self):
        source = listing(notes='PDF notes')
        registry = registry_for(source)
        key = venue_key(source)
        identifier = permanent_id(key)
        correction = review(expected=source, changes={
            'pub_name': 'Alternate Inn', 'postcode': 'BS1 1AB', 'notes': 'External trading note'})
        registry['venues'][identifier]['listing_reviews'] = [
            dict(kind='correction', original_key=key, original=source, decision=correction)]
        decisions = {'listing_corrections': {key: correction}}

        rows, updated, report = reconcile([source], registry, decisions)

        self.assertEqual(report['errors'], [])
        self.assertEqual(rows, [dict(source, venue_id=identifier)])
        self.assertEqual(updated['venues'][identifier]['listing_reviews'],
                         registry['venues'][identifier]['listing_reviews'])
        record = build_ledger(rows, updated)['records'][key]
        self.assertEqual(record['alternate_name'], 'Alternate Inn')
        self.assertEqual(record['postcode'], source['postcode'])

    def test_exclusion_is_preserved_as_history_and_cannot_remove_current_pdf_listing(self):
        source = listing()
        key = venue_key(source)
        identifier = permanent_id(key)
        registry = registry_for(source)
        old_exclusion = review(expected=source)
        registry['venues'][identifier]['listing_exclusions'] = [old_exclusion]
        decisions = {'listing_exclusions': {key: old_exclusion}}
        updated_source = dict(source, pg='Guest', last='2026 Q4')

        rows, updated, report = reconcile([updated_source], registry, decisions)

        self.assertEqual(report['errors'], [])
        self.assertEqual(rows, [dict(updated_source, venue_id=identifier)])
        self.assertEqual(updated['venues'][identifier]['listing_exclusions'], [old_exclusion])
        self.assertEqual(updated['venues'][identifier]['verified_pin'],
                         registry['venues'][identifier]['verified_pin'])

    def test_reference_postcode_retains_the_pin_and_updates_neither_source_field_nor_history(self):
        previous = listing(postcode='BS1 1AB')
        source = listing(postcode='BS1 1AA')
        registry = registry_for(previous)
        identifier = permanent_id(venue_key(previous))
        decision = review(previous_key=venue_key(previous), reference_postcode=previous['postcode'],
                          use_reference_for_directions=True)
        decisions = {'identity_aliases': {venue_key(source): decision}}

        rows, updated, report = reconcile([source], registry, decisions)
        self.assertEqual(report['errors'], [])
        self.assertEqual(rows, [dict(source, venue_id=identifier)])
        entry = updated['venues'][identifier]
        self.assertEqual(entry['verified_pin']['lat'], registry['venues'][identifier]['verified_pin']['lat'])
        self.assertEqual(entry['verified_pin']['metadata_issue']['reference'], previous['postcode'])
        self.assertTrue(entry['verified_pin']['metadata_issue']['use_reference_for_directions'])
        again, repeated, report = reconcile([source], updated, decisions)
        self.assertEqual(report['errors'], [])
        self.assertEqual(again, rows)
        self.assertEqual(repeated, updated)
