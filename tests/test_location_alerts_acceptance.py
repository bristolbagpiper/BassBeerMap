import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WorkflowStructureTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / '.github' / 'workflows' / name).read_text(encoding='utf-8')

    def test_recurring_external_research_is_manual_only(self):
        independent = self.read('independent-location-audit.yml')
        research = self.read('research-locations.yml')
        self.assertIn('  workflow_dispatch:', independent)
        self.assertNotIn('  schedule:', independent)
        self.assertIn('  workflow_dispatch:', research)
        self.assertNotIn('  schedule:', research)
        self.assertNotIn('  push:', research)
        self.assertIn('contents: read', research)
        self.assertIn('validate_directory_release.py --root candidate-research --previous .', research)
        self.assertIn('actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4', research)
        self.assertNotIn('git add', research)
        self.assertNotIn('git push', research)
        self.assertNotIn('copyfile', research)

    def test_scheduled_map_integrity_check_is_read_only_and_independent_of_local_google(self):
        source = self.read('weekly-map-validation.yml')
        self.assertNotIn('  schedule:', source)
        self.assertNotIn('  workflow_run:', source)
        self.assertIn('python audit_map_health.py --integrity-only', source)
        self.assertIn('contents: read', source)
        self.assertNotIn('map-health-status.json', source)
        self.assertNotIn('validate_google_handoff.py', source)
        self.assertNotIn('audit_google_comparisons.py', source)
        self.assertNotIn('git add', source)
        self.assertNotIn('git push', source)

    def test_alert_routes_preserve_notice_and_approved_correction_updates(self):
        source = self.read('location-alerts.yml')
        self.assertIn("workflows: ['Apply reviewed location']", source)
        update = (ROOT / '.github/workflows/update-csv-from-pdf.yml').read_text(encoding='utf-8')
        self.assertIn("run: python pdf_upload_outcome.py notify", update)
        self.assertIn("steps.pages_release.outcome == 'success'", update)
        self.assertIn("workflow_id: 'location-alerts.yml'", update)
        self.assertIn('  workflow_dispatch:', source)
        paths = source.split('    paths:', 1)[1].split('\n\npermissions:', 1)[0]
        self.assertIn('directory-release.json', paths)
        self.assertNotIn('trading-notices.json', paths)
        self.assertNotIn('expected_google_run_id', source)
        self.assertNotIn('validate_google_handoff.py', source)
        self.assertNotIn('map-health-status.json', source)
        self.assertNotIn('google-places-status.json', source)
        self.assertIn('validate_directory_release.py --allow-expired-evidence', source)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", source)
        self.assertIn('  contents: read', source)
        self.assertIn('  issues: write', source)
        self.assertNotIn('python apply_closed_reviews.py', source)
        self.assertNotIn('contents: write', source)
        self.assertNotIn('git add location-alert-state.json', source)
        self.assertNotIn('promote_checked_commit.py', source)
        self.assertIn('uncertain_resolution:', source)
        self.assertIn('confirm_sent', source)
        self.assertIn('confirm_not_sent', source)
        self.assertIn('--issue', Path(__file__).resolve().parents[1].joinpath('notify_location_review.py').read_text(encoding='utf-8'))
        self.assertNotIn('location-alert-state.json', source.split('name: Upload review report', 1)[1])

    def test_rejected_import_has_its_own_durable_issue(self):
        source = self.read('update-csv-from-pdf.yml')
        self.assertIn("const title = 'BassBeerMap update rejected'", source)
        self.assertIn('The previous published release is retained.', source)
        self.assertIn('name: Report rejected import', source)
        self.assertIn("if: failure() && steps.canonical_event.outputs.current != 'false'", source)

    def test_approved_location_homepage_alert_runs_even_if_directory_readback_fails(self):
        approval = self.read('approve-location.yml')
        block = approval.split('name: Send independent homepage alert', 1)[1].split('\n      - name:', 1)[0]
        self.assertIn("always() && !cancelled() && steps.pages_release.outputs.readback != ''", block)
        self.assertIn('continue-on-error: true', block)
        self.assertIn('run: python homepage_health.py', block)
        alerts = self.read('location-alerts.yml')
        self.assertIn("github.event.workflow_run.conclusion == 'success'", alerts)
        self.assertIn("steps.email.outputs.homepage_delivery != 'held'", alerts)

    def test_unchanged_source_routes_pdf_disputes_to_the_existing_notifier(self):
        source = self.read('update-csv-from-pdf.yml')
        scan = source.split('id: pdf_review', 1)[1].split('\n      - name:', 1)[0]
        dispatch = source.split('name: Dispatch owner review after same-source check', 1)[1].split('\n      - name:', 1)[0]
        self.assertIn("if: steps.import_plan.outputs.check_google == 'true'", scan)
        self.assertNotIn('trading-notices.json', scan)
        self.assertIn("queue.get('pdf_duplicate_reviews', {})", scan)
        self.assertIn("queue.get('pdf_postcode_reviews', {})", scan)
        self.assertIn("queue.get('pdf_identity_reviews', {})", scan)
        self.assertIn('bool(conflicts or postcodes or identities)', scan)
        self.assertIn("steps.source_fingerprint.outputs.unchanged == 'true' &&", dispatch)
        self.assertIn("steps.pdf_review.outputs.pending == 'true' ||", dispatch)
        self.assertIn("steps.publication.outputs.review_changed == 'true'", dispatch)
        self.assertIn("workflow_id: 'location-alerts.yml'", dispatch)
        self.assertNotIn("notify-published-pdf:", source)
        self.assertNotIn('  schedule:', self.read('location-alerts.yml'))

    def test_normal_release_publish_paths_are_import_and_reviewed_correction_only(self):
        import_workflow = self.read('update-csv-from-pdf.yml')
        correction_workflow = self.read('approve-location.yml')
        map_check = self.read('weekly-map-validation.yml')
        research = self.read('research-locations.yml')
        self.assertIn('Publish the complete validated release', import_workflow)
        self.assertIn('Publish the validated review', correction_workflow)
        self.assertIn('contents: read', map_check)
        self.assertNotIn('git push', map_check)
        self.assertNotIn('git push', research)


if __name__ == '__main__':
    unittest.main()
