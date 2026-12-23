"""Run the curated offline BassBeerMap business acceptance suite."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import ctypes  # Initialize the standard library bridge before disabling native calls.
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
BUSINESS = (
    ('Directory PDF and reimport', (
        ('Original PDF imports intact with stable listings and reviewed directions',
         'test_business_acceptance.Directory.test_original_pdf_round_trip'),
        ('Ambiguous rows are held while an unrelated good change proceeds',
         'test_pdf_duplicate_review.DuplicateImportTests.test_hold_known_withhold_new_and_publish_unrelated_changes_then_apply_review'),
        ('Incomplete extraction is rejected against the PDF printed total',
         'test_pdf_ingestion_guard.ParserRegressionTests.test_printed_total_rejects_an_incomplete_extraction'),
    )),
    ('Deliberate PDF submission', (
        ('Distinct uploads get receipts while replay and unchanged polls stay quiet',
         'test_business_acceptance.Upload.test_deliberate_upload_poll_replay_and_rejection'),
    )),
    ('Maps discrepancy intake and trading', (
        ('A discrepancy creates one bot issue and repeated evidence reuses it',
         'test_bass_maps_cases.CaseTests.test_create_repeat_preserve_and_changed_closed'),
        ('Changed evidence updates the original open issue and preserves its reply',
         'test_bass_maps_cases.CaseTests.test_changed_evidence_keeps_open_owner_decision'),
        ('Trading discrepancies stay in the trading review route',
         'test_bass_maps_cases.CaseTests.test_empty_repo_creates_named_case_and_routes_charles_separately'),
        ('An approved trading reply stages only the notice files',
         'test_venue_owner_worker.VenueWorkerTests.test_plain_trading_reply_with_fresh_named_evidence_stages_notice_only'),
    )),
    ('Exact named-panel pin review', (
        ('The current panel reaches one original issue, inbox decision and mail receipt',
         'test_bass_pin_review.PinReviewTests.test_current_panel_to_original_issue_inbox_and_email_without_repeat'),
        ('Only the original reply stages the checked pin, and exact readback closes the case',
         'test_bass_pin_review.PinReviewTests.test_protected_original_reply_stages_exact_pin_and_preserves_directory'),
        ('Legacy overlap and closed owner choices stay on the original thread',
         'test_bass_pin_review.PinReviewTests.test_closed_owner_choice_and_open_legacy_thread_reuse'),
        ('An approved link and its follow-up pin decision share the original issue',
         'test_bass_pin_review.PinReviewTests.test_link_readback_prioritizes_pin_on_the_same_issue'),
        ('The 34 highlights retain unverified results in retrospective coverage',
         'test_bass_pin_review.PinReviewTests.test_unverified_results_stay_in_retrospective_coverage'),
        ('A bound duplicate pair gets one question and repeats quietly',
         'test_bass_pin_review.PinReviewTests.test_bound_pair_gets_one_question'),
        ('Co-location alone does not trigger a duplicate investigation',
         'test_bass_pin_review.PinReviewTests.test_duplicate_detection_requires_business_evidence_beyond_colocation'),
        ('The boundary is strictly over 10 metres and missing evidence holds the original question',
         'test_bass_pin_review.PinReviewTests.test_exact_boundary_and_missing_panel_after_question'),
        ('A lost create receipt recovers the anchor on the existing issue',
         'test_bass_pin_review.PinReviewTests.test_lost_create_receipt_recovers_anchor'),
        ('Current highlights, catalogue rotation and bounded retry survive a checkpoint',
         'test_bass_pin_review.PinReviewTests.test_catalogue_coverage_and_bounded_retry'),
        ('Production selectors bind the owner or the verified PDF caller on main',
         'test_bass_pin_review.PinReviewTests.test_trusted_owner_selectors_and_pdf_caller'),
    )),
    ('Evidence and owner contact', (
        ('Two scheduled checks can settle on evidence alone without asking the owner',
         'test_bass_maps_owner.MapsOwnerTests.test_no_checked_correction_closes_on_evidence_without_owner_authority'),
        ('Ambiguous, unavailable and conflicting Google panels keep the original case held',
         'test_bass_maps_owner.MapsOwnerTests.test_ambiguous_provider_failure_and_material_panel_conflict_stay_distinct'),
        ('A closed evidence-only case accepts a safe retry and repeats quietly on the original thread',
         'test_bass_maps_owner.MapsOwnerTests.test_closed_evidence_reassessment_holds_on_failure_and_replays_unchanged'),
        ('An outward postcode keeps the case open while full readback is missing',
         'test_bass_maps_owner.MapsOwnerTests.test_partial_bench_panel_holds_without_full_readback_or_publication_authority'),
        ('Locality, spelling and supplemental street information leave visitor directions in place',
         'test_bass_maps_owner.MapsOwnerTests.test_locality_only_cosmetic_street_and_street_expansion_need_no_question'),
        ('Two completed checks leave an unconfirmed building observation open without an owner question',
         'test_bass_maps_owner.MapsOwnerTests.test_two_checks_do_not_finish_an_ambiguous_building_without_confirming_it'),
        ('Technical failure leaves the decision open and material disagreement has a retry limit',
         'test_bass_maps_owner.MapsOwnerTests.test_superseded_payload_and_bounded_retry_after_evidence_failure'),
        ('Scheduled rechecks catch up and count completed visits rather than technical failures',
         'test_bass_maps_cases.CaseTests.test_two_targeted_events_reconciled_with_the_same_completed_audit'),
        ('One single-field proposal reaches the final SMTP stub and replay stays quiet',
         'test_business_acceptance.OwnerJourney.test_single_field_notice_reaches_transport_once'),
        ('Unauthorised and edited replies cannot settle the field',
         'test_bass_maps_owner.MapsOwnerTests.test_one_specific_question_and_only_a_new_unedited_owner_reply'),
        ('Stale approval cannot apply a changed or unverified proposal',
         'test_bass_maps_owner.MapsOwnerTests.test_stale_approve_cannot_use_a_changed_or_unverified_postal_proposal'),
    )),
    ('Owner disposition and public verification', (
        ('The authenticated original reply survives a clarification and replay',
         'test_bass_maps_owner.MapsOwnerTests.test_replay_dispatch_records_the_original_reply_once_after_the_clarification'),
        ('The supported correction goes through the protected stage and scoped promotion',
         'test_bass_maps_owner.MapsOwnerTests.test_existing_ticket_checked_notice_and_explicit_correction_protected_readback'),
        ('Google-only approval stages the exact named link and a changed panel holds the approval',
         'test_bass_maps_owner.MapsOwnerTests.test_google_only_link_approval_stages_exact_link_and_rejects_panel_drift'),
        ('A changed house number asks once and approval revalidates the exact directions-only proposal',
         'test_bass_maps_owner.MapsOwnerTests.test_salop_house_number_question_and_exact_single_field_revalidation'),
        ('A mismatched public asset keeps the same issue open until exact readback',
         'test_business_acceptance.OwnerJourney.test_exact_assets_gate_closure_and_replay'),
        ('A failed rendered readback leaves the original approval and issue open',
         'test_bass_maps_owner.MapsOwnerTests.test_failed_rendered_readbacks_keep_the_original_approval'),
    )),
    ('Windows scheduler and GitHub recovery', (
        ('A catch-up claims one slot, suppresses duplicates and deduplicates failure alerts',
         'test_business_acceptance.Scheduler.test_missed_start_duplicate_and_failure_alert'),
        ('Health finds missing runs, partial evidence and expired pending receipts',
         'test_windows_maps.WindowsMapsTest.test_health_catches_missing_slot_and_partial_browser'),
        ('A pending consumer keeps the original deadline and earlier failure evidence',
         'test_windows_maps.WindowsMapsTest.test_pending_deadline_and_preceding_attempt_failure_are_retained'),
        ('A lost dispatch and partial run recover against verified GitHub run receipts',
         'test_bass_maps_cases.CaseTests.test_lost_dispatch_and_partial_receipt_retries_with_run_ids'),
        ('A lost issue-create response recovers the original without duplicate writes',
         'test_bass_maps_cases.CaseTests.test_reconcile_lost_issue_create'),
    )),
    ('Acceptance runner safeguards', (
        ('Failing, skipped, missing, zero and errored cases cannot report green',
         'test_bass_acceptance_runner.Runner.test_failure_modes'),
        ('Offline policy rejects I/O attempts even if the code catches the exception',
         'test_bass_acceptance_runner.Runner.test_guard_records_blocked_attempts'),
        ('Requested inventory failures stay visible without leaking supplied data',
         'test_bass_acceptance_runner.Runner.test_inventory_status_and_redaction'),
    )),
)

LIVE = (
    'Natural Windows trigger and consumer tied to the same fresh audit and GitHub evidence',
    'Natural trigger and catch-up after reboot/logon',
    'Post-upgrade scheduled run with state and receipt continuity',
    'Actual inbox delivery and authorised single-field correction and closure, checked on mobile and desktop',
    'Real venue and evidence coverage across scheduled rotations',
)


class OfflineViolation(RuntimeError):
    pass


class OfflineGuard:
    """Audit Python I/O for trusted tests and remember attempts swallowed by callers."""

    process = {'subprocess.Popen', '_winapi.CreateProcess', 'os.system', 'os.exec',
               'os.posix_spawn', 'os.spawn', 'os.fork', 'os.forkpty', 'os.startfile', 'os.startfile/2'}
    mutations = {'os.chdir': (0, None), 'os.mkdir': (0, 2), 'os.remove': (0, 1),
                 'os.rmdir': (0, 1), 'os.chmod': (0, 2), 'os.chown': (0, 3),
                 'os.utime': (0, 3), 'os.truncate': (0, None)}
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def __init__(self, scratch):
        self.scratch = scratch.resolve()
        self.active = True
        self.blocked = 0
        self.last_event = None
        self.descriptors = {}
        self.os_open = os.open

    def deny(self, event):
        self.blocked += 1
        self.last_event = event
        raise OfflineViolation('Offline acceptance policy blocked an I/O operation')

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        descriptor = self.os_open(path, flags, mode, dir_fd=dir_fd)
        # Atomic writers reopen the descriptor returned by mkstemp via fdopen.
        if flags & self.write_flags:
            self.descriptors[descriptor] = os.fstat(descriptor)
        return descriptor

    def check_write(self, event, path, dir_fd=None):
        if isinstance(path, int):
            previous = self.descriptors.get(path)
            if previous is None or not os.path.samestat(previous, os.fstat(path)):
                self.deny(event)
            return
        location = Path(os.fsdecode(path))
        if dir_fd not in (None, -1) and not location.is_absolute():
            location = Path(os.readlink(f'/proc/self/fd/{dir_fd}')) / location
        if not location.resolve().is_relative_to(self.scratch):
            self.deny(event)

    def __call__(self, event, args):
        if not self.active:
            return
        if (event.startswith(('socket.', 'ctypes.dl', 'winreg.')) or event in self.process
                or event in {'os.symlink', 'ctypes.call_function'}):
            self.deny(event)
        if event == 'open':
            path, _, flags = args
            if flags & self.write_flags and path != os.devnull:
                self.check_write(event, path)
        elif event in self.mutations:
            path, fd = self.mutations[event]
            self.check_write(event, args[path], args[fd] if fd is not None else None)
        elif event in {'os.rename', 'os.link'}:
            self.check_write(event, args[0], args[2])
            self.check_write(event, args[1], args[3])


class Quiet:
    def write(self, value):
        return len(value)

    def flush(self):
        pass


class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.passed = 0
        self.problems = []

    def addSuccess(self, test):
        self.passed += 1

    def problem(self, kind, err=None):
        # Keep exception messages, assertion diffs, skip reasons and test output private.
        if err:
            tb = err[2]
            location = ''
            while tb:
                path = Path(tb.tb_frame.f_code.co_filename)
                if path.is_absolute() and path.is_relative_to(ROOT) and path != Path(__file__):
                    location = f'{path.relative_to(ROOT).as_posix()}:{tb.tb_lineno}'
                tb = tb.tb_next
            kind = f'{kind} ({err[0].__name__}{", " + location if location else ""})'
        if kind not in self.problems:
            self.problems.append(kind)

    def addError(self, test, err):
        self.problem('error', err)

    def addFailure(self, test, err):
        self.problem('assertion failed', err)

    def addSkip(self, test, reason):
        self.problem('unexpected skip')

    def addExpectedFailure(self, test, err):
        self.problem('expected failure', err)

    def addUnexpectedSuccess(self, test):
        self.problem('unexpected success')

    def addSubTest(self, test, subtest, err):
        if err:
            kind = 'subtest assertion failed' if issubclass(err[0], test.failureException) else 'subtest error'
            self.problem(kind, err)


def run_case(label, test_id, guard):
    result = Result()
    before = guard.blocked
    with redirect_stdout(Quiet()), redirect_stderr(Quiet()):
        try:
            loader = unittest.TestLoader()
            suite = loader.loadTestsFromName(test_id)
            if loader.errors or suite.countTestCases() != 1:
                result.problem('missing or invalid test ID')
            elif not isinstance(suite, unittest.TestSuite):
                result.problem('invalid test suite')
            else:
                suite.run(result)
        except (Exception, SystemExit):
            result.problem('runner error', sys.exc_info())
    if guard.blocked != before:
        result.problem('blocked I/O attempt')
        if guard.last_event:
            result.problem(guard.last_event)
    if not result.problems and (result.testsRun != 1 or result.passed != 1):
        result.problem('no single successful test')
    return dict(description=label, test=test_id, status='FAIL' if result.problems else 'PASS',
                executed=result.testsRun, problems=result.problems)


def inventory(issues, comments, guard):
    if issues is None and comments is None:
        return dict(status='NOT_REQUESTED', cases=[])
    try:
        if issues is None or comments is None:
            return dict(status='UNAVAILABLE', reason='Supply both --issues and --comments.', cases=[])
        paths = []
        for path in (issues, comments):
            if path.anchor.startswith(('\\\\', '//')):
                raise ValueError
            path = path.resolve(strict=True)
            if path.anchor.startswith(('\\\\', '//')) or not path.is_file():
                raise ValueError
            paths.append(path)
    except (OSError, ValueError, RuntimeError):
        return dict(status='UNAVAILABLE', reason='Supply two readable local fixture files.', cases=[])
    with redirect_stdout(Quiet()), redirect_stderr(Quiet()):
        try:
            from tests.rehearse_maps_inventory import ProductionInventoryRehearsal, load_fixture

            load_fixture(*paths)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return dict(status='UNAVAILABLE', reason='The inventory pair could not be loaded.', cases=[])
        except (Exception, SystemExit):
            return dict(status='FAIL', reason='The inventory rehearsal could not be loaded.', cases=[])
    selected = (
        ('One-issue reconciliation and replay preserve the captured original inventory',
         'test_inventory_then_one_issue_reconciliation_and_repeat_noop'),
        ('Changed inventory, missing receipt and untrusted evidence hold',
         'test_changed_inventory_missing_receipt_and_untrusted_evidence_hold'),
        ('A closure retry does not duplicate the disposition comment',
         'test_retry_after_recording_the_disposition_does_not_repeat_the_comment'),
    )
    prefix = f'{ProductionInventoryRehearsal.__module__}.{ProductionInventoryRehearsal.__name__}'
    with patch.multiple(ProductionInventoryRehearsal, issues_path=paths[0], comments_path=paths[1]):
        cases = [run_case(label, f'{prefix}.{name}', guard) for label, name in selected]
    return dict(status='PASS' if all(case['status'] == 'PASS' for case in cases) else 'FAIL', cases=cases)


def isolated_environment(scratch):
    keep = {key: value for key, value in os.environ.items() if key.upper() in {'SYSTEMROOT', 'WINDIR', 'LANG', 'LC_ALL'}}
    local = dict.fromkeys(('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA',
                           'TEMP', 'TMP', 'TMPDIR', 'PATH'), str(scratch))
    return dict(keep, **local)


def report_for(groups, captured):
    cases = [case for group in groups for case in group['cases']]
    count = sum(case['executed'] for case in cases)
    passed = sum(case['status'] == 'PASS' for case in cases)
    core = 'PASS' if cases and passed == len(cases) and count == len(cases) else 'FAIL'
    return dict(status='PASS' if core == 'PASS' and captured['status'] in ('PASS', 'NOT_REQUESTED') else 'FAIL',
                offline=dict(status=core, executed=count, passed=passed, total=len(cases), groups=groups),
                inventory=captured, live=dict(status='OUTSTANDING', checks=LIVE))


def print_report(report):
    offline = report['offline']
    print(f"Offline acceptance {report['status']} | Core {offline['status']} ({offline['passed']}/{offline['total']})")
    if 'reason' in offline:
        print('  ' + offline['reason'])
    for group in offline['groups']:
        print(f"\n{group['requirement']}")
        print_cases(group['cases'])
    captured = report['inventory']
    print('\nCaptured inventory ' + captured['status'].replace('_', ' '))
    if 'reason' in captured:
        print('  ' + captured['reason'])
    print_cases(captured['cases'])
    print('\nLive-only signoff OUTSTANDING')
    for check in report['live']['checks']:
        print('  - ' + check)


def print_cases(cases):
    for case in cases:
        print(f"  {case['status']}  {case['description']}")
        if case['problems']:
            print(f"        {case['test']} | {', '.join(case['problems'])}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true', help='Write a JSON report to stdout.')
    parser.add_argument('--issues', type=Path, help='Local captured issues JSON.')
    parser.add_argument('--comments', type=Path, help='Local captured comments JSON.')
    args = parser.parse_args(argv)
    for key in ('issues', 'comments'):
        path = getattr(args, key)
        if path is not None:
            setattr(args, key, path.absolute())

    sys.dont_write_bytecode = True
    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    starting_dir = Path.cwd()
    groups, captured = [], dict(status='NOT_REQUESTED', cases=[])
    if args.issues is not None or args.comments is not None:
        captured = dict(status='UNAVAILABLE', reason='The suite could not run the requested rehearsal.', cases=[])
    isolation_error = False
    try:
        with tempfile.TemporaryDirectory(prefix='bass-acceptance-', dir=ROOT / 'tests') as folder:
            scratch = Path(folder).resolve()
            guard = OfflineGuard(scratch)
            sys.addaudithook(guard)
            try:
                os.chdir(scratch)
                with patch.dict(os.environ, isolated_environment(scratch), clear=True), \
                        patch.object(tempfile, 'tempdir', folder), patch.object(os, 'open', guard.open), \
                        patch.object(urllib.request, 'getproxies', return_value={}):
                    groups = [dict(requirement=requirement, cases=[run_case(label, name, guard) for label, name in cases])
                              for requirement, cases in BUSINESS]
                    captured = inventory(args.issues, args.comments, guard)
            finally:
                guard.active = False
                os.chdir(starting_dir)
    except OSError:
        isolation_error = True
    report = report_for(groups, captured)
    if isolation_error:
        report['status'] = report['offline']['status'] = 'FAIL'
        report['offline']['reason'] = 'Could not create, use or clean up the isolated workspace.'
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)
    return int(report['status'] == 'FAIL')


if __name__ == '__main__':
    raise SystemExit(main())
