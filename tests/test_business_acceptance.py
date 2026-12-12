"""Integrated offline scenarios for the BassBeerMap acceptance command."""

import copy
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from pypdf import PdfReader

from convert_pdf_to_csv import parse_pdf_rows, write_csv
from directory_release import read_json, read_rows
import directions_policy
from ingest_directory import stage_import
from notify_location_review import GitHubIssueStateStore
import pdf_source_selector
import pdf_upload_outcome as upload
from request_pages_release import ASSET_PATHS, DIRECTORY_PATHS
from send_trading_notice_email import deliver
from tests import test_bass_maps_owner as owner_fixtures
from tests.test_bass_maps_cases import run
from tests.test_pdf_upload_outcomes import ENV, LocalServices, NOVEMBER
from venue_owner_intent import receipt_key
from venue_owner_transport import public_assets_match
import windows_maps


ROOT = Path(__file__).resolve().parents[1]
ADDRESS = owner_fixtures.ADDRESS


class Directory(unittest.TestCase):
    def test_original_pdf_round_trip(self):
        pdf = ROOT / 'latest-bass-directory.pdf'
        source_bytes = pdf.read_bytes()
        checked_rows = read_rows(ROOT / 'pubs.csv')
        checked_bundle = read_json(ROOT / 'directory-release.json')
        checked_registry = read_json(ROOT / 'venue-registry.json')
        rows = parse_pdf_rows(PdfReader(BytesIO(source_bytes)), [])
        self.assertGreaterEqual(len(rows), len(checked_rows))
        self.assertGreater(len(checked_rows), 0)
        self.assertEqual(len({row['venue_id'] for row in checked_rows}), len(checked_rows))
        waveney = next(row for row in rows if row['pub_name'] == directions_policy.NAME)
        self.assertEqual(waveney['postcode'], directions_policy.DIRECTORY_POSTCODE)

        with TemporaryDirectory() as folder:
            candidate = Path(folder) / 'parsed.csv'
            staged = Path(folder) / 'release'
            write_csv(rows, candidate)
            outcome = stage_import(candidate, ROOT, staged, check_sources=False, source_pdf=pdf)
            self.assertTrue(outcome['valid'], outcome['errors'])
            self.assertEqual((staged / pdf.name).read_bytes(), source_bytes)
            self.assertEqual((staged / 'source-observations.csv').read_bytes(), candidate.read_bytes())
            self.assertEqual(read_rows(staged / 'pubs.csv'), checked_rows)
            bundle = read_json(staged / 'directory-release.json')
            self.assertEqual(bundle['locations'], checked_bundle['locations'])
            self.assertEqual(bundle.get('trading_notices'), checked_bundle.get('trading_notices'))
            registry = read_json(staged / 'venue-registry.json')
            venue = directions_policy.VENUE
            for field in ('reviewed_postal_address', 'verified_pin'):
                self.assertEqual(registry['venues'][venue][field], checked_registry['venues'][venue][field])
            self.assertEqual(bundle['locations'][venue]['directions_address']['postcode'], directions_policy.POSTCODE)

            # The production gate must reject a plausible-looking edit to a source row.
            write_csv([dict(rows[0], notes='Acceptance-only altered observation'), *rows[1:]], candidate)
            rejected = Path(folder) / 'rejected'
            outcome = stage_import(candidate, ROOT, rejected, check_sources=False, source_pdf=pdf)
            self.assertFalse(outcome['valid'])
            self.assertTrue(any('altered' in error for error in outcome['errors']), outcome['errors'])
            self.assertFalse((rejected / 'directory-release.json').exists())
        self.assertEqual(pdf.read_bytes(), source_bytes)


