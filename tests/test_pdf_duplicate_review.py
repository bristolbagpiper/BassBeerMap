import copy
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from directory_release import (read_json, read_rows, reconcile, sorted_observations,
                               validate_pdf_listings, venue_key, write_json, write_release, write_rows)
from ingest_directory import stage_import
from location_review import notification_items, pending_pdf_duplicates, pending_pdf_identities, pending_pdf_postcodes
from notify_location_review import notify
from test_directory_release import registry_for, row


ENV = {'SMTP_HOST': 'smtp.example.test', 'SMTP_USERNAME': 'map@example.test',
       'SMTP_PASSWORD': 'fake', 'ALERT_TO': 'owner@example.test'}


class DuplicateImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stage = self.root / 'staged'
        self.candidate = self.root / 'candidate.csv'
        self.previous = [row(f'Existing Inn {i}') for i in range(30)]
        self.registry = registry_for(self.previous)
        self.metadata = {'new_or_returning': []}
        self.postcodes = {'BS1 1AA': {'lat': 51.45, 'lng': -2.59}}
        write_release(self.root, self.previous, self.registry, self.metadata, self.postcodes)
        self.known, self.other, self.agreed = self.previous[:3]
        self.new = row('New Inn')
        self.known_conflict = [dict(self.known, pg='Guest'), dict(self.known, last='2026 Q4')]
        self.new_conflict = [self.new, dict(self.new, dispense='G')]
        self.source_rows = [*self.known_conflict, *self.new_conflict, dict(self.other, notes='Updated'),
                            self.agreed, self.agreed, *self.previous[3:]]

    def staged_import(self, root=None, staging=None):
        write_rows(self.candidate, self.source_rows)
        return stage_import(self.candidate, root or self.root, staging or self.stage, check_sources=False)

    def test_hold_known_withhold_new_and_publish_unrelated_changes_then_apply_review(self):
        result = self.staged_import()
        self.assertTrue(result['valid'], result['errors'])
        self.assertEqual(result['summary']['pdf_duplicates'], {'retained': 1, 'withheld': 1, 'agreed': 1})
        staged = read_rows(self.stage / 'pubs.csv')
        self.assertEqual(len(staged), len(self.previous))
        self.assertIn(self.known, staged)
        self.assertIn(dict(self.other, notes='Updated'), staged)
        registry = read_json(self.stage / 'venue-registry.json')
        self.assertEqual(registry['venues'][self.known['venue_id']]['verified_pin'],
                         self.registry['venues'][self.known['venue_id']]['verified_pin'])
        self.assertEqual(set(pending_pdf_duplicates(registry)), {venue_key(self.known), venue_key(self.new)})
        self.assertEqual(len(registry['pdf_duplicates'][venue_key(self.agreed)]['observations']), 2)

        applied = {'pdf_duplicate_reviews': {}}
        for listing in (self.known, self.new):
            key = venue_key(listing)
            applied['pdf_duplicate_reviews'][key] = dict(observations=registry['pdf_duplicates'][key]['observations'],
                                                         publish_observation=2, reviewed_by='Map owner',
                                                         reason='Checked the observations', checked_at=date.today().isoformat(),
                                                         source_url='https://example.test/edition.pdf')
        next_stage = self.root / 'resolved'
        write_json(self.stage / 'ingestion-decisions.json', applied)
        result = self.staged_import(self.stage, next_stage)
        self.assertTrue(result['valid'], result['errors'])
        resolved = read_json(next_stage / 'venue-registry.json')
        self.assertFalse(pending_pdf_duplicates(resolved))
        self.assertEqual(result['summary']['pdf_duplicates'], {'approved': 2, 'agreed': 1})
        self.assertIn(dict(self.known, last='2026 Q4'), read_rows(next_stage / 'pubs.csv'))
        self.assertEqual(resolved['venues'][self.known['venue_id']]['verified_pin'],
                         self.registry['venues'][self.known['venue_id']]['verified_pin'])
        self.assertEqual(len(read_rows(next_stage / 'pubs.csv')), len(staged) + 1)

        # A later change to the reviewed source pair requires a fresh decision.
        self.source_rows[0] = dict(self.source_rows[0], notes='Changed evidence')
        rows, updated, report = reconcile(self.source_rows, resolved, applied, read_rows(next_stage / 'pubs.csv'))
        self.assertFalse(report['errors'])
        self.assertIn(dict(self.known, last='2026 Q4'), rows)
        self.assertEqual(set(pending_pdf_duplicates(updated)), {venue_key(self.known)})

    def test_pdf_gate_rechecks_every_observation_and_unrelated_row(self):
        result = self.staged_import()
        self.assertTrue(result['valid'], result['errors'])
        rows = read_rows(self.stage / 'pubs.csv')
        registry = read_json(self.stage / 'venue-registry.json')
        previous = (self.previous, self.registry)
        with patch('convert_pdf_to_csv.PdfReader'), patch('convert_pdf_to_csv.parse_pdf_rows', return_value=self.source_rows):
            self.assertEqual(validate_pdf_listings('source.pdf', rows, self.metadata, registry=registry), [])
            self.assertEqual(validate_pdf_listings('source.pdf', rows, self.metadata, registry=registry,
                                                   previous=previous, decisions={}), [])
            damaged = copy.deepcopy(registry)
            damaged['pdf_duplicates'][venue_key(self.known)]['observations'].pop()
            self.assertIn('duplicate evidence', validate_pdf_listings('source.pdf', rows, self.metadata, registry=damaged)[0])
            altered = [dict(item, notes='Extra') if item['venue_id'] == self.other['venue_id'] else item for item in rows]
            self.assertIn('added or altered', validate_pdf_listings('source.pdf', altered, self.metadata, registry=registry)[0])
            self.assertTrue(validate_pdf_listings('source.pdf', rows[1:], self.metadata, registry=registry))

    def test_unrelated_missing_coordinate_still_rejects_the_candidate(self):
        self.source_rows.append(dict(row('Missing Centre', 'BA1 1AA'), place_name='Bath'))
        with patch('ingest_directory.postcode_coordinates', return_value=self.postcodes):
            result = self.staged_import()
        self.assertFalse(result['valid'])
        self.assertIn('no usable postcode location', ' '.join(result['errors']))
        self.assertFalse((self.stage / 'directory-release.json').exists())
        self.assertEqual(read_rows(self.root / 'pubs.csv'), self.previous)
        reconciliation = read_json(self.stage / 'reconciliation-report.json')
        self.assertEqual(reconciliation['pdf_duplicates'][venue_key(self.new)]['disposition'], 'withheld')

    def test_real_vine_approval_uses_the_published_id_and_both_source_rows(self):
        repo = Path(__file__).resolve().parents[1]
        decisions = read_json(repo / 'ingestion-decisions.json')
        key = 'vine inn|newcastle-u-l: silverdale|st5 6lx'
        approval = decisions['pdf_duplicate_reviews'][key]
        observations = approval['observations']
        self.assertEqual([(r['pg'], r['last'], r['dispense']) for r in observations],
                         [('Guest', '2026 Q2', 'H'), ('Perm', '2026 Q4', 'H')])
        published = dict(observations[0])
        companion = dict(published, place_name='Silverdale', pg='Perm', last='2026 Q1')
        unrelated = row('Unrelated Inn')
        baseline = [published, companion, unrelated]
        registry = registry_for(baseline)
        identifier = approval['venue_id']
        self.assertEqual(published['venue_id'], identifier)
        pin = registry['venues'][identifier]['verified_pin']
        source = [unrelated, *reversed(observations)]
        expected = [dict(observations[1], venue_id=identifier), unrelated]

        for scenario in ('initial', 'already resolved'):
            with self.subTest(baseline=scenario):
                rows, updated, report = reconcile(source, registry, decisions, baseline)
                self.assertFalse(report['errors'])
                self.assertCountEqual(rows, expected)
                self.assertEqual(updated['venues'][identifier]['verified_pin'], pin)
                self.assertEqual(report['pdf_duplicates'][key], {
                    'observations': observations, 'disposition': 'approved',
                    'approval': approval, 'venue_id': identifier,
                })
                self.assertFalse(pending_pdf_duplicates(updated))
                baseline, registry = rows, updated

        for future, expected in (([dict(observations[0], notes='New evidence'), observations[1]],
                                  dict(observations[1], venue_id=identifier)),
                                 ([observations[0]], dict(observations[0], venue_id=identifier)),
                                 ([], None)):
            with self.subTest(source_count=len(future)):
                rows, registry, report = reconcile([unrelated, *future], registry, decisions, baseline)
                self.assertFalse(report['errors'])
                self.assertCountEqual(rows, [unrelated, expected] if expected else [unrelated])
                if len(future) == 2:
                    self.assertEqual(report['pdf_duplicates'][key]['disposition'], 'retained')
                else:
                    self.assertNotIn(key, report['pdf_duplicates'])
                self.assertEqual(registry['venues'][identifier]['verified_pin'], pin)
                baseline = rows


class DuplicateMailTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name) / 'receipts.json'
        self.smtp = MagicMock()
        self.server = self.smtp.return_value.__enter__.return_value
        self.server.send_message.return_value = {}

    def report(self, name, *, known=False):
        first = row(name)
        review = {'observations': sorted_observations([first, dict(first, pg='Guest')]),
                  'disposition': 'retained' if known else 'withheld'}
        if known:
            review['published'] = first
        return {venue_key(first): review}

    def notify(self, reviews, **kwargs):
        return notify({'pdf_duplicate_reviews': reviews}, self.state, smtp_factory=self.smtp, environ=ENV, **kwargs)

    def test_one_actionable_email_per_conflict_and_no_resend_after_reorder_or_resolution(self):
        knew = self.report('Known Inn', known=True)
        new = self.report('New Inn')
        reviews = {**knew, **new}
        self.assertTrue(self.notify(reviews))
        messages = [call.args[0].get_content() for call in self.server.send_message.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertEqual(sum('keep the last published listing' in body for body in messages), 1)
        self.assertEqual(sum('keep this venue off the map' in body for body in messages), 1)
        for body in messages:
            self.assertIn('"pg": "Perm"', body)
            self.assertIn('"pg": "Guest"', body)
            self.assertIn('publish_observation', body)
            self.assertIn('https://github.com/bristolbagpiper/BassBeerMap/blob/main/ingestion-decisions.json', body)
            self.assertIn('allow_reindex', body)
        for review in reviews.values():
            review['observations'].reverse()
            review['observations'].append(review['observations'][0])
            review['observations'] = [dict(row, area='Shared new area label') for row in review['observations']]
        self.assertFalse(self.notify(reviews))
        self.assertFalse(self.notify({}))
        self.assertFalse(self.notify(reviews))
        next(iter(knew.values()))['observations'][1] = dict(next(iter(knew.values()))['observations'][1], notes='New conflict')
        self.assertTrue(self.notify(reviews))
        self.assertEqual(self.server.send_message.call_count, 3)

    def test_uncertain_receipt_prevents_resend_and_other_conflict_can_proceed(self):
        a, b = self.report('Uncertain Inn'), self.report('Other Inn')
        key = next(iter(notification_items({'pdf_duplicate_reviews': a})))

        def uncertain(message):
            self.assertEqual(read_json(self.state)['pending'][key]['status'], 'reserved')
            raise TimeoutError('Mock SMTP timed out during submission')

        self.server.send_message.side_effect = uncertain
        with self.assertRaisesRegex(RuntimeError, 'uncertain'):
            self.notify(a)
        self.assertFalse(self.notify(a))
        self.server.send_message.side_effect = None
        self.assertTrue(self.notify({**a, **b}))
        self.assertFalse(self.notify({}, resolution='confirm_sent'))
        self.assertFalse(self.notify(a))
        self.assertEqual(self.server.send_message.call_count, 2)

    def test_pre_send_failure_can_retry_and_publication_mail_stays_separate(self):
        reviews = self.report('New Inn')
        self.server.login.side_effect = OSError('Mock login failed')
        with self.assertRaises(OSError):
            self.notify(reviews)
        self.assertEqual(read_json(self.state)['pending'], {})
        self.server.send_message.assert_not_called()
        self.server.login.side_effect = None
        publication = {'edition': 'December fixture', 'commit': 'a' * 40,
                       'published_on': '2026-12-03', 'publication': {'pdf_changed': True}}
        self.assertTrue(self.notify(reviews, publication=publication))
        messages = [call.args[0] for call in self.server.send_message.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertIn('published', messages[0]['Subject'])
        self.assertNotIn('New Inn', messages[0].get_content())
        self.assertIn('New Inn', messages[1].get_content())
        self.assertFalse(self.notify(reviews, publication=publication))

    def test_held_postcode_preserves_published_pin_and_uses_a_distinct_review_receipt(self):
        old = row('Postcode Review Inn')
        source = dict(old, postcode='BS1 1AB')
        baseline = [old]
        registry = registry_for(baseline)
        prior = registry['venues'][old['venue_id']]
        reference_postcode = 'BS1 1AD'
        reference_url = 'https://example.test/postcode-review-inn'
        prior['verified_pin']['evidence'][0].update(reference_postcode=reference_postcode, url=reference_url)
        prior['verified_pin']['metadata_issue'] = {
            'field': 'postcode', 'listed': old['postcode'], 'reference': reference_postcode, 'source_url': reference_url,
        }
        key = venue_key(source)
        decisions = {'pdf_postcode_holds': {key: {
            'observation': source, 'previous_key': venue_key(old), 'reference_postcode': reference_postcode,
            'reference_source_url': reference_url, 'source_url': 'https://example.test/edition.pdf',
            'checked_at': date.today().isoformat(), 'reviewed_by': 'Map owner',
            'reason': 'Hold the incoming postcode until the premises address is independently confirmed.',
        }}}
        rows, updated, report = reconcile([source], registry, decisions, baseline)
        self.assertFalse(report['errors'])
        self.assertEqual(rows, [old])
        self.assertEqual(updated['venues'][old['venue_id']], prior)
        self.assertNotIn(key, prior['aliases'])
        review = {'pdf_postcode_reviews': pending_pdf_postcodes(updated)}
        self.assertTrue(notify(review, self.state, smtp_factory=self.smtp, environ=ENV))
        message = self.server.send_message.call_args.args[0].get_content()
        for postcode in (old['postcode'], source['postcode'], reference_postcode):
            self.assertIn(postcode, message)
        self.assertIn('#review-a-held-pdf-postcode', message)
        self.assertFalse(notify(review, self.state, smtp_factory=self.smtp, environ=ENV))
        bad = dict(source, last='2027 Q1')
        for entries in ([bad], [source, old]):
            rows, _, report = reconcile(entries, registry, decisions, baseline)
            self.assertFalse(report['errors'])
            self.assertTrue(report['pdf_identity_holds'])
            self.assertEqual(rows, [old])
        _, blind, _ = reconcile([source], registry, {}, baseline)
        blind_review = {'pdf_identity_reviews': pending_pdf_identities(blind)}
        self.assertEqual(set(notification_items(blind_review)), set(notification_items(review)))
        self.assertFalse(notify(blind_review, self.state, smtp_factory=self.smtp, environ=ENV))

    def test_identity_dispute_deduplicates_when_only_the_sighting_changes(self):
        old = row('Albion Inn')
        before = registry_for([old])
        source = dict(old, postcode='BS1 1AH')
        for raw, expected in ((source, True), (dict(source, last='2026 Q4'), False),
                              (dict(source, postcode='BS1 1AJ'), True)):
            rows, updated, report = reconcile([raw], before, {}, [old])
            self.assertFalse(report['errors'])
            self.assertEqual(rows, [old])
            queue = {'pdf_identity_reviews': pending_pdf_identities(updated)}
            self.assertEqual(notify(queue, self.state, smtp_factory=self.smtp, environ=ENV), expected)
        self.assertEqual(self.server.send_message.call_count, 2)


if __name__ == '__main__':
    unittest.main()
