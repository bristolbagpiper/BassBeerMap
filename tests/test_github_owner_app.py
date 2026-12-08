import base64
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.request
import urllib.response
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from github_owner_app import (API, APP_SLUG, BOT, INSTALLATION, INSTALLATION_ID, INVENTORY, OWNER, OWNER_ID,
                              PERMISSIONS, REPO, REPOSITORY, REPO_INSTALLATION, AppInstallationError,
                              OwnerReplyApp, check_key_path, jwt_for)
from hermes_owner_decisions import main
from install_hermes_owner_decisions import install
from venue_owner_transport import NoRedirect


APP_ID = '123456'
NOW = 1796750000
JWT = 'fixture.jwt.only'
TOKEN = 'ghs_fixture-in-memory-only'
APP_BOT_ID = 558765


def owner():
    return {'id': OWNER_ID, 'login': OWNER, 'type': 'User'}


def installation():
    return {'id': INSTALLATION_ID, 'app_id': int(APP_ID), 'app_slug': APP_SLUG, 'account': owner(),
            'target_id': OWNER_ID, 'target_type': 'User', 'suspended_at': None,
            'repository_selection': 'selected', 'permissions': PERMISSIONS.copy()}


def repository():
    return {'id': 78421, 'name': REPO, 'full_name': REPOSITORY, 'owner': owner()}


class Reply(io.BytesIO):
    def __init__(self, url, status, payload):
        super().__init__(json.dumps(payload).encode())
        self.url, self.status = url, status

    def geturl(self):
        return self.url


class FixtureGitHub:
    def __init__(self):
        self.calls = []
        self.expiry = datetime.fromtimestamp(NOW + 3600, tz=timezone.utc).isoformat()
        self.responses = {INSTALLATION: installation(), REPO_INSTALLATION: installation(),
                          BOT: {'login': APP_SLUG + '[bot]', 'type': 'Bot', 'id': APP_BOT_ID},
                          INSTALLATION + '/access_tokens': {'token': TOKEN, 'expires_at': self.expiry,
                                                               'permissions': PERMISSIONS.copy(), 'repositories': [repository()],
                                                               'repository_selection': 'selected'},
                          INVENTORY: {'total_count': 1, 'repositories': [repository()]}}

    def open(self, request, *, timeout):
        assert timeout == 15 and request.full_url.startswith(API + '/')
        path = request.full_url.removeprefix(API)
        method = request.get_method()
        self.calls.append((method, path))
        auth = request.get_header('Authorization')
        if path == BOT:
            assert auth is None
        elif path == INVENTORY:
            assert auth == 'Bearer ' + TOKEN
        else:
            assert auth == 'Bearer ' + JWT
        if path == INSTALLATION + '/access_tokens':
            assert method == 'POST'
            assert json.loads(request.data) == {'repositories': [REPO], 'permissions': PERMISSIONS}
        else:
            assert method == 'GET' and request.data is None
        return Reply(request.full_url, 201 if method == 'POST' else 200, self.responses[path])

    def provider(self, opener=None):
        return OwnerReplyApp(APP_ID, Path('unused-fixture.pem'), opener=opener or self.open,
                             now=lambda: NOW, signer=lambda *_: JWT)


