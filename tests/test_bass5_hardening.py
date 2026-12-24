import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import audit_google_comparisons
import ingest_directory
import validate_directory_release
from directory_release import write_json


class ReportingHardeningTests(unittest.TestCase):
    def test_json_rejects_nested_credential_fields_before_overwrite(self):
        legitimate = {'pin': {'lat': 51.5, 'lng': -2.6}, 'postcode': 'BS1 1AA',
                      'receipt': {'key': 'example', 'signature': 'example', 'filename': 'café.json'}}
        expected = (json.dumps(legitimate, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temporary:
            path = Path(temporary) / 'output.json'
            write_json(path, legitimate)
            self.assertEqual(path.read_bytes(), expected)
            for key in ('api_key', 'access_token', 'password', 'Authorization'):
                with self.subTest(key=key), self.assertRaisesRegex(
                        ValueError, '^JSON output contains a credential field$'):
                    write_json(path, {'outer': [{'headers': {key: 'synthetic secret'}}]})
                self.assertEqual(path.read_bytes(), expected)

    def test_google_comparison_stdout_contains_only_typed_summary(self):
        result = {
            'provider': 'synthetic provider', 'configured': 'synthetic setting',
            'hard_failure': True, 'run_url': 'synthetic URL', 'issues': ['synthetic issue'],
            'findings': [{'venue_id': 'synthetic venue'}],
            'counts': {'total': 2, 'current': 'synthetic value', 'review_count': True, 'extra': 7},
        }
        with patch.object(audit_google_comparisons.os, 'environ', {}), patch.object(
                audit_google_comparisons, 'route', return_value=(result, 1)), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(audit_google_comparisons.main([]), 1)
        self.assertEqual(json.loads(out.getvalue()), {
            'provider': 'unknown', 'configured': False, 'locally_handled': False,
            'hard_failure': True, 'counts': {'total': 2},
        })

    def test_ingest_keeps_validation_facts_in_report_and_errors_out_of_stdout(self):
        errors = ['Synthetic venue has a postcode mismatch']
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temporary:
            root = Path(temporary)
            candidate = root / 'source-observations.csv'
            args = [str(candidate), '--root', str(root), '--staging', str(root), '--offline']
            with patch.object(ingest_directory, 'read_rows', return_value=[]), patch.object(
                    ingest_directory, 'bootstrap_registry', return_value={}), patch.object(
                    ingest_directory, 'reconcile', return_value=([], {}, {'errors': errors})), redirect_stdout(
                    io.StringIO()) as out:
                self.assertEqual(ingest_directory.main(args), 1)
            report_path = root / 'validation-report.json'
            self.assertEqual(json.loads(report_path.read_text(encoding='utf-8'))['errors'], errors)
            self.assertEqual(json.loads(out.getvalue()), {'valid': False, 'error_count': 1, 'source_warning_count': 0})

            with patch.object(ingest_directory, 'read_rows', side_effect=OSError('synthetic secret')), redirect_stdout(
                    io.StringIO()) as out:
                self.assertEqual(ingest_directory.main(args), 1)
            self.assertEqual(json.loads(report_path.read_text(encoding='utf-8'))['errors'],
                             ['Directory import failed while staging the candidate'])
            self.assertEqual(json.loads(out.getvalue())['error_count'], 1)

    def test_release_validation_reports_known_facts_and_fixed_exception_category(self):
        errors = ['Synthetic venue has a postcode mismatch']
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temporary:
            root = Path(temporary)
            report = root / 'validation.json'
            args = ['--root', str(root), '--report', str(report), '--check-pdf']
            with patch.object(validate_directory_release, 'validate_release', return_value=errors), patch.object(
                    validate_directory_release, 'read_rows', side_effect=OSError('synthetic secret')), redirect_stdout(
                    io.StringIO()) as out:
                self.assertEqual(validate_directory_release.main(args), 1)
            self.assertEqual(out.getvalue().strip(), 'Directory release validation failed (2 errors)')
            self.assertEqual(json.loads(report.read_text(encoding='utf-8')), {
                'valid': False, 'errors': errors + ['Directory release validation could not complete'],
            })