class Upload(unittest.TestCase):
    def test_deliberate_upload_poll_replay_and_rejection(self):
        baseline, submission = 'a' * 40, 'b' * 40
        service = LocalServices()
        service.assets = {name: (ROOT / name).read_bytes() for name in ASSET_PATHS}
        service.assets[upload.CANONICAL_PDF] = NOVEMBER
        assets = dict(service.assets, **{'directory-meta.json': b'{"directory_label":"Baseline edition"}',
                                        'location-review.json': b'{}'})
        store = GitHubIssueStateStore(ENV['GITHUB_REPOSITORY'], ENV['GH_TOKEN'], opener=service.open)

        def git(*args):
            if args[0] == 'rev-parse' and args[1] in ('HEAD', baseline):
                return baseline
            if args[0] == 'log':
                return ''
            self.fail(f'Unexpected Git read: {args[0]}')

        def blob(commit, name):
            self.assertIn(commit, (baseline, 'HEAD'))
            return assets[name]

        with TemporaryDirectory() as folder, patch.object(upload, 'git', git), patch.object(upload, '_git_bytes', blob):
            def attempt(kind, run_id, number=1, data=NOVEMBER):
                temp = Path(folder) / f'{run_id}-{number}'
                temp.mkdir()
                event = {'before': baseline, 'after': submission} if kind == 'push' else {}
                event_file = temp / 'event.json'
                event_file.write_text(json.dumps(event), encoding='ascii')
                env = dict(ENV, GITHUB_RUN_ID=str(run_id), GITHUB_EVENT_NAME=kind, GITHUB_RUN_ATTEMPT=str(number),
                           GITHUB_ACTOR='fixture-uploader', GITHUB_EVENT_PATH=str(event_file), GITHUB_WORKSPACE=folder,
                           GITHUB_OUTPUT=str(temp / 'output.txt'), RUNNER_TEMP=str(temp))

                def git_source(args, **kwargs):
                    if args[1:] == ['diff', '--name-status', '-z', '--no-renames', baseline, submission]:
                        return b'A\0Owner upload.pdf\0'
                    if args[1:] == ['show', f'{submission}:Owner upload.pdf']:
                        return data
                    self.fail('Unexpected source selector Git read')

                with patch.dict('os.environ', env), patch('pdf_source_selector.subprocess.check_output', git_source):
                    if data == NOVEMBER:
                        pdf_source_selector.main()
                    else:
                        with self.assertRaises(upload.SourceSelectionError):
                            pdf_source_selector.main()
                run = upload.ImportRun(environ=env)
                if kind == 'schedule':
                    path = temp / 'bass-directory-wordpress.pdf'
                    path.write_bytes(data)
                    run.compare(path, store)
                elif data == NOVEMBER:
                    path = temp / 'bass-directory-upload.pdf'
                    self.assertEqual(path.read_bytes(), data)
                    run.compare(path, store)
                result = upload.finalize(run, store, opener=service.open, smtp_factory=service.smtp)
                return result and result['status']

            self.assertIsNone(attempt('schedule', 100))
            for run_id in (101, 102):
                self.assertEqual(attempt('push', run_id), 'already_live')
                self.assertIsNone(attempt('push', run_id, 2))
            invalid = b'acceptance fixture without a PDF header'
            for number in (1, 2):
                self.assertEqual(attempt('push', 103, number, invalid), 'rejected')
            self.assertIsNone(attempt('schedule', 104))

        self.assertEqual(len(service.mail), 3)
        for run_id, wire in zip((101, 102, 103), service.mail, strict=True):
            message = BytesParser(policy=policy.default).parsebytes(wire)
            body = message.get_content()
            self.assertEqual(message['To'], ENV['ALERT_TO'])
            self.assertIn(f'push:{run_id}', body)
            self.assertIn('fixture-uploader', body)
            self.assertIn(upload.digest(invalid if run_id == 103 else NOVEMBER), body)
            self.assertIn('rejected' if run_id == 103 else 'already live', message['Subject'])
        self.assertFalse(store.load({})['pending'])


class OwnerJourney(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        owner_fixtures.MapsOwnerTests.setUpClass()

    def setUp(self):
        self.owner = owner_fixtures.MapsOwnerTests()
        self.owner.setUp()
        self.addCleanup(self.owner.doCleanups)

    def test_single_field_notice_reaches_transport_once(self):
        owner = self.owner
        owner.case()
        connection = MagicMock()
        smtp = connection.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        owner.work.send = lambda payload: deliver(payload, environ=ENV, smtp_factory=connection)

        tls_context = object()
        with patch('send_trading_notice_email.ssl.create_default_context', return_value=tls_context):
            self.assertEqual(owner.review(mail=True, notice_only=True), 'notice-accepted')
            self.assertEqual(owner.review(mail=True, notice_only=True), 'notice-already-accepted')
        state = owner.state()
        self.assertEqual(state['question']['field'], 'postal_directions')
        proposal = state['question']['proposal']
        self.assertEqual((proposal['action'], proposal['street'], proposal['postcode']),
                         ('maps-directions', ADDRESS['street'], ADDRESS['postcode']))
        self.assertEqual(proposal['cid'], state['google_primary']['panels'][0]['cid'])
        connection.assert_called_once_with(ENV['SMTP_HOST'], 587, timeout=25)
        smtp.starttls.assert_called_once_with(context=tls_context)
        smtp.login.assert_called_once_with(ENV['SMTP_USERNAME'], ENV['SMTP_PASSWORD'])
        smtp.send_message.assert_called_once()
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message['To'], ENV['ALERT_TO'])
        self.assertIn(owner.api.url(owner.number), message.get_content())
        self.assertIn(f'Show {ADDRESS["street"]}, {ADDRESS["postcode"]}', message.get_content())
        self.assertFalse(owner.published)

    def test_exact_assets_gate_closure_and_replay(self):
        owner = self.owner
        payload = owner.case(fields={'maps_link': 'owner_retained', 'maps_name': 'owner_retained',
                                     'maps_point': 'approved_saved_point'})
        owner.review()
        reply = owner.reply(f'Use directions address: {ADDRESS["address"]}')
        original = copy.deepcopy(reply)
        issue = owner.api.issues[owner.number]
        with patch('venue_owner_candidate.stage', return_value={'directions_address': ADDRESS}):
            self.assertEqual(owner.review(), 'promoted')
        candidate = 'c' * 40
        key = receipt_key(issue, reply)
        owner.work.record(owner.number, 'staged', key, 'Candidate staged', candidate)
        owner.work.effect_on_main = lambda commit, _tag, receipt: (commit, receipt) == (candidate, key)
        place = owner.work.bundle['locations'][owner.rams]
        address = dict(street=ADDRESS['street'], postcode=ADDRESS['postcode'], owner_reviewed=True)
        place['directions_address'] = address
        owner.work.registry['venues'][owner.rams]['reviewed_postal_address'] = dict(address, review_url=reply['html_url'])
        expected = {name: (ROOT / name).read_bytes() for name in DIRECTORY_PATHS}
        expected['directory-release.json'] = json.dumps(owner.work.bundle).encode('utf-8')
        served = dict(expected, **{'directory-release.json': (ROOT / 'directory-release.json').read_bytes()})

        def opener(request, timeout):
            self.assertEqual(urlsplit(request.full_url).hostname, 'bassbeermap.com')
            return BytesIO(served[urlsplit(request.full_url).path.lstrip('/')])

        owner.work.public = lambda: all(public_assets_match(expected, opener).values())
        self.assertEqual(owner.review(), 'awaiting-readback')
        self.assertEqual(issue['state'], 'open')
        self.assertFalse(owner.visits)
        served.update(expected)
        self.assertEqual(owner.review(date=owner_fixtures.DAY + timedelta(days=1)), 'closed')
        self.assertEqual(issue['state'], 'closed')
        self.assertEqual(reply, original)
        self.assertEqual(len(owner.visits), 1)
        self.assertEqual(len(owner.published), 1)
        writes = list(owner.api.writes)
        public = (owner.public[0], owner.work.bundle, owner.work.registry)
        self.assertEqual(run(owner.api, payload, public)['cases'][0]['disposition'], 'closed_identical')
        self.assertEqual(owner.api.writes, writes)


