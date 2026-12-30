"""Production entry point and bounded coverage for the exact-panel pin review."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from http.client import IncompleteRead
from itertools import islice
import json
import os
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from bass_maps_cases import HEX, REPO, SHA, VENUE, matches
from bass_maps_lifecycle import MAX_ATTEMPTS
from bass_maps_owner import evidence_problem
from bass_pin_review import (DELIVERY_RETRY, RETRYABLE, VISITOR_HOLD, PinCases, compare, duplicate_leads,
                             proposal_for, verify_within)
from hermes_google_audit import validate_inputs
from pin_review_clock import WORKFLOW_PATH, app_actor, daily_slot
from pin_review_reads import retry_delay
from promote_checked_commit import git
from venue_inbox import InboxGitHub
from venue_owner_evidence import Evidence
from venue_owner_intent import OWNER_ID
from venue_owner_maps import MapsHold
from venue_owner_workflow import workflow_at
from venue_review_cases import owner_user


REVIEW = WORKFLOW_PATH
IMPORT = '.github/workflows/update-csv-from-pdf.yml'
MAIN = 'refs/heads/main'
DRY_MODES = {'dry-run', 'repeat'}
DAILY_SLOTS = 16
RETRY_SLOTS = 4
PRIORITY_SLOTS = 60
SCAN_SECONDS = 12 * 60
WORKERS = 3
MAX_TRIES = MAX_ATTEMPTS


def request(env, event, *, now=None):
    repository = event.get('repository') or {}
    if (env.get('GITHUB_ACTIONS') != 'true' or env.get('GITHUB_REPOSITORY') != REPO
            or env.get('GITHUB_REF') != MAIN or repository.get('full_name') != REPO
            or repository.get('default_branch') != 'main'
            or not owner_user(repository.get('owner') or {}, REPO.split('/')[0], OWNER_ID)):
        raise ValueError('untrusted_pin_review_context')
    workflow = env.get('PIN_TRIGGER_WORKFLOW_REF')
    trigger = env.get('GITHUB_EVENT_NAME')
    pdf = env.get('PIN_IMPORT_PDF', '')
    release = env.get('PIN_IMPORT_RELEASE', '')
    enabled = env.get('PIN_AUTOMATION_ENABLED') == '1'
    if workflow == f'{REPO}/{IMPORT}@{MAIN}':
        if enabled and trigger in ('schedule', 'push', 'workflow_dispatch') and matches(pdf, HEX) and matches(release, HEX):
            return 'import', '', pdf, release
    elif workflow == f'{REPO}/{REVIEW}@{MAIN}' and not (pdf or release):
        if (trigger == 'workflow_dispatch' and event.get('ref') in ('main', MAIN)
                and env.get('GITHUB_RUN_ATTEMPT') == '1'):
            inputs = event.get('inputs') or {}
            if not isinstance(inputs, dict):
                raise ValueError('invalid_pin_review_inputs')
            mode, venue = inputs.get('mode'), inputs.get('venue', '')
            sender = event.get('sender') or {}
            if (mode == 'daily' and enabled and venue == '' and set(inputs) <= {'mode', 'venue', 'daily_slot'}
                    and app_actor(sender) and env.get('GITHUB_ACTOR_ID') == str(sender['id'])
                    and env.get('GITHUB_ACTOR') == sender['login']):
                slot = daily_slot((now or datetime.now(timezone.utc)).astimezone(ZoneInfo('Europe/London')))
                if slot and inputs.get('daily_slot') == slot:
                    return 'daily', '', '', ''
            if (set(inputs) <= {'mode', 'venue', 'daily_slot'} and inputs.get('daily_slot', '') == ''
                    and env.get('GITHUB_ACTOR_ID') == str(OWNER_ID)
                    and owner_user(sender, REPO.split('/')[0], OWNER_ID)
                    and (mode == 'pilot' and matches(venue, VENUE)
                         or mode == 'retrospective' and venue == ''
                         or mode in DRY_MODES and (venue == '' or matches(venue, VENUE)))):
                return mode, venue, '', ''
    raise ValueError('untrusted_or_invalid_pin_review_selection')


def empty_progress(pdf):
    return dict(pdf=pdf, cursor='', priority=[], retry={}, daily='')


def load_progress(path, pdf, venues, day):
    """Accept scheduling hints only. Case authority always comes from live GitHub and Pages."""
    if not path.is_file():
        return empty_progress(pdf)
    if path.stat().st_size > 200_000:
        raise ValueError('pin_coverage_state_too_large')
    state = json.loads(path.read_bytes())
    if (not isinstance(state, dict) or state.keys() != empty_progress(pdf).keys()
            or not matches(state['pdf'], HEX) or state['cursor'] and not matches(state['cursor'], VENUE)
            or not isinstance(state['priority'], list)
            or len(state['priority']) > 5000 or not all(matches(venue, VENUE) for venue in state['priority'])
            or not isinstance(state['retry'], dict) or len(state['retry']) > 5000
            or state['daily'] and date.fromisoformat(state['daily']) > day):
        raise ValueError('invalid_pin_coverage_state')
    for venue, entry in state['retry'].items():
        if (not matches(venue, VENUE) or not isinstance(entry, list) or len(entry) not in (2, 3)
                or type(entry[0]) is not int or not 1 <= entry[0] < MAX_TRIES
                or len(entry) == 3 and not matches(entry[2], HEX)
                or not day - timedelta(days=90) <= date.fromisoformat(entry[1]) <= day + timedelta(days=2)):
            raise ValueError('invalid_pin_coverage_retry')
    state['retry'] = {venue: entry for venue, entry in state['retry'].items() if venue in venues}
    if state['pdf'] != pdf:
        state.update(pdf=pdf, priority=[])
    return state


def select(bundle, progress, mode, venue, day, *, investigations=None):
    ids = sorted(row['venue_id'] for row in bundle['rows'])
    if venue:
        if venue not in ids:
            raise ValueError('venue_not_in_current_release')
        return [venue], []
    highlighted = [identifier for identifier in ids if bundle['locations'][identifier].get('new_or_returning') is True]
    if mode in DRY_MODES | {'retrospective'}:
        return highlighted, []
    held, named, pairs = investigations or (set(), {}, {})
    priority = [identifier for identifier in highlighted if identifier not in progress['priority'] and identifier not in held]
    if mode == 'import':
        return priority, []
    if progress['daily'] == day.isoformat():
        return [], []
    # A missed day leaves the cursor in place. Insertions and removals use
    # lexical order and are also reached after the cursor wraps.
    ready = [(0 if len(entry) == 3 else 1, entry[1], (identifier,))
             for identifier, entry in progress['retry'].items()
             if entry[1] <= day.isoformat() and identifier not in priority and identifier not in held]
    investigations_due = [((venue,), cohort, record) for venue, cohort, record in named.values()]
    investigations_due.extend(pairs.values())
    ready.extend((1, record['day'] if record else '', group)
                 for group, cohort, record in investigations_due if cohort == 'due')
    retries = []
    for _, _, group in sorted(ready):
        if len(group) <= RETRY_SLOTS - len(retries) and set(group).isdisjoint(retries):
            retries.extend(group)
    first = priority[:PRIORITY_SLOTS] + retries
    rotation = [i for i in ids if i > progress['cursor']] + [i for i in ids if i <= progress['cursor']]
    # The current edition already has an independent pass for every highlight.
    skip = set(first) | set(highlighted) | held
    rotated = [identifier for identifier in rotation if identifier not in skip][:DAILY_SLOTS]
    return first + rotated, rotated


def checkpoint(state, bundle, selected, rotated, results, mode, day):
    if mode not in {'import', 'retrospective', 'daily', 'pilot'}:
        return
    recorded = set(state['priority'])
    for venue in selected:
        result = results[venue]
        status = result['status']
        if status == 'unreached':
            continue
        previous = state['retry'].get(venue, [0, ''])
        previous_binding = previous[2] if len(previous) == 3 else None
        delivery = result.get('delivery_binding') if result.get('retry') else None
        if mode == 'pilot' and not (previous_binding or delivery):
            continue
        if mode != 'pilot' and bundle['locations'][venue].get('new_or_returning'):
            recorded.add(venue)
        if result.get('journal_retry'):
            state['retry'].pop(venue, None)
            continue
        if status in RETRYABLE or result.get('retry'):
            attempts = (0 if delivery and delivery != previous_binding else previous[0]) + 1
            if attempts < MAX_TRIES:
                binding = delivery or previous_binding
                state['retry'][venue] = [attempts, (day + timedelta(days=1)).isoformat(), *([binding] if binding else [])]
                continue
        state['retry'].pop(venue, None)
    state['priority'] = sorted(recorded)
    for venue in rotated:
        if results[venue]['status'] == 'unreached':
            break
        state['cursor'] = venue
    if mode == 'daily':
        state['daily'] = day.isoformat()


def scan(workflow, selected, evidence, *, verify_existing=(), clock=monotonic):
    deadline = clock() + SCAN_SECONDS
    rows = {row['venue_id']: row for row in workflow.bundle['rows']}
    locations, registry = workflow.bundle['locations'], workflow.registry

    def observe(venue):
        if clock() >= deadline:
            return {'status': 'unreached', 'metres': None}
        row, location, entry = rows[venue], locations[venue], registry['venues'][venue]
        result = compare(evidence, row, location, entry, registry)
        if result['status'] == 'gap':
            result['proposal'] = proposal_for(workflow, row, location, result['panel'])
            if result['proposal'][2] == VISITOR_HOLD:
                result['retry'] = True
        elif result['status'] == 'within' and venue in verify_existing and location.get('google_listing'):
            try:
                verify_within(workflow, row, location, result['panel'])
            except MapsHold as error:
                problem = evidence_problem(result['panel']['cid'], error)
                result.update(status=problem['kind'], problem=problem)
        return result

    with ThreadPoolExecutor(max_workers=WORKERS) as workers:
        return dict(zip(selected, workers.map(observe, selected)))


def with_link_followups(cases, selected):
    extra = list(islice((venue for venue in cases.link_followups() if venue not in selected), RETRY_SLOTS))
    return extra + selected


def run(workflow, identity, selected, *, mode, evidence, allow_mail=False, deliveries=None,
        day=None, cases=None, investigations=None):
    if not selected and (mode != 'daily' or cases is None):
        return {}, []
    if not workflow.public():
        raise ValueError('current_main_is_not_verified_on_pages')
    cases = cases or PinCases(workflow, identity, write=mode not in DRY_MODES, allow_mail=allow_mail)
    if mode == 'daily':
        selected = with_link_followups(cases, selected)
    verify_existing = {venue for (venue, kind), numbers in cases.index.items()
                       if kind == 'named-listing' and any(cases.issues[number]['state'] == 'open' for number in numbers)}
    results = scan(workflow, selected, evidence, verify_existing=verify_existing)
    workflow.assert_main()
    duplicate_ids = {venue for pair, numbers in cases.pair_claims.items()
                     if any(cases.issues[number]['state'] == 'open' for number in numbers) for venue in pair}
    duplicate_reports = []
    pairs = investigations[2] if investigations else {}
    checked_pairs = set()
    leads = duplicate_leads(workflow.bundle, workflow.registry, results)
    for number, (pair, cohort, _) in sorted(pairs.items()):
        if mode != 'daily' or cohort != 'due' or not set(pair) <= results.keys() or set(pair) & checked_pairs:
            continue
        checked_pairs.update(pair)
        try:
            disposition = cases.recheck_pair(number, pair, results, day)
            if (disposition == 'duplicate-investigating' and leads.get(pair)
                    and all(results[venue]['status'] != 'unreached' for venue in pair)):
                cases.duplicate(pair, leads[pair])
        except (OSError, ValueError, RuntimeError):
            disposition = 'duplicate-write-held'
        duplicate_reports.append(dict(venues=pair, issue=number, disposition=disposition))
    for pair, evidence_items in sorted(leads.items()):
        if set(pair).isdisjoint(selected):
            continue
        duplicate_ids.update(pair)
        if mode == 'daily' and pair in cases.pair_claims:
            continue
        try:
            number, disposition = cases.duplicate(pair, evidence_items)
        except (OSError, ValueError, RuntimeError):
            number, disposition = None, 'duplicate-write-held'
            for venue in set(pair).intersection(selected):
                results[venue]['retry'] = True
        duplicate_reports.append(dict(venues=pair, issue=number, disposition=disposition))
    targeted = len(selected) == 1 and (mode == 'pilot' or mode in DRY_MODES)
    for venue, result in results.items():
        if result['status'] == 'unreached':
            continue
        try:
            number, disposition = cases.named(venue, result, venue in duplicate_ids,
                                               delivery=(deliveries or {}).get(venue), day=day,
                                               scheduled=mode in ('import', 'daily') and day is not None,
                                               targeted=targeted)
        except (OSError, ValueError, RuntimeError) as error:
            number, disposition = None, 'case-write-held'
            result['retry'] = True
            result['failure'] = type(error).__name__
        result.update(issue=number, disposition=disposition)
        if (not result.get('delivery_binding') and
                ((investigations and venue in investigations[0]) or (number and disposition == 'investigating'))):
            result['journal_retry'] = True
        if disposition in DELIVERY_RETRY:
            result['retry'] = True
    workflow.assert_main()
    return results, duplicate_reports


REPORT_OUTCOMES = {
    'accepted', 'already-accepted', 'awaiting-public-readback', 'awaiting-readback', 'case-anchor-held',
    'case-identity-held', 'case-write-held', 'closed', 'closed-preserved', 'delivery-pending',
    'delivery-readback-unconfirmed', 'duplicate-already-recorded',
    'duplicate-case-identity-held', 'duplicate-investigating', 'duplicate-investigation', 'duplicate-write-held',
    'failed-pre-send', 'held-question', 'investigating', 'legacy-case-preserved', 'legacy-question-preserved',
    'investigation-held',
    'no-case', 'no-owner-decision-needed', 'owner-history-preserved', 'owner-question', 'readback-preserved',
    'recorded-lead', 'reopened', 'reply-preserved', 'superseded', 'uncertain', 'unchanged', 'unchanged-held-question',
    'would-ask-maps_link', 'would-ask-maps_point', 'would-close', 'would-hold-question', 'would-open-duplicate',
    'would-open-investigation', 'would-record-duplicate-evidence', 'would-record-investigation', 'would-record-lead',
    'would-recover-anchor', 'would-reopen', 'would-restore-original-question', 'would-retry-mail',
}
REPORT_REASONS = {
    'discovered-panel-uses-a-variant-name': 'variant-name',
    'google-primary-ambiguous-building-panel': 'building-panel',
    'google-primary-ambiguous-direct-cid-reopen-mismatch': 'cid-reopen-mismatch',
    'google-primary-ambiguous-identity-already-bound-to-another-venue': 'cid-already-bound',
    'google-primary-ambiguous-multiple-or-truncated-search-results': 'multiple-search-results',
    'google-primary-ambiguous-venue-name-or-premises-unmatched': 'identity-unmatched',
    'google-primary-technical-browser-unavailable': 'browser-unavailable',
    'google-primary-technical-chromedriver-unavailable': 'chromedriver-unavailable',
    'google-primary-technical-provider-blocked': 'provider-blocked',
    'google-primary-technical-selenium-unavailable': 'selenium-unavailable',
}


def report_token(value, allowed):
    return value if type(value) is str and value in allowed else None


def report_venue(venue):
    return venue if matches(venue, VENUE) else 'unknown'


def report_fields(result):
    outcome = result.get('disposition')
    issue = result.get('issue')
    return dict(outcome=report_token(outcome, REPORT_OUTCOMES),
                issue=issue if type(issue) is int and 0 < issue < 10**20 else None)


def summarize(path, identity, pdf, mode, results, pairs):
    mode = report_token(mode, DRY_MODES | {'daily', 'import', 'pilot', 'retrospective'}) or 'unknown'
    selected = len(results)
    release = identity.get('release_id')
    source = identity.get('source_commit')
    lines = [f'## Maps pin review · {mode}', '',
             f'Current release `{release if matches(release, HEX) else "unknown"}` '
             f'at `{source if matches(source, SHA) else "unknown"}`.',
             f'PDF SHA-256 `{pdf if matches(pdf, HEX) else "unknown"}`. Selected {selected}.', '',
             '| Venue ID | Panel comparison | Distance (m) | Case outcome | Issue | Detail |',
             '| --- | --- | ---: | --- | --- | --- |']

    def log(record, **fields):
        print('PIN_REVIEW ' + json.dumps(dict(record=record, mode=mode, selected=selected, **fields),
                                         sort_keys=True, separators=(',', ':'), allow_nan=False))

    log('selection')
    for venue, result in sorted(results.items(), key=lambda item: report_venue(item[0])):
        status = report_token(result.get('status'), RETRYABLE | {'partial', 'gap', 'within', 'ambiguous'}) or 'unknown'
        delta = result.get('metres')
        delta = delta if type(delta) in (int, float) and 0 <= delta <= 21_000_000 else None
        fields = report_fields(result)
        raw_reason = (result.get('problem') or {}).get('reason')
        reason = REPORT_REASONS.get(report_token(raw_reason, REPORT_REASONS))
        proposal = result.get('proposal')
        proposed = None
        if proposal and fields['outcome'] in {'accepted', 'already-accepted', 'awaiting-public-readback', *DELIVERY_RETRY,
                                              'owner-question', 'uncertain', 'would-retry-mail',
                                              'would-ask-maps_link', 'would-ask-maps_point'}:
            proposed = report_token(proposal[0], {'maps_point', 'maps_link'})
        if result.get('failure'):
            reason = 'case-write-failed'
        elif proposal and proposal[2]:
            reason = 'visitor-link-unverified' if proposal[2] == VISITOR_HOLD else 'proposal-held'
        elif reason is None:
            reason = {'ambiguous': 'identity-unconfirmed', 'partial': 'partial-address', 'technical': 'panel-check-failed',
                      'unavailable': 'panel-unavailable', 'unreached': 'scan-budget'}.get(status)
        venue = report_venue(venue)
        log('venue', venue=venue, status=status, metres=delta, proposed_field=proposed, reason=reason, **fields)
        lines.append(f'| `{venue}` | {status} | {f"{delta:.2f}" if delta is not None else ""} | '
                     f'{fields["outcome"] or ""} | {fields["issue"] or ""} | {proposed or reason or ""} |')
    if pairs:
        lines.extend(['', 'Possible duplicate pairs', ''])
        for pair in sorted(pairs, key=lambda item: sorted(map(report_venue, item['venues']))):
            left, right = sorted(map(report_venue, pair['venues']))
            fields = report_fields(pair)
            log('pair', venues=[left, right], status='duplicate', metres=None, proposed_field=None,
                reason='possible-duplicate', **fields)
            lines.append(f'- `{left}` and `{right}` · {fields["outcome"] or ""} {fields["issue"] or ""}')
    with path.open('a', encoding='utf-8') as stream:
        stream.write('\n'.join(lines) + '\n')


class DailyPinGitHub(InboxGitHub):
    """Retry individual daily-review reads using one budget for the run."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.retries_left = 8
        self.read_exhaustion = None

    def _json(self, url, method, payload):
        if method != 'GET' or payload is not None:
            return super()._json(url, method, payload)
        for attempt in range(3):
            try:
                return super()._json(url, method, payload)
            except (OSError, IncompleteRead) as error:
                delay = retry_delay(error)
                if delay is None:
                    raise
                if attempt == 2 or not self.retries_left:
                    cause = f'http_{error.code}' if isinstance(error, HTTPError) else 'connection'
                    self.read_exhaustion = f'pin_github_read_retries_exhausted_{cause}'
                    raise OSError(self.read_exhaustion) from None
                self.retries_left -= 1
                sleep(max(2 ** attempt, delay))

    def request(self, method, endpoint, payload=None):
        result = super().request(method, endpoint, payload)
        if method == 'GET' and '?' in endpoint and (
                not isinstance(result, list) or any(not isinstance(item, dict) for item in result)):
            raise ValueError('invalid_pin_github_page')
        return result