class ScopedTokenTests(unittest.TestCase):
    def test_readback_uses_only_get_and_mints_no_installation_token(self):
        github = FixtureGitHub()
        readback = github.provider().readback()
        self.assertEqual(readback['installation_id'], INSTALLATION_ID)
        self.assertEqual(readback['repository'], REPOSITORY)
        self.assertEqual(readback['permissions'], PERMISSIONS)
        self.assertEqual(readback['github_actor_id'], APP_BOT_ID)
        self.assertEqual(github.calls, [('GET', INSTALLATION), ('GET', REPO_INSTALLATION), ('GET', BOT)])
        self.assertNotIn(TOKEN, json.dumps(readback))
        self.assertNotIn(JWT, json.dumps(readback))

    def test_mints_with_exact_grant_and_consults_complete_token_inventory(self):
        github = FixtureGitHub()
        self.assertEqual(github.provider().installation_token(), TOKEN)
        self.assertEqual(github.calls, [('GET', INSTALLATION), ('GET', REPO_INSTALLATION),
                                       ('POST', INSTALLATION + '/access_tokens'), ('GET', INVENTORY)])

    def test_wrong_identity_or_permission_never_mints(self):
        for update in ({'id': INSTALLATION_ID + 1}, {'app_id': 789}, {'app_slug': 'different-app'},
                       {'account': owner() | {'id': OWNER_ID + 1}}, {'target_type': 'Organization'},
                       {'repository_selection': 'all'}, {'suspended_at': '2026-12-08T12:00:00Z'},
                       {'permissions': PERMISSIONS | {'contents': 'write'}}, {'permissions': {'issues': 'read'}}):
            for endpoint in (INSTALLATION, REPO_INSTALLATION):
                with self.subTest(update=update, endpoint=endpoint):
                    github = FixtureGitHub()
                    github.responses[endpoint].update(update)
                    with self.assertRaisesRegex(AppInstallationError, 'exact permissions disagree'):
                        github.provider().installation_token()
                    self.assertTrue(all(method == 'GET' for method, _ in github.calls))

    def test_mint_receipt_and_inventory_must_agree_before_use(self):
        for endpoint, update in ((INSTALLATION + '/access_tokens', {'permissions': {'actions': 'write'}}),
                                 (INSTALLATION + '/access_tokens', {'token': 'ghp_owner-fixture'}),
                                 (INSTALLATION + '/access_tokens', {'repository_selection': 'all'}),
                                 (INSTALLATION + '/access_tokens', {'expires_at': '2020-01-01T00:00:00Z'}),
                                 (INSTALLATION + '/access_tokens', {'repositories': [repository() | {'id': 42}]}),
                                 (INVENTORY, {'total_count': 2}),
                                 (INVENTORY, {'repositories': [repository() | {'full_name': OWNER + '/other'}]}),
                                 (INVENTORY, {'repositories': [repository() | {'owner': owner() | {'id': 17}}]})):
            with self.subTest(endpoint=endpoint, update=update):
                github = FixtureGitHub()
                github.responses[endpoint].update(update)
                with self.assertRaises(AppInstallationError):
                    github.provider().installation_token()

    def test_redirect_and_remote_errors_stop_without_echoing_provider_data(self):
        github = FixtureGitHub()

        def wrong_destination(request, *, timeout):
            return Reply('https://elsewhere.invalid/installation', 200, installation())

        with self.assertRaisesRegex(AppInstallationError, 'unexpected destination'):
            github.provider(wrong_destination).readback()

        def rejected(request, *, timeout):
            raise HTTPError(request.full_url, 403, JWT, {}, io.BytesIO(TOKEN.encode()))

        with self.assertRaises(AppInstallationError) as failure:
            github.provider(rejected).installation_token()
        self.assertEqual(str(failure.exception), 'GitHub App endpoint returned HTTP 403')

    def test_http_redirect_handler_never_sends_bearer_to_second_target(self):
        sent = []

        class Redirect(urllib.request.HTTPSHandler):
            def https_open(self, request):
                sent.append(request.full_url)
                headers = Message()
                headers['Location'] = 'https://elsewhere.invalid/token'
                response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
                response.msg = 'Found'
                return response

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(), Redirect())
        with self.assertRaisesRegex(AppInstallationError, 'HTTP 302'):
            FixtureGitHub().provider(opener.open).readback()
        self.assertEqual(sent, [API + INSTALLATION])


class LocalAppTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home, self.repo, self.state = (self.root / folder for folder in ('home', 'repo', 'state'))
        for directory in (self.home / 'hermes-agent', self.home / 'scripts', self.repo, self.state):
            directory.mkdir(parents=True, exist_ok=True)
        self.key = self.private_file(self.root / 'credentials.pem')

    def private_file(self, path):
        path.write_text('fixture PEM data', encoding='ascii')
        path.chmod(0o600)
        return path

    def test_path_rejects_code_scripts_state_and_relative_paths(self):
        locations = [self.private_file(directory / 'forbidden.pem')
                     for directory in (self.repo, self.home / 'scripts', self.state)]
        for path in (*locations, Path('relative.pem')):
            with self.subTest(path=path), self.assertRaises(AppInstallationError):
                check_key_path(path, repo=self.repo, home=self.home, state=self.state)
        self.assertEqual(check_key_path(self.key, repo=self.repo, home=self.home, state=self.state), self.key)
        if os.name != 'nt':
            self.key.chmod(0o644)
            with self.assertRaisesRegex(AppInstallationError, 'permissions'):
                check_key_path(self.key, repo=self.repo, home=self.home, state=self.state)

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'scheduler optional RSA dependency is unavailable')
    def test_real_rsa_signer_produces_a_short_app_jwt_with_synthetic_key(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                              serialization.NoEncryption()))
        encoded_header, encoded_claims, encoded_signature = jwt_for(self.key, int(APP_ID), NOW).split('.')

        def decode(value):
            return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))

        self.assertEqual(json.loads(decode(encoded_header)), {'alg': 'RS256', 'typ': 'JWT'})
        self.assertEqual(json.loads(decode(encoded_claims)), {'iss': APP_ID, 'iat': NOW - 60, 'exp': NOW + 240})
        key.public_key().verify(decode(encoded_signature), f'{encoded_header}.{encoded_claims}'.encode(),
                                padding.PKCS1v15(), hashes.SHA256())

    def arguments(self):
        return ['--hermes-home', str(self.home), '--github-app-id', APP_ID, '--github-app-key-file', str(self.key)]

    def test_cli_readback_never_constructs_dispatch_adapter_or_starts_model(self):
        github = FixtureGitHub()
        buffer = io.StringIO()
        with (patch('hermes_owner_decisions.OwnerReplyApp', return_value=github.provider()),
              patch('hermes_owner_decisions.BassGitHub', side_effect=AssertionError('Reached dispatch adapter')),
              patch('hermes_owner_decisions.hermes_interpreter', side_effect=AssertionError('Reached model')),
              contextlib.redirect_stdout(buffer)):
            self.assertEqual(main(['--github-app-readback', *self.arguments()]), 0)
        self.assertEqual(json.loads(buffer.getvalue())['github_actor_id'], APP_BOT_ID)
        self.assertEqual(len(github.calls), 3)
        self.assertNotIn(str(self.key), buffer.getvalue())

    def test_daily_passed_only_the_fresh_token_to_the_deterministic_adapter(self):
        github = FixtureGitHub()
        api = SimpleNamespace(token=TOKEN, head=lambda: '1' * 40)
        buffer = io.StringIO()

        prompt = {'kind': 'pdf-postcode', 'current_postcode': 'DE1 2TQ', 'owner_reply': 'Fixture reply.'}

        def run(selected, *_args, interpreter):
            self.assertIs(selected, api)
            self.assertEqual(selected.token, TOKEN)
            self.assertEqual(interpreter(prompt), {'action': 'clarify'})
            return []

        with (patch('hermes_owner_decisions.OwnerReplyApp', return_value=github.provider()),
              patch('hermes_owner_decisions.BassGitHub', return_value=api) as adapter,
              patch('hermes_owner_decisions.remote_snapshot', return_value=True),
              patch('hermes_owner_decisions.hermes_interpreter', return_value={'action': 'clarify'}) as model,
              patch('hermes_owner_decisions.run', side_effect=run), contextlib.redirect_stdout(buffer)):
            self.assertEqual(main([*self.arguments(), '--state-dir', str(self.state), '--hermes-python', sys.executable]), 0)
        self.assertEqual(adapter.call_args.args, (TOKEN,))
        model.assert_called_once_with(self.home, Path(sys.executable), prompt, site_packages=None)
        self.assertFalse(api.token)
        self.assertEqual({path.name for path in self.state.iterdir()}, {'daily.lock'})
        self.assertNotIn(TOKEN, buffer.getvalue())

    def test_legacy_static_input_fails_without_reading_it(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), patch('hermes_owner_decisions.OwnerReplyApp') as app:
            with self.assertRaises(SystemExit) as result:
                main(['--dispatch-token-file', str(self.key)])
        self.assertEqual(result.exception.code, 2)
        self.assertIn('static dispatch token input was retired', stderr.getvalue())
        self.assertNotIn(str(self.key), stderr.getvalue())
        app.assert_not_called()

    def test_installer_records_only_app_id_and_key_path_in_temp_launcher(self):
        revision = '1' * 40
        sources = ['github_owner_app.py', 'hermes_owner_decisions.py', 'hermes_owner_interpreter.py', 'venue_owner_intent.py']

        def git(argv):
            command = argv[3]
            if command == 'rev-parse':
                return revision.encode()
            if command == 'ls-tree':
                return '\n'.join(sources).encode()
            return b'# fixture implementation\n'

        with (patch('install_hermes_owner_decisions.subprocess.check_output', side_effect=git),
              patch('install_hermes_owner_decisions.check_scheduler_crypto') as preflight):
            launcher = install(self.repo, revision, self.home, self.state, Path(sys.executable), APP_ID, self.key)
        preflight.assert_called_once_with(Path(sys.executable), None)
        script = launcher.read_text(encoding='utf-8')
        self.assertIn(repr(str(self.key)), script)
        self.assertIn('--github-app-id', script)
        self.assertNotIn('fixture PEM data', script)
        self.assertNotIn('--dispatch-token-file', script)


if __name__ == '__main__':
    unittest.main()
