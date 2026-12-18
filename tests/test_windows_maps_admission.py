"""Issue admission through the ordinary Windows Maps consumer."""

from contextlib import redirect_stdout
from datetime import timedelta
from functools import partial
from io import StringIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from bass_maps_cases import (AMBIGUOUS, IDENTITY, PIN, TEMPORARY, TRADING, TRIAGE_ONLY, encode, load_strict,
                             project, project_live, sha256)
from bass_maps_recheck import REQUESTS
import hermes_bass_maps_cases as consumer
from tests.rehearse_windows_maps_admission import OfflineActions, rehearsal
from tests.test_bass_maps_cases import NOW, ROOT, build_projection, public_at
import windows_maps


PLACE = 'https://www.google.com/maps/place/Example/@51.5,-0.1,20z/data=!1s0x23:0x489!8m2!3d51.5!4d-0.1'
LOSSY = 'https://www.google.com/maps/place/Example/unsupported'


class WindowsAdmissionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = public_at()
        entries = cls.public[2]['venues']
        cls.ids = sorted(row['venue_id'] for row in cls.public[1]['rows']
                         if row['venue_id'] not in cls.public[1]['trading_notices']
                         and not any(entries[row['venue_id']].get(key) for key in
                                     ('location_approvals', 'identity_reviews', 'google_identity_review',
                                      'google_marker_review')))[:7]

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.audit = root / 'audit'
        self.state = root / 'consumer'
        self.state.mkdir()
        self.folder = self.audit / 'snapshot-0'
        self.folder.mkdir(parents=True)
        (root / 'bass-google-audit-install.json').write_bytes(
            b'{"schema_version":1,"mode":"bass-google-browser-audit"}')
        self.config = dict(audit_state=self.audit, state_dir=self.state, home=root, app_id=1,
                           key_file=root / 'unused', packages=None, repo=root)
        self.remote = OfflineActions(self.public, NOW)
        self.lookup = partial(project_live, lookup=lambda: self.public)

    def make_audit(self, sequence=1, *, url=PLACE):
        search, named, lossy, mixed, triage, pin, trade = self.ids
        now = NOW + timedelta(days=sequence - 1)
        current, observations, status = build_projection(self.public, now=now, trading_status='CLOSED_TEMPORARILY', ids=[
            (search, 'ambiguous'), (named, 'ambiguous', PLACE), (lossy, 'ambiguous', LOSSY),
            (mixed, 'ambiguous'), (mixed, 'identity_conflict', url),
            (triage, 'identity_conflict', LOSSY), (pin, 'pin_conflict'), (trade, 'trading_conflict'),
        ])
        current.update(audit_id=f'{sequence:032x}', browser_execution_id=f'{100 + sequence:032x}', slot=0)
        status['run_id'] = current['browser_execution_id']
        for name, value, field in (('observations.json', observations, 'observations_sha256'),
                                   ('hermes-google-status.json', status, 'status_sha256')):
            raw = encode(value).encode('ascii')
            (self.folder / name).write_bytes(raw)
            current[field] = sha256(raw)
        (self.audit / 'current.json').write_bytes(encode(current).encode('ascii'))
        self.remote.now = now
        return current, status, project(current, observations, status, self.public)

    def tick(self):
        # Use the real Windows wrapper, scheduled function, consume, snapshot
        # and intake. Inject offline public readback and Actions at its seam.
        consume = consumer.consume

        def offline(audit, state, get_actions, **options):
            return consume(audit, state, lambda: self.remote, now=self.remote.now, lookup=self.lookup, **options)

        with patch.object(consumer, 'consume', side_effect=offline), patch.object(
            consumer, 'check_key_path', side_effect=AssertionError('App authentication reached')
        ), patch.object(windows_maps, 'utc_now', return_value=self.remote.now):
            return windows_maps.consumer_run(self.config)

    def finish(self, ignored):
        ok, details = self.tick()
        self.assertTrue(ok, details)
        self.assertEqual(details['state'], 'pending')
        ok, details = self.tick()
        self.assertTrue(ok, details)
        self.assertEqual(details['state'], 'complete')
        self.assertEqual(details['audit_only_count'], ignored)
        return details

    def audit_bytes(self):
        return {path: path.read_bytes() for path in self.audit.rglob('*.json') if path.name != REQUESTS}

    def receipt_record(self, payload):
        return self.state / f'receipt-{consumer.digest(payload)}.json'

    def test_fresh_repeat_next_audit_and_material_change(self):
        current, status, raw = self.make_audit()
        source = self.audit_bytes()
        with redirect_stdout(StringIO()) as output:
            consumer.inspect(self.audit, lookup=partial(self.lookup, now=NOW))
        inspected = load_strict(output.getvalue())
        self.assertEqual(inspected['cases'], raw)
        self.assertEqual(inspected['findings'], len(status['findings']))
        self.assertEqual(inspected['audit_only'],
                         dict(count=3, venue_ids=self.ids[:3], reason='ambiguous_only'))
        self.assertEqual(inspected['admitted_cases'], 4)
        self.assertEqual([row[3] for row in raw],
                         [AMBIGUOUS] * 3 + [IDENTITY | AMBIGUOUS, IDENTITY | TRIAGE_ONLY, PIN, TRADING | TEMPORARY])
        self.assertEqual([row[4][0][2] for row in raw[:3]], ['search', PLACE, 'unavailable'])
        self.finish(3)
        payload, = self.remote.payloads
        self.assertEqual(payload['cases'], raw[3:])
        record_path = self.receipt_record(payload)
        saved = record_path.read_bytes()
        attempt = load_strict(saved)['attempts'][-1]
        receipt = consumer.verify_receipt(attempt['receipt'], payload, attempt['run_id'], attempt['correlation'])
        self.assertEqual({row['venue_id'] for row in receipt['cases']}, set(self.ids[3:]))
        self.assertTrue(all(row['disposition'] == 'created' for row in receipt['cases']))
        self.assertEqual(len(self.remote.api.issues), 4)
        self.assertEqual(self.audit_bytes(), source)
        if (queue := self.audit / REQUESTS).exists():
            self.assertTrue({row['venue'] for row in load_strict(queue.read_bytes())} <= set(self.ids[3:]))

        writes = self.remote.api.writes[:]
        self.assertEqual(self.tick()[1]['state'], 'complete')
        self.assertEqual(self.remote.payloads, [payload])
        self.assertEqual(record_path.read_bytes(), saved)
        self.assertEqual(self.remote.api.writes, writes)
        self.make_audit(2)
        self.finish(3)
        self.assertEqual(len(self.remote.payloads), 2)
        self.assertEqual(self.remote.api.writes, writes)

        self.make_audit(3, url=PLACE.replace('Example', 'Another').replace('0x489', '0x490'))
        self.finish(3)
        self.assertNotEqual(self.remote.payloads[-1]['cases'][0][2], payload['cases'][0][2])
        self.assertGreater(len(self.remote.api.writes), len(writes))
        self.assertEqual(len(self.remote.api.issues), 4)
        self.assertEqual(record_path.read_bytes(), saved)
        replay = rehearsal(next(consumer.payloads(current, status, raw)), self.public, None)
        self.assertEqual((replay['input_cases'], replay['output_cases'], replay['ignored']), (7, 4, 3))
        self.assertEqual(replay['initial']['accepted_cases_by_type'], {'named-listing': 3, 'trading-observation': 1})

    def test_completed_legacy_receipt_reused_without_new_writes(self):
        self.make_audit()
        for _ in range(2):
            result = consumer.consume(self.audit, self.state, lambda: self.remote, now=NOW, lookup=self.lookup)
        self.assertEqual(result['state'], 'complete')
        legacy, = self.remote.payloads
        files = {p: p.read_bytes() for p in (*self.state.glob('*.json'), *self.audit.glob('*.json'))}
        writes = self.remote.api.writes[:]
        self.assertEqual(self.tick()[1]['state'], 'complete')
        self.assertEqual(self.remote.payloads, [legacy])
        self.assertEqual({p: p.read_bytes() for p in files}, files)
        self.assertEqual(self.remote.api.writes, writes)
        self.make_audit(2)
        self.finish(3)
        self.assertEqual(self.remote.payloads[-1]['cases'][0][0], self.ids[3])
        self.assertEqual(self.remote.api.writes, writes)

    def test_split_history_completes_inflight_and_admits_remaining_parts(self):
        current, status, raw = self.make_audit()
        with patch('bass_maps_cases.CASE_LIMIT', 2):
            first, inflight, third, fourth = consumer.payloads(current, status, raw)
            for part, complete in ((first, True), (inflight, False)):
                correlation = f'{part["part"]:032x}'
                number = self.remote.dispatch(part, correlation)
                attempt = dict(run_id=number, correlation=correlation, started=NOW.isoformat())
                if complete:
                    attempt['receipt'] = self.remote.artifact(number)
                self.receipt_record(part).write_bytes(encode(dict(
                    payload=part, attempts=[attempt], state='complete' if complete else 'pending')).encode('ascii'))
            original = self.receipt_record(first).read_bytes()
            self.finish(3)
            self.assertEqual(self.remote.payloads, [first, inflight, third, fourth])
            self.assertEqual(self.receipt_record(first).read_bytes(), original)
            self.assertEqual(load_strict(self.receipt_record(inflight).read_bytes())['state'], 'complete')
            self.assertEqual(self.tick()[1]['state'], 'complete')
            self.assertEqual(len(self.remote.payloads), 4)

    def test_stalled_legacy_part_replaced_with_filtered_rows(self):
        current, status, raw = self.make_audit()
        original, = consumer.payloads(current, status, raw)
        start = NOW - 2 * consumer.STALLED
        path = self.receipt_record(original)
        path.write_bytes(encode(dict(payload=original, state='pending', attempts=[
            dict(correlation='a' * 32, started=start.isoformat(), run_id=1)])).encode('ascii'))
        run = dict(id=1, path=f'.github/workflows/{consumer.WORKFLOW}', head_branch='main', event='workflow_dispatch',
                   run_attempt=1, display_title=consumer.RUN_NAME + 'a' * 32,
                   repository={'full_name': consumer.REPO}, actor=dict(id=consumer.APP_ACTOR,
                   login=consumer.APP_LOGIN, type='Bot'), status='in_progress', conclusion=None)
        real_run = self.remote.run
        with patch.object(self.remote, 'run', side_effect=lambda number: run if number == 1 else real_run(number)):
            self.finish(3)
        self.assertEqual(load_strict(path.read_bytes())['state'], 'superseded')
        replacement, = self.remote.payloads
        self.assertEqual(replacement, dict(original, cases=raw[3:]))

    def test_legacy_material_part_keeps_its_receipt_when_later_part_is_all_ambiguity(self):
        current, status, raw = self.make_audit()
        # Two material rows precede the only ambiguous row in this projection.
        venue, binding = raw[-1][:2]
        evidence = consumer.digest([binding, [[AMBIGUOUS, None]]])
        rows = [*raw[3:5], [venue, binding, evidence, AMBIGUOUS, raw[0][4]]]
        lookup = lambda *args, **kwargs: (current, status, rows)
        with patch('bass_maps_cases.CASE_LIMIT', 2):
            first, _ = consumer.payloads(current, status, rows)
            correlation = 'a' * 32
            number = self.remote.dispatch(first, correlation)
            attempt = dict(run_id=number, correlation=correlation, started=NOW.isoformat(),
                           receipt=self.remote.artifact(number))
            record = encode(dict(payload=first, attempts=[attempt], state='complete')).encode('ascii')
            path = self.receipt_record(first)
            path.write_bytes(record)
            result = consumer.consume(self.audit, self.state, lambda: self.remote, now=NOW, lookup=lookup,
                                      discrepancies_only=True)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(self.remote.payloads, [first])
        self.assertEqual(path.read_bytes(), record)

    def test_empty_part_census_and_malformed_ambiguity_blocks(self):
        current, status, raw = self.make_audit()
        get_actions = Mock(return_value=self.remote)

        def consume(rows):
            return consumer.consume(self.audit, self.state, get_actions, now=NOW,
                                    lookup=lambda *args, **kwargs: (current, status, rows), discrepancies_only=True)

        for bad in ([[*raw[0][:4], [[IDENTITY, '2026-12-09', 'unavailable']]]],
                    [[*raw[0][:4], None]], [raw[0], raw[0]]):
            result = consume(bad)
            self.assertEqual((result['state'], result['snapshot_error']), ('blocked', 'invalid_audit_case'))
        (self.folder / 'observations.json').write_bytes(b'{}')
        ok, details = self.tick()
        self.assertFalse(ok, details)
        self.assertEqual(details['reason'], 'snapshot_digest_mismatch')
        get_actions.assert_not_called()
        self.assertEqual(list(self.state.glob('*.json')), [])
        self.assertFalse((self.audit / REQUESTS).exists())
        self.assertEqual(self.remote.api.writes, [])
        self.assertEqual(self.remote.payloads, [])

        # Seed a pre-existing ambiguity case through the compatibility intake.
        legacy, = consumer.payloads(current, status, raw[:1])
        self.remote.dispatch(legacy, 'a' * 32)
        writes = self.remote.api.writes[:]
        consume(raw[:3])
        result = consume(raw[:3])
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(self.remote.payloads[-1]['cases'], [])
        self.assertEqual(self.remote.payloads[-1]['part'], 1)
        self.assertEqual([case['venue_id'] for case in result['unmatched_cases']], self.ids[:1])
        self.assertEqual(self.remote.api.writes, writes)
        self.assertFalse((self.audit / REQUESTS).exists())

    def test_normal_imports_from_exact_consumer_subset(self):
        with TemporaryDirectory() as temporary:
            app = Path(temporary)
            for filename in windows_maps.CONSUMER_FILES:
                (app / filename).write_bytes((ROOT / filename).read_bytes())
            (app / 'implementation.json').write_bytes(encode({'commit': '6eb94672793c331461203cbcef32796504f6505c'}).encode())
            self.assertEqual(len(list(app.iterdir())), 25)
            code = ('import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd())); '
                    'import hermes_bass_maps_cases, bass_maps_cases, bass_maps_recheck; '
                    'assert Path(hermes_bass_maps_cases.__file__).parent == Path.cwd()')
            result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', code], cwd=app,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
