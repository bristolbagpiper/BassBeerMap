import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_owner_decisions import hermes_interpreter, main
from hermes_owner_interpreter import InterpreterFailure


class NativeSubprocessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.source = self.home / 'hermes-agent'
        self.packages = self.home / 'venv' / 'Lib' / 'site-packages'
        self.packages.mkdir(parents=True)
        for name in ('hermes_cli', 'agent'):
            package = self.source / name
            package.mkdir(parents=True)
            (package / '__init__.py').touch()
        (self.source / 'hermes_cli' / 'auth.py').write_text('''
import os
import sys

def resolve_codex_runtime_credentials(*, read_only=False):
    assert read_only and 'GH_TOKEN' not in os.environ and 'PYTHONPATH' not in os.environ
    assert sys.flags.isolated and sys.flags.no_site
    return dict(provider='openai-codex', base_url='https://chatgpt.com/backend-api/codex', api_key='fixture-auth')
''', encoding='utf-8')
        (self.source / 'agent' / 'codex_headers.py').write_text('''
def codex_cloudflare_headers(access, *, base_url):
    assert access == 'fixture-auth' and base_url == 'https://chatgpt.com/backend-api/codex'
    return {}
''', encoding='utf-8')
        (self.packages / 'httpx.py').write_text('''
from contextlib import nullcontext
def Client(*, trust_env, follow_redirects):
    assert trust_env is False and follow_redirects is False
    return nullcontext(None)
''', encoding='utf-8')
        (self.packages / 'openai.py').write_text('''
import json
from contextlib import nullcontext
from types import SimpleNamespace

def create(**request):
    assert request['model'] == 'gpt-6.2-sol'
    assert not set(request) & {'tools', 'tool_choice', 'previous_response_id'}
    assert 'fixture-auth' not in json.dumps(request)
    reply = json.loads(request['input'][0]['content'][0]['text'])
    assert reply['kind'] == 'pdf-postcode' and 'DE1 2DG' in reply['owner_reply']
    return nullcontext([
        {'type': 'response.output_text.done', 'text': '{"action":"postcode","postcode":"DE1 2DG"}'},
        {'type': 'response.completed', 'response': {'status':'completed','model':'gpt-6.2-sol','output':None}},
    ])

def OpenAI(**connection):
    assert connection['max_retries'] == 0
    return nullcontext(SimpleNamespace(responses=SimpleNamespace(create=create)))
''', encoding='utf-8')
        # A standalone interpreter must load the pinned imports without executing site hooks.
        (self.packages / 'unexpected.pth').write_text('import sys; sys.exit(99)\n', encoding='utf-8')

    def command(self, mode):
        output = io.StringIO()
        with (contextlib.redirect_stdout(output), patch.dict(os.environ, {'GH_TOKEN': 'excluded-fixture',
                'PYTHONPATH': 'excluded-path'}), patch('hermes_owner_decisions.BassGitHub', side_effect=AssertionError('dispatch access'))):
            code = main([mode, '--hermes-home', str(self.home), '--hermes-python', sys.executable,
                         '--hermes-site-packages', str(self.packages)])
        return code, json.loads(output.getvalue())

    def test_smoke_runs_the_real_child_and_checks_exact_postcode_action(self):
        self.assertEqual(self.command('--interpreter-smoke'), (0, {'action': 'postcode', 'postcode': 'DE1 2DG'}))
        sdk = self.packages / 'openai.py'
        sdk.write_text(sdk.read_text(encoding='utf-8').replace('"action":"postcode"', '"action":"pin"'), encoding='utf-8')
        self.assertEqual(self.command('--interpreter-smoke'),
                         (1, {'state': 'failed', 'stage': 'response', 'reason': 'unexpected-decision'}))

    def test_preflight_keeps_auth_unread_and_names_missing_package(self):
        auth = self.source / 'hermes_cli' / 'auth.py'
        auth.write_text('def resolve_codex_runtime_credentials(*, read_only): raise AssertionError("auth access")\n', encoding='utf-8')
        self.assertEqual(self.command('--interpreter-preflight'), (0, {'stage': 'imports', 'ready': True}))
        auth.write_text('import ruamel\n', encoding='utf-8')
        self.assertEqual(self.command('--interpreter-preflight'),
                         (1, {'state': 'failed', 'stage': 'imports', 'reason': 'missing-package-ruamel', 'exit_code': 1}))

    def test_legacy_auth_without_read_only_is_never_called(self):
        auth = self.source / 'hermes_cli' / 'auth.py'
        auth.write_text('def resolve_codex_runtime_credentials(): raise AssertionError("legacy auth invoked")\n', encoding='utf-8')
        self.assertEqual(self.command('--interpreter-smoke'),
                         (1, {'state': 'failed', 'stage': 'auth', 'reason': 'read-only-auth-unavailable', 'exit_code': 1}))

    def test_child_reports_blocked_socket_without_exception_details(self):
        sdk = self.packages / 'openai.py'
        sdk.write_text('''
class APIConnectionError(Exception):
    pass
def OpenAI(**connection):
    raise APIConnectionError('do not surface response details') from PermissionError('unprintable fixture')
''', encoding='utf-8')
        self.assertEqual(self.command('--interpreter-smoke'),
                         (1, {'state': 'failed', 'stage': 'provider', 'reason': 'network-access-denied', 'exit_code': 1}))

    def test_venv_executable_path_and_bare_child_exit_are_preserved(self):
        python = self.home / 'a-venv' / 'Scripts' / 'python.exe'
        process = subprocess.CompletedProcess([], 1, stdout='', stderr='private startup detail')
        with patch('hermes_owner_decisions.subprocess.run', return_value=process) as run:
            with self.assertRaises(InterpreterFailure) as failure:
                hermes_interpreter(self.home, python, {})
        self.assertEqual(run.call_args.args[0][:3], [str(python), '-I', '-B'])
        self.assertEqual(failure.exception.details, {'stage': 'launch', 'reason': 'child-exited', 'exit_code': 1})


if __name__ == '__main__':
    unittest.main()