def main(env=os.environ):
    event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_bytes())
    started = datetime.now(timezone.utc)
    mode, venue, expected_pdf, expected_release = request(env, event, now=started)
    api = (DailyPinGitHub if mode == 'daily' else InboxGitHub)(env['GH_TOKEN'])
    head = git('rev-parse', 'HEAD')
    workflow = workflow_at(api, head)
    workflow.assert_main()
    validate_inputs(workflow.bundle, workflow.registry)
    pdf = sha256((workflow.root / 'latest-bass-directory.pdf').read_bytes()).hexdigest()
    if expected_pdf and expected_pdf != pdf:
        raise ValueError('import_pdf_no_longer_current')
    if expected_release and sha256((workflow.root / 'directory-release.json').read_bytes()).hexdigest() != expected_release:
        raise ValueError('import_release_no_longer_current')
    identity = dict(source_commit=head, release_id=workflow.bundle['release_id'])
    day = started.date() if mode == 'daily' else datetime.now(timezone.utc).date()
    progress_path = Path(env['PIN_PROGRESS'])
    venues = workflow.bundle['locations']
    use_progress = mode in {'daily', 'import', 'retrospective', 'pilot'}
    progress = load_progress(progress_path, pdf, venues, day) if use_progress else empty_progress(pdf)
    allow_mail = mode not in DRY_MODES and env.get('PIN_OWNER_EMAIL') == '1'
    cases = investigations = None
    if mode in ('daily', 'import') and not (mode == 'daily' and progress['daily'] == day.isoformat()):
        cases = PinCases(workflow, identity, write=True, allow_mail=allow_mail)
        investigations = cases.investigations(day)
    selected, rotated = select(workflow.bundle, progress, mode, venue, day, investigations=investigations)
    deliveries = {venue: retry[2] for venue, retry in progress['retry'].items() if len(retry) == 3}
    results, pairs = run(workflow, identity, selected, mode=mode, evidence=Evidence(),
                         allow_mail=allow_mail, deliveries=deliveries, day=day, cases=cases,
                         investigations=investigations)
    summarize(Path(env['GITHUB_STEP_SUMMARY']), identity, pdf, mode, results, pairs)
    if use_progress and results and (mode != 'pilot' or venue in deliveries
                                      or results[venue].get('retry') and results[venue].get('delivery_binding')):
        checkpoint(progress, workflow.bundle, list(results), rotated, results, mode, day)
        progress_path.write_text(json.dumps(progress, sort_keys=True), encoding='utf-8')
        with Path(env['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            output.write('checkpoint=true\n')
    incomplete = any(result['status'] in RETRYABLE or result.get('retry') for result in results.values())
    # Case handlers can hold an interrupted write or mail readback and let the
    # remaining reviews finish. Keep their checkpoints, but fail this run.
    if mode == 'daily' and api.read_exhaustion:
        raise OSError(api.read_exhaustion)
    planned = [item.get('disposition', '') for item in [*results.values(), *pairs]]
    return int(incomplete or mode == 'repeat' and any(item.startswith('would-') for item in planned))


if __name__ == '__main__':
    raise SystemExit(main())
