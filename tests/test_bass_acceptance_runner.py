"""Negative acceptance checks use synthetic failures and no external I/O."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import bass_acceptance as acceptance


class Runner(unittest.TestCase):
    def test_failure_modes(self):
        fixture = ModuleType('acceptance_selftest_fixture')

        class Checks(unittest.TestCase):
            def test_pass(self):
                self.assertEqual(2 + 2, 4)

            def test_fail(self):
                print('private synthetic output')
                self.fail('private synthetic assertion')

            def test_skip(self):
                self.skipTest('private synthetic skip reason')

            def test_error(self):
                raise RuntimeError('private synthetic error')

            @unittest.expectedFailure
            def test_expected_failure(self):
                self.fail('private expected failure')

            def test_subtest(self):
                with self.subTest(value='private synthetic input'):
                    self.assertTrue(False)

        fixture.Checks = Checks
        fixture.empty = unittest.TestSuite
        guard = SimpleNamespace(blocked=0)
        with patch.dict(sys.modules, {fixture.__name__: fixture}), redirect_stdout(StringIO()) as output:
            good = acceptance.run_case('pass', fixture.__name__ + '.Checks.test_pass', guard)
            self.assertEqual((good['status'], good['executed']), ('PASS', 1))
            for suffix in ('Checks.test_fail', 'Checks.test_skip', 'Checks.test_error', 'Checks.test_expected_failure',
                           'Checks.test_subtest', 'Checks.test_missing', 'empty'):
                with self.subTest(case=suffix):
                    case = acceptance.run_case('negative probe', f'{fixture.__name__}.{suffix}', guard)
                    report = acceptance.report_for([{'cases': [case]}], {'status': 'NOT_REQUESTED'})
                    self.assertEqual(report['status'], 'FAIL')
                    self.assertTrue(case['problems'])
                    self.assertNotIn('private', str(report))
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(acceptance.report_for([], {'status': 'NOT_REQUESTED'})['status'], 'FAIL')

    def test_guard_records_blocked_attempts(self):
        with TemporaryDirectory() as folder:
            guard = acceptance.OfflineGuard(Path(folder))
            guard('open', (str(Path(folder) / 'local'), 'w', 1))
            guard('open', (str(acceptance.ROOT / 'pubs.csv'), 'r', 0))
            for event, args in (('socket.connect', ()), ('socket.getaddrinfo', ()), ('subprocess.Popen', ()),
                                ('os.system', ()), ('os.startfile', ()), ('_winapi.CreateProcess', ()),
                                ('open', (str(acceptance.ROOT / 'pubs.csv'), 'w', 1))):
                with self.subTest(event=event), self.assertRaises(acceptance.OfflineViolation):
                    guard(event, args)
            self.assertEqual(guard.blocked, 7)

            fixture = ModuleType('acceptance_io_selftest')

            class Caught(unittest.TestCase):
                def test_caught(self):
                    with self.assertRaises(acceptance.OfflineViolation):
                        guard('socket.connect', ())

            fixture.Caught = Caught
            with patch.dict(sys.modules, {fixture.__name__: fixture}):
                case = acceptance.run_case('caught attempt', fixture.__name__ + '.Caught.test_caught', guard)
            self.assertEqual(case['status'], 'FAIL')
            self.assertEqual(case['problems'], ['blocked I/O attempt', 'socket.connect'])

    def test_inventory_status_and_redaction(self):
        guard = SimpleNamespace(blocked=0)
        self.assertEqual(acceptance.inventory(None, None, guard)['status'], 'NOT_REQUESTED')
        with TemporaryDirectory() as folder:
            issues = Path(folder) / 'issues.json'
            comments = Path(folder) / 'comments.json'
            self.assertEqual(acceptance.inventory(issues, None, guard)['status'], 'UNAVAILABLE')
            self.assertEqual(acceptance.inventory(issues, comments, guard)['status'], 'UNAVAILABLE')
            issues.write_text('private synthetic capture', encoding='utf-8')
            comments.write_text('{}', encoding='utf-8')
            captured = acceptance.inventory(issues, comments, guard)
            self.assertEqual(captured['status'], 'UNAVAILABLE')
            self.assertNotIn('private', str(captured))
            groups = [{'cases': [dict(status='PASS', executed=1)]}]
            self.assertEqual(acceptance.report_for(groups, captured)['status'], 'FAIL')
            self.assertEqual(acceptance.report_for(groups, {'status': 'NOT_REQUESTED'})['status'], 'PASS')
