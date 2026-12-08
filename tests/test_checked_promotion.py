import io
import json
import os
from functools import partial
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError

from promote_checked_commit import ValidationUnconfirmed, promote
from request_pages_release import GitHubHTTPError, PagesReleaseError, _json_request


class CheckedPromotionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / 'source'
        self.remote = root / 'remote.git'
        self.repo.mkdir()
        self.git_commands = []
        self.run_git('init', '-b', 'main')
        self.run_git('config', 'user.name', 'Release test')
        self.run_git('config', 'user.email', 'release@example.invalid')
        self.run_git('init', '--bare', str(self.remote))
        self.run_git('remote', 'add', 'origin', str(self.remote))
        (self.repo / 'pubs.csv').write_text('old\n', encoding='utf-8')
        self.run_git('add', 'pubs.csv')
        self.run_git('commit', '-m', 'published')
        self.base = self.run_git('rev-parse', 'HEAD')
        self.run_git('push', 'origin', 'HEAD:main')
        (self.repo / 'pubs.csv').write_text('reviewed\n', encoding='utf-8')
        self.run_git('commit', '-am', 'reviewed directory')
        self.candidate = self.run_git('rev-parse', 'HEAD')
        self.executions = []
        self.gets = []
        self.sleeps = []
        self.now = 0
        self.run_responses = []
        self.http_status = None
        self.dispatch_status = None
        self.outcome = 'success'
        self.identity = dict(head_sha=self.candidate, event='workflow_dispatch',
                             head_branch='codex/validated-17-1')

    def run_git(self, *args):
        self.git_commands.append(args)
        result = subprocess.run(['git', *args], cwd=self.repo, capture_output=True, check=True,
                                env=dict(os.environ))
        return result.stdout.decode().rstrip('\r\n')

    def api(self, request, *, timeout):
        url = request.full_url
        if request.method == 'POST':
            self.assertTrue(url.endswith('/workflows/validate-coordinates.yml/dispatches'))
            self.assertEqual(json.loads(request.data), {'ref': 'codex/validated-17-1'})
            ref = self.run_git('ls-remote', 'origin', 'refs/heads/codex/validated-17-1')
            self.assertEqual(ref.split()[0], self.candidate)
            self.executions.append(107)
            if self.dispatch_status:
                raise HTTPError(url, self.dispatch_status, 'mock response', {}, None)
            return io.BytesIO(b'{"workflow_run_id": 107}')
        self.assertEqual((request.method, url), ('GET', 'https://api.github.com/repos/example/map/actions/runs/107'))
        self.gets.append(self.now)
        response = self.run_responses.pop(0) if self.run_responses else self.http_status
        if isinstance(response, int):
            raise HTTPError(url, response, 'mock response', {}, None)
        return io.BytesIO(json.dumps(dict(status=response or 'completed', conclusion=self.outcome,
                                          **self.identity)).encode())

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def publish(self, timeout=1200, before_publish=None):
        return promote('example/map', 'local-fixture', '17-1', run=self.run_git,
                       request=partial(_json_request, opener=self.api), sleep=self.sleep,
                       monotonic=lambda: self.now, timeout=timeout, before_publish=before_publish)

    def test_exact_candidate_reaches_main_once_and_ephemeral_ref_is_removed(self):
        self.run_responses = [404, 404, 'queued']
        self.assertEqual(self.publish(), self.candidate)
        self.assertEqual(self.run_git('ls-remote', 'origin', 'refs/heads/main').split()[0], self.candidate)
        self.assertEqual(self.run_git('ls-remote', 'origin', 'refs/heads/codex/*'), '')
        self.assertEqual(self.publish(), self.candidate)
        self.assertEqual(self.executions, [107])
        self.assertEqual(self.gets, [0, 1, 3, 13])
        self.assertEqual(self.git_commands.count(('push', 'origin', f'{self.candidate}:refs/heads/main')), 1)

    def test_unsuccessful_or_wrong_identity_is_never_promoted(self):
        with self.assertRaisesRegex(ValueError, 'Candidate validation ended with failure'):
            self.outcome = 'failure'
            self.run_responses = [404]
            self.publish()
        self.outcome = 'success'
        for field, wrong in [('head_sha', self.base), ('head_branch', 'main'), ('event', 'push')]:
            with self.subTest(field=field):
                correct = self.identity[field]
                self.identity[field] = wrong
                with self.assertRaisesRegex(ValueError, 'different candidate'):
                    self.publish()
                self.identity[field] = correct
        self.assert_not_promoted()

    def assert_not_promoted(self):
        self.assertEqual(self.run_git('ls-remote', 'origin', 'refs/heads/main').split()[0], self.base)
        self.assertEqual(self.run_git('ls-remote', 'origin', 'refs/heads/codex/*'), '')

    def test_persistent_404_is_unconfirmed_at_the_original_deadline(self):
        self.http_status = 404
        with self.assertRaisesRegex(ValidationUnconfirmed, 'validation could not be confirmed'):
            self.publish(timeout=30)
        self.assertEqual(self.now, 30)
        self.assertEqual(self.sleeps, [1, 2, 4, 8, 10, 5])
        self.assertEqual(self.gets, [0, 1, 3, 7, 15, 25])
        self.assertEqual(self.executions, [107])
        self.assert_not_promoted()

    def test_nonretryable_run_errors_preserve_http_status_and_fail_immediately(self):
        for status in (401, 403, 503):
            with self.subTest(status=status):
                self.http_status = status
                with self.assertRaisesRegex(PagesReleaseError, f'HTTP {status} for GET 107') as raised:
                    self.publish()
                self.assertIsInstance(raised.exception, GitHubHTTPError)
                self.assertEqual(raised.exception.status, status)
                self.assert_not_promoted()
        self.assertEqual(self.gets, [0, 0, 0])
        self.assertEqual(self.executions, [107, 107, 107])
        self.assertEqual(self.sleeps, [])

    def test_dispatch_404_is_not_retried(self):
        self.dispatch_status = 404
        with self.assertRaisesRegex(PagesReleaseError, 'HTTP 404 for POST dispatches'):
            self.publish()
        self.assertEqual(self.executions, [107])
        self.assertEqual(self.gets, [])
        self.assertEqual(self.sleeps, [])
        self.assert_not_promoted()

    def test_code_and_stale_parent_cannot_use_automatic_data_promotion(self):
        (self.repo / 'code.py').write_text('pass\n', encoding='utf-8')
        self.run_git('add', 'code.py')
        self.run_git('commit', '-m', 'code change')
        with self.assertRaisesRegex(ValueError, 'data files'):
            self.publish()
        (self.repo / 'pubs.csv').write_text('newer\n', encoding='utf-8')
        self.run_git('commit', '-am', 'commit with unpublished parent')
        with self.assertRaisesRegex(ValueError, 'main advanced'):
            self.publish()
        self.assertEqual(self.executions, [])

    def test_trading_candidate_rechecks_owner_authority_after_validation(self):
        self.run_git('checkout', '--detach', self.base)
        for path in ('trading-notices.json', 'directory-release.json'):
            (self.repo / path).write_text('{}\n', encoding='utf-8')
            self.run_git('add', path)
        self.run_git('commit', '-m', 'reviewed notice')
        self.candidate = self.run_git('rev-parse', 'HEAD')
        self.identity['head_sha'] = self.candidate

        with self.assertRaisesRegex(ValueError, 'current owner decision check'):
            self.publish()
        self.assertEqual(self.executions, [])

        def withdrawn():
            self.assertEqual(self.executions, [107])
            self.assertEqual(self.gets, [0])
            raise ValueError('Owner decision changed')

        with self.assertRaisesRegex(ValueError, 'Owner decision changed'):
            self.publish(before_publish=withdrawn)
        self.assert_not_promoted()
