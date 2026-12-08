"""Exercise the import notifier with Git snapshots, Pages readback and mock SMTP."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import build_change_report
import pdf_source_selector
import pdf_upload_outcome as importer
from notify_location_review import GitHubIssueStateStore, decode_state, notify, read_publication
from promote_checked_commit import ValidationUnconfirmed
from request_pages_release import PagesReleaseError


NOVEMBER = b'%PDF-November-fixture'
DECEMBER = b'%PDF-December-fixture'
ROW = dict(venue_id='venue-a', pub_name='Existing Arms', place_name='Example', postcode='AA1 1AA', pg='Perm')
NEW = dict(ROW, venue_id='venue-b', pub_name='New Arms')
QUESTION = {
    'active': True, 'manual_action_required': True, 'pub_name': 'New Arms',
    'place_name': 'Example', 'postcode': 'AA1 1AA', 'first_seen': '2026-12-01',
    'reasons': [], 'unverified': True,
}
HOLD = {
    'observations': [{k: v for k, v in ROW.items() if k != 'venue_id'},
                     {k: ('Guest' if k == 'pg' else v) for k, v in ROW.items() if k != 'venue_id'}],
    'disposition': 'retained', 'published': ROW,
}
REVIEW = {'records': {'venue-b': QUESTION}, 'pdf_duplicate_reviews': {'existing-arms': HOLD}}
ENV = {
    'GITHUB_REPOSITORY': 'example/BassBeerMap', 'GH_TOKEN': 'mock-github-token',
    'SMTP_HOST': 'smtp.example.test', 'SMTP_USERNAME': 'sender@example.test',
    'SMTP_PASSWORD': 'mock-password', 'ALERT_TO': 'owner@example.test',
}


class Response(io.BytesIO):
    status = 200


class LocalServices:
    def __init__(self):
        self.issue = {'body': '', 'state': 'closed'}
        self.main = ''
        self.assets = {}
        self.build = {}
        self.mail = []
        self.reservations = []
        self.fail_send = False
        self.fail_login = False

    def open(self, request, timeout):
        del timeout
        path = urlsplit(request.full_url).path
        if path.endswith('/issues/5'):
            if request.method == 'PATCH':
                self.issue.update(json.loads(request.data))
            return Response(json.dumps(self.issue).encode())
        if path.endswith('/pages'):
            return Response(b'{"build_type":"legacy","cname":"bassbeermap.com","source":{"branch":"main","path":"/"}}')
        if path.endswith('/commits/main'):
            return Response(json.dumps({'sha': self.main}).encode())
        if path.endswith('/pages/builds/latest'):
            return Response(json.dumps(self.build).encode())
        if path.endswith('/pages/builds') and request.method == 'POST':
            return Response(b'{}')
        if path.endswith('/api/report-problem'):
            return Response(b'{"turnstileSiteKey":"mock"}')
        if urlsplit(request.full_url).hostname == 'bassbeermap.com':
            return Response(self.assets[path.lstrip('/') or 'index.html'])
        raise AssertionError(request.full_url)

    def smtp(self, host, port, timeout):
        assert (host, port, timeout) == ('smtp.example.test', 587, 30)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def starttls(self):
        pass

    def login(self, username, password):
        assert (username, password) == ('sender@example.test', 'mock-password')
        if self.fail_login:
            raise TimeoutError('mock login failure')

    def send_message(self, message):
        self.reservations.append(decode_state(self.issue['body']))
        self.mail.append(message.as_bytes(policy=policy.SMTP))
        if self.fail_send:
            raise TimeoutError('mock disconnect during DATA')
        return {}


class UploadOutcomeTests(unittest.TestCase):
    def setUp(self):
        export = os.environ.get('BASS_UPLOAD_TEST_EVIDENCE')
        self.export = Path(export).resolve() if export else None
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.addCleanup(patch.stopall)
        patch.object(build_change_report, '__file__', str(self.root / 'build_change_report.py')).start()
        self.services = LocalServices()
        self.store = GitHubIssueStateStore(ENV['GITHUB_REPOSITORY'], ENV['GH_TOKEN'], opener=self.services.open)
        subprocess.run(['git', 'init', '-q'], check=True)
        importer.git('config', 'user.name', 'github-actions[bot]')
        importer.git('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
        self.baseline = self.commit(NOVEMBER, [ROW], 'November 2026')
        self.services.assets = importer.assets_at(self.baseline)
        self.addCleanup(self.save_evidence)

    def save_evidence(self):
        if not self.export:
            return
        path = self.export / self._testMethodName.removeprefix('test_')
        path.mkdir(parents=True, exist_ok=True)
        for i, wire in enumerate(self.services.mail, 1):
            (path / f'{i:02d}.eml').write_bytes(wire)
        importer.write_json(path / 'receipts.json', {
            'smtp_attempts': len(self.services.mail), 'at_smtp_boundary': self.services.reservations,
            'final_state': self.store.load({}),
        })

    def commit(self, pdf, rows, edition, report=None, marker=''):
        import csv
        Path('latest-bass-directory.pdf').write_bytes(pdf)
        Path('index.html').write_text(
            '<form id="problemReportForm">directory-release.json latest-bass-directory.pdf '
            'https://bassbeermap.bristolbagpiper.workers.dev/api/report-problem</form>', encoding='utf-8')
        with Path('pubs.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(ROW))
            writer.writeheader()
            writer.writerows(rows)
        importer.write_json('directory-meta.json', {'directory_label': edition, 'directory_month_year': edition})
        importer.write_json('directory-release.json', {'rows': rows, 'locations': {}})
        importer.write_json('coordinate-verification.json', {})
        importer.write_json('location-review.json', report or {})
        importer.write_json('trading-notices.json', {})
        importer.git('add', '--', *importer.ASSET_PATHS, 'directory-meta.json', 'coordinate-verification.json',
                     'location-review.json', 'trading-notices.json')
        args = ('-m', marker) if marker else ()
        importer.git('commit', '-qm', edition, *args)
        return importer.git('rev-parse', 'HEAD')

    def upload(self, name, data, run_id):
        before = importer.git('rev-parse', 'HEAD')
        Path(name).write_bytes(data)
        importer.git('add', '--', name)
        importer.git('commit', '-qm', 'Upload fixture')
        after = importer.git('rev-parse', 'HEAD')
        env = self.event_env('push', run_id)
        importer.write_json(env['GITHUB_EVENT_PATH'], {'before': before, 'after': after})
        return env

    def event_env(self, kind, run_id):
        runner_temp = self.root / ('runner-' + str(run_id))
        runner_temp.mkdir(exist_ok=True)
        event_path = runner_temp / 'event.json'
        importer.write_json(event_path, {})
        return dict(ENV, GITHUB_RUN_ID=str(run_id), GITHUB_EVENT_NAME=kind,
                    GITHUB_ACTOR='submitting-owner' if kind == 'push' else 'cron-owner',
                    GITHUB_WORKSPACE=str(self.root), RUNNER_TEMP=str(runner_temp),
                    GITHUB_EVENT_PATH=str(event_path), GITHUB_OUTPUT=str(runner_temp / 'output.txt'))

    def select(self, env):
        with patch.dict(os.environ, env):
            pdf_source_selector.main()
        run = importer.ImportRun(environ=env)
        outputs = dict(line.split('=', 1) for line in Path(env['GITHUB_OUTPUT']).read_text().splitlines())
        return run, Path(outputs['source_pdf'])

    def poll(self, run_id, data):
        env = self.event_env('schedule', run_id)
        run, source = self.select(env)
        home = '<h2><a href="/december">National Bass Directory December 2026</a></h2>'
        post = '<a href="/bass-master-directory-december-2026.pdf">Directory</a>'
        with patch('fetch_latest_pdf.fetch_text', side_effect=[home, post]), \
                patch('fetch_latest_pdf.fetch_bytes', return_value=data):
            run.download(source)
        run.compare(source, self.store)
        return run

    def pages(self, run, commit, public_commit, status='built'):
        self.services.main = commit
        self.services.build = {'commit': commit, 'status': status}
        self.services.assets = importer.assets_at(public_commit)
        return run.verify_pages(commit, opener=self.services.open, timeout_seconds=0, sleep=lambda _: None)

    def finish(self, run):
        return importer.finalize(run, self.store, opener=self.services.open, smtp_factory=self.services.smtp)

    def body(self, index=-1):
        message = BytesParser(policy=policy.default).parsebytes(self.services.mail[index])
        self.assertEqual(str(message['To']), ENV['ALERT_TO'])
        self.assertNotIn(ENV['SMTP_PASSWORD'], message.get_content())
        return str(message['Subject']), message.get_content()

    def test_deliberate_publication_with_holds_and_review_deduplication(self):
        run, source = self.select(self.upload('December.pdf', DECEMBER, 100))
        run.compare(source, self.store)
        commit = self.commit(DECEMBER, [ROW, NEW], 'December 2026', REVIEW, run.marker())
        self.pages(run, commit, commit)
        self.assertEqual(self.finish(run)['status'], 'published')
        subject, body = self.body()
        self.assertIn('December 2026 published', subject)
        for fragment in ('New Arms', 'Existing Arms', 'Which observation should the map publish?',
                         'Can you verify the mapped entrance', 'submitting-owner', importer.digest(DECEMBER)):
            self.assertIn(fragment, body)
        state = self.store.load({})
        self.assertEqual(len(state['items']), 4)
        self.assertEqual(len(self.services.reservations[0]['pending']), 4)
        self.assertFalse(state['pending'])
        self.finish(run)
        ordinary_report = importer.owner_report(commit)
        notify(ordinary_report, environ=ENV, state_store=self.store, smtp_factory=self.services.smtp)
        publication = dict(run.outcome()['publication'], pdf_revision=commit)
        notify(ordinary_report, publication=publication, environ=ENV,
               state_store=self.store, smtp_factory=self.services.smtp)
        self.assertEqual(len(self.services.mail), 1)

    def test_built_pdf_outcome_uses_exact_directory_data_when_homepage_is_unavailable(self):
        run, source = self.select(self.upload('December.pdf', DECEMBER, 103))
        run.compare(source, self.store)
        commit = self.commit(DECEMBER, [ROW, NEW], 'December 2026', REVIEW, run.marker())
        self.services.main = commit
        self.services.build = {'commit': commit, 'status': 'built'}
        self.services.assets = importer.assets_at(commit)

        def homepage_unavailable(request, timeout):
            if request.full_url == importer.LIVE_URL + '/':
                raise TimeoutError('homepage timed out')
            return self.services.open(request, timeout)

        result = run.verify_pages(commit, opener=homepage_unavailable, timeout_seconds=0)
        self.assertIn('TimeoutError', result['homepage']['problems'][0])
        self.assertEqual(result['asset_sha256']['latest-bass-directory.pdf'], importer.digest(DECEMBER))
        for _ in range(2):
            self.assertEqual(self.finish(run)['status'], 'published')
        self.assertEqual(len(self.services.mail), 1)
        subject, body = self.body()
        self.assertIn('December 2026 published', subject)
        self.assertIn('Verified directory files for commit ' + commit, body)
        self.assertIn('The homepage failed its separate health check', body)

    def test_manual_publication_report_requires_build_and_current_exact_directory_files(self):
        commit = self.commit(DECEMBER, [ROW, NEW], 'December 2026')
        self.services.assets = importer.assets_at(commit)
        self.services.assets['index.html'] += b'<script src="/analytics.js"></script>'
        self.services.build = {'commit': commit, 'status': 'built', 'updated_at': '2026-12-01'}

        def opener(request, timeout):
            if urlsplit(request.full_url).path.endswith('/deployments'):
                return Response(b'[]')
            return self.services.open(request, timeout)

        def replay():
            return read_publication(commit, self.baseline, '2026-12-01', self.store.repository,
                                    self.store.token, readback=importer.readback(commit, opener),
                                    opener=opener, environ={})

        self.assertEqual(replay()['pdf_revision'], commit)
        self.services.assets['pubs.csv'] += b'corrupt bytes'
        with self.assertRaisesRegex(PagesReleaseError, 'pubs.csv differs'):
            replay()
        self.services.assets = importer.assets_at(commit)
        self.services.build['status'] = 'queued'
        with self.assertRaisesRegex(ValueError, 'Cannot verify live publication'):
            replay()

    def test_unconfirmed_actions_validation_is_reported_as_unconfirmed(self):
        env = dict(self.upload('December.pdf', DECEMBER, 101), GITHUB_RUN_ATTEMPT='1')
        run, source = self.select(env)
        run.compare(source, self.store)
        reason = 'Candidate validation could not be confirmed. The exact run still returned HTTP 404.'
        with patch.dict(os.environ, env), patch('sys.argv', ['pdf_upload_outcome.py', 'promote']), \
                patch('promote_checked_commit.promote', side_effect=ValidationUnconfirmed(reason)):
            with self.assertRaisesRegex(SystemExit, 'validation could not be confirmed'):
                importer.main()
        self.assertIn('validation_unconfirmed=true', Path(env['GITHUB_OUTPUT']).read_text())
        outcome = self.finish(importer.ImportRun(environ=env))
        self.assertEqual(outcome['status'], 'unverified')
        self.assertEqual(outcome['failure']['reason'], reason)
        subject, body = self.body()
        self.assertIn('PDF publication unconfirmed', subject)
        self.assertIn(reason, body)
        self.assertNotIn('import was rejected', body)

    def test_separate_identical_uploads_and_unchanged_polls(self):
        self.assertIsNone(self.finish(self.poll(201, NOVEMBER)))
        for run_id in (202, 203):
            env = self.upload(f'Identical-{run_id}.pdf', NOVEMBER, run_id)
            for attempt in (1, 2):
                run, source = self.select(dict(env, GITHUB_RUN_ATTEMPT=str(attempt)))
                run.compare(source, self.store)
                self.finish(run)
        self.assertIsNone(self.finish(self.poll(204, NOVEMBER)))
        self.assertEqual(len(self.services.mail), 2)
        for i, run_id in enumerate((202, 203)):
            subject, body = self.body(i)
            self.assertIn('already live', subject)
            self.assertIn('No listings or locations changed', body)
            self.assertIn(f'push:{run_id}', body)

    def test_early_rejection_uses_exact_attempted_inputs(self):
        data = b'bad input'
        env = self.upload('rejected-$syntax.pdf', data, 301)
        for _ in range(2):
            with self.assertRaisesRegex(importer.SourceSelectionError, 'source selection'):
                self.select(env)
            run = importer.ImportRun(environ=env)
            self.assertEqual(self.finish(run)['status'], 'rejected')
        self.assertEqual(len(self.services.mail), 1)
        subject, body = self.body()
        self.assertIn('rejected', subject)
        for fragment in ('changed upload is not a PDF', 'rejected-$syntax.pdf', importer.digest(data),
                         'submitting-owner', 'Still live on readback: November 2026', 'Next action:'):
            self.assertIn(fragment, body)
        self.assertNotIn('venue:venue-b', self.store.load({})['items'])

    def test_superseded_canonical_upload_reports_exact_submission_and_current_live(self):
        env = self.upload('latest-bass-directory.pdf', DECEMBER, 350)
        newer = self.commit(b'%PDF-Newer-fixture', [ROW], 'January 2027')
        self.services.assets = importer.assets_at(newer)
        run, source = self.select(env)
        self.assertEqual(source.read_bytes(), DECEMBER)
        self.assertFalse(run.canonical_current())
        self.assertEqual(self.finish(run)['status'], 'rejected')
        body = self.body()[1]
        self.assertIn(importer.digest(DECEMBER), body)
        self.assertIn('A newer canonical PDF replaced', body)
        self.assertIn('Still live on readback: January 2027', body)

    def test_invalid_upstream_pdf_rejection_keeps_its_fingerprint_across_daily_retries(self):
        data = b'The purported PDF has no PDF signature.'
        for run_id in (380, 381):
            run, source = self.select(self.event_env('schedule', run_id))
            home = '<h2><a href="/december">National Bass Directory December 2026</a></h2>'
            post = '<a href="/bass-master-directory-december-2026.pdf">Directory</a>'
            response = Response(data)
            response.headers = EmailMessage()
            response.headers['Content-Type'] = 'application/pdf'
            with patch('fetch_latest_pdf.fetch_text', side_effect=[home, post]), \
                    patch('fetch_latest_pdf.urlopen', return_value=response), \
                    self.assertRaisesRegex(SystemExit, 'does not have a valid PDF signature'):
                run.download(source)
            self.finish(run)
        self.assertEqual(len(self.services.mail), 1)
        self.assertIn(importer.digest(data), self.body()[1])
        self.assertIn('valid PDF signature', self.body()[1])

    def test_automatic_retries_readback_failure_and_recovery(self):
        run = self.poll(401, DECEMBER)
        event_id = run.data['event_id']
        commit = self.commit(DECEMBER, [ROW, NEW], 'December 2026', REVIEW, run.marker())
        for result, expected in (('queued', 'Timed out waiting'), ('built', 'visitor readback did not match')):
            with self.assertRaisesRegex(PagesReleaseError, expected):
                self.pages(run, commit, self.baseline, status=result)
            self.assertEqual(self.finish(run)['status'], 'unverified')
            run = self.poll(402, DECEMBER)
            self.assertEqual(run.data['event_id'], event_id)
            self.assertEqual(run.data['verify_commit'], commit)
        self.assertEqual(len(self.services.mail), 1)
        body = self.body()[1]
        self.assertIn('Still live on readback: November 2026', body)
        self.assertIn('Timed out waiting', body)
        self.assertNotIn('New Arms', body)
        self.pages(run, commit, commit)
        self.assertEqual(self.finish(run)['status'], 'published')
        self.assertIn(event_id, self.body()[1])
        self.assertIn('/actions/runs/401', self.body()[1])
        self.assertIsNone(self.finish(self.poll(403, DECEMBER)))
        self.assertEqual(len(self.services.mail), 2)

    def test_smtp_uncertainty_and_pre_send_retry(self):
        run = self.poll(501, DECEMBER)
        commit = self.commit(DECEMBER, [ROW], 'December 2026', marker=run.marker())
        self.pages(run, commit, commit)
        self.services.fail_login = True
        with self.assertRaises(TimeoutError):
            self.finish(run)
        self.assertFalse(self.store.load({})['pending'])
        self.assertFalse(self.services.mail)
        self.services.fail_login = False
        self.services.fail_send = True
        with self.assertRaisesRegex(RuntimeError, 'SMTP outcome is uncertain'):
            self.finish(run)
        self.assertEqual(len(self.services.mail), 1)
        self.assertIn('published listings and locations stayed the same', self.body()[1])
        self.assertEqual({entry['status'] for entry in self.store.load({})['pending'].values()}, {'uncertain'})
        self.assertIsNone(self.finish(self.poll(502, DECEMBER)))
        self.finish(run)
        self.assertEqual(len(self.services.mail), 1)
        notify({}, environ=ENV, state_store=self.store, resolution='confirm_sent', smtp_factory=self.services.smtp)
        self.assertFalse(self.store.load({})['pending'])
        self.assertIsNone(self.finish(self.poll(503, DECEMBER)))
        self.assertEqual(len(self.services.mail), 1)

    def test_uncertain_readback_failure_does_not_suppress_recovered_publication(self):
        run = self.poll(601, DECEMBER)
        event_id = run.data['event_id']
        commit = self.commit(DECEMBER, [ROW, NEW], 'December 2026', marker=run.marker())
        with self.assertRaisesRegex(PagesReleaseError, 'visitor readback did not match'):
            self.pages(run, commit, self.baseline)
        self.services.fail_send = True
        with self.assertRaisesRegex(RuntimeError, 'SMTP outcome is uncertain'):
            self.finish(run)
        self.assertIn('visitor readback did not match: directory-release.json', self.body()[1])
        self.services.fail_send = False
        retry = self.poll(602, DECEMBER)
        self.pages(retry, commit, commit)
        self.finish(retry)
        self.assertEqual(len(self.services.mail), 2)
        self.assertIn('New Arms', self.body()[1])
        state = self.store.load({})
        self.assertIn('upload:' + event_id + ':failure', state['pending'])
        self.assertIn('upload:' + event_id + ':success', state['items'])


if __name__ == '__main__':
    unittest.main()