class Scheduler(unittest.TestCase):
    def test_missed_start_duplicate_and_failure_alert(self):
        maps = windows_maps
        local = lambda hour, minute: datetime(2026, 12, 12, hour, minute).astimezone(timezone.utc)
        seal = '0' * 64
        instances = [uuid4() for _ in range(4)]
        flags = SimpleNamespace(isolated=1, no_site=1)
        config = {'consumer': {'python': sys.executable, 'revision': 'a' * 40}}
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ('runs', 'slots', 'alerts'):
                (root / name).mkdir()
            (root / 'armed.json').touch()
            runtime_os = SimpleNamespace(name='nt', environ={}, devnull=os.devnull)
            runtime_sys = SimpleNamespace(flags=flags, executable=sys.executable, path=sys.path.copy(),
                                          dont_write_bytecode=True, stderr=sys.stderr)
            write_receipt = maps.immutable

            def immutable(path, value):
                # Use the host's atomic no-replace operation for real fixture files.
                with patch.object(maps, 'os', os):
                    return write_receipt(path, value)

            # Scheduler attestation, sealed configuration and the consumer are the only external boundaries.
            with patch.object(maps, 'ROOT', root), patch.object(maps, 'read_arm', return_value=local(8, 10)), \
                    patch.object(maps, 'sealed_config', return_value=config), patch.object(maps, 'sys', runtime_sys), \
                    patch.object(maps, 'os', runtime_os), patch.object(maps, 'immutable', immutable), \
                    patch.object(maps, 'attest', side_effect=instances), patch.object(maps, 'checked_payload', return_value=root), \
                    patch.object(maps, 'utc_now') as now, \
                    patch.object(maps, 'consumer_run', side_effect=[(False, {'state': 'failed', 'reason': 'worker_failed'}),
                                                                    (True, {'state': 'complete'})]) as consume:
                for hour, minute, result in ((8, 11, 0), (8, 18, 1), (8, 21, 0)):
                    now.return_value = local(hour, minute)
                    self.assertEqual(maps.run_task('consumer', 'production', seal), result)
                consume.assert_called_once()
                self.assertEqual([path.stem for path in (root / 'slots').glob('*.json')], ['2026-12-12-00'])
                records = {item['instance']: item for item in maps.records(root)}
                self.assertEqual([records[str(item)]['state'] for item in instances[:3]],
                                 ['outside_today_schedule', 'failed', 'slot_already_attempted'])
                self.assertEqual(maps.monitor(root, now.return_value)[0]['consumer'], 'worker_failed')
                with patch.object(sys, 'argv', ['windows_maps.py', 'notify-once']), patch.object(sys, 'stdout', StringIO()) as out:
                    self.assertEqual(maps.main(), 0)
                    self.assertEqual(maps.main(), 0)
                    self.assertEqual(len(out.getvalue().splitlines()), 1)
                    self.assertIn('worker_failed', out.getvalue())
                self.assertEqual(len(list((root / 'alerts').glob('consumer-*.json'))), 1)
                now.return_value = local(8, 32)
                self.assertEqual(maps.run_task('consumer', 'production', seal), 0)
                self.assertEqual(consume.call_count, 2)
                self.assertNotIn('consumer', maps.monitor(root, now.return_value)[0])
