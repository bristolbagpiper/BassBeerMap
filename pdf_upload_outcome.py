"""Keep the PDF import decision tied to the source event and verified Pages assets."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from directory_release import read_json, write_json
from pdf_source_selector import CANONICAL_PDF
from request_pages_release import (ASSET_PATHS, DIRECTORY_PATHS, LIVE_URL, PagesReleaseError, _git_bytes,
                                   check_readback, homepage_note, require_directory, warn_health)


MARKER = 'Bass-Import-Outcome: '
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
EVENT = re.compile(r'(?:push:[0-9]+|source:[0-9a-f]{64})\Z')
VALIDATION_CONFIRMATION_PHASE = 'GitHub Actions validation confirmation'


class SourceSelectionError(RuntimeError):
    pass


def git(*args):
    return subprocess.check_output(['git', *args], stderr=subprocess.DEVNULL).decode('utf-8').strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def line(value, limit=400):
    return ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in str(value)).split())[:limit]


def safe_reason(value):
    text = line(value, 1200)
    text = re.sub(r'https?://\S+', '[URL omitted]', text, flags=re.IGNORECASE)
    for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'SMTP_PASSWORD', 'GOOGLE_MAPS_API_KEY', 'GOOGLE_PLACES_API_KEY'):
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, '[redacted]')
    return text


def git_ref(value):
    return value if COMMIT.fullmatch(value or '') and value != '0' * 40 else ''


def source_event(fingerprint, baseline_revision):
    return 'source:' + digest(f'{baseline_revision}:{fingerprint}'.encode('ascii'))


def assets_at(commit):
    return {path: _git_bytes(commit, path) for path in ASSET_PATHS}


def snapshot(commit):
    metadata = json.loads(_git_bytes(commit, 'directory-meta.json'))
    bundle = json.loads(_git_bytes(commit, 'directory-release.json'))
    return {
        'edition': metadata.get('directory_label') or metadata.get('directory_month_year') or 'Directory edition',
        'listings': len(bundle.get('rows', [])),
        'sha256': digest(_git_bytes(commit, CANONICAL_PDF)),
    }


def readback(commit, opener):
    return check_readback(commit, assets_at(commit), base_url=LIVE_URL, opener=opener)


class ImportRun:
    def __init__(self, context=None, environ=None):
        self.env = os.environ if environ is None else environ
        self.path = Path(context) if context else Path(self.env['RUNNER_TEMP']) / 'bass-import-outcome.json'
        self.data = read_json(self.path, {})

    def save(self, **fields):
        self.data.update(fields)
        write_json(self.path, self.data)

    def begin(self, event):
        name = self.env.get('GITHUB_EVENT_NAME', '')
        run_id = self.env.get('GITHUB_RUN_ID', '')
        self.data = {}
        self.save(kind=name, actor=line(self.env.get('GITHUB_ACTOR', '')) or 'Unavailable',
                  run_id=run_id, event_id=f'push:{run_id}' if name == 'push' and run_id.isdecimal() else '',
                  event_commit=git_ref(event.get('after')), baseline_ref=git_ref(event.get('before')),
                  inputs={})

    def observe_upload(self, name, blob):
        files = self.data['inputs']
        filename = name.encode('utf-8', errors='backslashreplace').decode('utf-8')
        files[filename] = digest(blob) if blob is not None else None
        self.save(inputs=files)

    def select(self, selection):
        mode = selection['mode']
        baseline = self.data.get('baseline_ref') if mode == 'canonical_release' else 'HEAD'
        self.save(mode=mode, baseline_ref=baseline,
                  event_id='' if mode == 'skip' else self.data.get('event_id', ''))

    def canonical_current(self):
        event = self.data['event_commit']
        try:
            git('merge-base', '--is-ancestor', event, 'HEAD')
            submitted = git('log', '-1', '--format=%H', event, '--', CANONICAL_PDF)
            current = git('log', '-1', '--format=%H', 'HEAD', '--', CANONICAL_PDF)
            if submitted and submitted == current:
                return True
        except subprocess.CalledProcessError:
            pass
        self.fail('source selection', 'A newer canonical PDF replaced this queued submission on main, '
                  'or the upload commit is no longer reachable from main.')
        return False

    def observe_upstream(self, title, locator, data=None):
        # The locator establishes provenance when bytes are unavailable. Only
        # its hash is stored, since a source URL may contain private query data.
        self.save(source_edition=line(title), locator_sha256=digest(locator.encode('utf-8')))
        if data is not None:
            self.fingerprint(digest(data))

    def download(self, path):
        from fetch_latest_pdf import download_latest_pdf

        try:
            download_latest_pdf(path, observe=self.observe_upstream)
        except (OSError, RuntimeError, ValueError) as error:
            if isinstance(error, urllib.error.HTTPError):
                reason = f'WordPress returned HTTP {error.code}.'
            elif isinstance(error, RuntimeError):
                reason = str(error)
            else:
                reason = f'WordPress source could not be saved or read ({type(error).__name__}).'
            self.fail('source download', reason)
            raise SystemExit(safe_reason(reason)) from None

    def fail(self, phase, reason):
        self.save(failure={'phase': phase, 'reason': safe_reason(reason)})

    def fingerprint(self, sha256):
        baseline = self.data.get('baseline_ref') or 'HEAD'
        self.save(sha256=sha256)
        previous = digest(_git_bytes(baseline, CANONICAL_PDF))
        baseline_commit = git('rev-parse', baseline)
        unchanged = previous == sha256
        self.save(baseline_commit=baseline_commit, unchanged=unchanged)
        if self.data['mode'] == 'wordpress' and not unchanged:
            revision = git('log', '-1', '--format=%H', baseline_commit, '--', CANONICAL_PDF)
            self.save(event_id=source_event(sha256, revision))

    def compare(self, source, store=None):
        from notify_location_review import outcome_recorded

        sha256 = digest(Path(source).read_bytes())
        if sha256 != self.data.get('sha256') or not self.data.get('baseline_commit'):
            self.fingerprint(sha256)
        state = None
        if (store is not None and self.data.get('kind') == 'push'
                and self.env.get('GITHUB_RUN_ATTEMPT', '1') != '1'):
            state = store.load({})
            if outcome_recorded(state, self.data['event_id'], success=True):
                self.save(already_recorded=True)
                return
        # A completed promotion can make an automatic retry look like a routine
        # same-source poll. Recover the original event and comparison from Git.
        if self.data['unchanged'] or self.data['mode'] == 'canonical_release':
            self.recover(store, state)

    def recover(self, store, state=None):
        from notify_location_review import outcome_recorded

        original_id = self.data.get('event_id')
        if self.data.get('mode') != 'wordpress' and not original_id:
            return
        latest = git('log', '--first-parent', '-1', '--format=%H', '--fixed-strings',
                     '--grep', MARKER.rstrip(), '--author=41898282+github-actions', 'HEAD')
        if not latest:
            return
        contents = git('show', '-s', '--format=%B', latest)
        markers = [value.removeprefix(MARKER) for value in contents.splitlines() if value.startswith(MARKER)]
        if len(markers) != 1:
            return
        try:
            saved = json.loads(base64.urlsafe_b64decode(markers[0]))
            saved_id = saved['event_id']
            baseline = saved['baseline_commit']
            if (not EVENT.fullmatch(saved_id) or not git_ref(baseline)
                    or not re.fullmatch(r'[0-9]+', saved['run_id'])):
                return
        except (ValueError, KeyError, TypeError):
            return
        if original_id and original_id != saved_id:
            return
        head = git('rev-parse', 'HEAD')
        revision = git('log', '-1', '--format=%H', latest, '--', CANONICAL_PDF)
        current_revision = git('log', '-1', '--format=%H', head, '--', CANONICAL_PDF)
        if saved.get('sha256') != self.data['sha256'] or current_revision != revision:
            return
        if store is not None:
            state = store.load({}) if state is None else state
            legacy_key = 'pdf:' + revision
            if (outcome_recorded(state, saved_id, success=True) or legacy_key in state['items']
                    or legacy_key in state['pending']):
                if original_id:
                    self.save(already_recorded=True)
                return
        original = {key: saved[key] for key in SOURCE_FIELDS if key in saved}
        self.save(**original, recovered_commit=latest, verify_commit=head)

    def marker(self):
        if not self.data.get('event_id'):
            return ''
        payload = {key: self.data[key] for key in SOURCE_FIELDS if key in self.data}
        return MARKER + base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=True).encode()).decode('ascii')

    def record_pages(self, result):
        # Keep the exact directory file hashes as a binding to the built commit.
        self.save(pages=result, published_on=datetime.now(timezone.utc).date().isoformat())

    def verify_pages(self, commit, **kwargs):
        from request_pages_release import publish_and_verify

        self.save(pages_commit=commit)
        try:
            result = publish_and_verify(repository=self.env['GITHUB_REPOSITORY'], expected_commit=commit,
                                        token=self.env['GH_TOKEN'], **kwargs)
        except PagesReleaseError as error:
            if error.readback is not None:
                self.save(readback=error.readback)
            self.fail('Pages deployment/readback', error)
            raise
        self.record_pages(result)
        return result

    def outcome(self, *, opener=urllib.request.urlopen, staging=Path('candidate-release')):
        d = dict(self.data)
        if d.get('already_recorded') or d.get('mode') == 'skip':
            return None
        if not d.get('event_id'):
            return None

        baseline_ref = d.get('baseline_commit') or d.get('baseline_ref') or 'HEAD'
        try:
            baseline_commit = git('rev-parse', baseline_ref)
            d['baseline'] = snapshot(baseline_commit)
        except (PagesReleaseError, subprocess.SubprocessError):
            baseline_commit = ''

        pages = d.get('pages')
        if pages:
            commit = pages['commit']
            require_directory(pages)
            hashes = {path: digest(_git_bytes(commit, path)) for path in DIRECTORY_PATHS}
            if (pages['build_status'] != 'built' or hashes[CANONICAL_PDF] != d.get('sha256')
                    or pages['asset_sha256'] != hashes):
                raise RuntimeError('The recorded Pages readback does not bind to the selected directory.')
            from build_change_report import published_report
            report = published_report(commit, baseline_commit, d['published_on'])
            d.update(status='published', publication=report, readback=pages,
                     pdf_revision=git('log', '-1', '--format=%H', commit, '--', CANONICAL_PDF))
            return d

        if (baseline_commit and d.get('unchanged') and not d.get('failure')
                and d.get('mode') in ('upload', 'canonical_release')):
            try:
                d['readback'] = readback(baseline_commit, opener)
                require_directory(d['readback'])
                if d['readback']['asset_sha256'][CANONICAL_PDF] != d.get('sha256'):
                    raise PagesReleaseError('The verified baseline PDF differs from the submitted bytes.')
                d['status'] = 'already_live'
                return d
            except PagesReleaseError as error:
                reason = str(error)
            d['failure'] = {'phase': 'identical-file readback', 'reason': safe_reason(reason)}

        if not d.get('failure'):
            return None
        unverified_phases = ('Pages deployment/readback', 'identical-file readback', VALIDATION_CONFIRMATION_PHASE)
        d['status'] = 'unverified' if d['failure']['phase'] in unverified_phases else 'rejected'
        d['baseline_live'] = False
        try:
            if baseline_commit:
                observed = d.get('readback')
                baseline_readback = (observed if observed and observed['commit'] == baseline_commit
                                     else readback(baseline_commit, opener))
                d.setdefault('readback', baseline_readback)
                require_directory(baseline_readback)
                d['baseline_live'] = True
                d['baseline_homepage'] = baseline_readback['homepage']
        except PagesReleaseError:
            d['baseline_live'] = False
        if not d['baseline_live'] and d['failure']['phase'] == 'source selection':
            # The checkout may have advanced while an upload waited in the queue.
            # Look for a verified current release with different submitted bytes.
            try:
                head = git('rev-parse', 'HEAD')
                current = snapshot(head)
                if head != baseline_commit and current['sha256'] not in d['inputs'].values():
                    current_readback = readback(head, opener)
                    d['readback'] = current_readback
                    require_directory(current_readback)
                    d.update(baseline=current, baseline_live=True, baseline_commit=head,
                             baseline_homepage=current_readback['homepage'])
            except (PagesReleaseError, subprocess.SubprocessError):
                pass
        candidate = read_json(staging / 'validation-report.json', {})
        if candidate.get('valid') is True and candidate.get('summary'):
            d['candidate_summary'] = candidate['summary']
        return d


def format_outcome(outcome, new_questions, previous_questions):
    from location_review import (PDF_DUPLICATE_PREFIX, PDF_IDENTITY_PREFIX, PDF_POSTCODE_PREFIX,
                                 format_pdf_duplicate_review, format_pdf_identity_review, format_pdf_postcode_review)
    from notify_location_review import PDF_REVIEW_PREFIXES
    from send_change_report_email import format_publication

    status = outcome['status']
    subjects = {'already_live': 'BassBeerMap: PDF already live',
                'rejected': 'BassBeerMap: PDF import rejected',
                'unverified': 'BassBeerMap: PDF publication unconfirmed'}
    subject = subjects.get(status)
    baseline = outcome.get('baseline') or {}
    edition = line(baseline.get('edition', 'Previous directory edition'))
    count = baseline.get('listings', 0)
    listings = f"{count:,} {'listing' if count == 1 else 'listings'}"
    homepage = outcome.get('readback', {}).get('homepage')
    home_note = homepage_note(homepage) if status in ('published', 'already_live') else ''
    lines = []
    if status == 'published':
        report = outcome['publication']
        subject = f"BassBeerMap: {line(report['edition'], 100)} published"
        ordinary = {key: item for key, item in new_questions.items() if not key.startswith(PDF_REVIEW_PREFIXES)}
        holds = [held_summary(item) for key, item in sorted({**new_questions, **previous_questions}.items())
                 if key.startswith(PDF_REVIEW_PREFIXES)]
        if outcome.get('recovered_commit') not in (None, report['commit']):
            lines.extend(['Readback verified the current directory files, including changes since the original promotion.', ''])
        outstanding = len(new_questions) + len(previous_questions)
        notes = [f'Outstanding owner decisions: {outstanding}.'] if outstanding else []
        if holds:
            notes.extend(['PDF disputes still held:', *('- ' + item for item in holds)])
        lines.append(format_publication(report, ordinary, include_empty_questions=False, summary_notes=notes,
                                        homepage=homepage))
        lines.append(f"Verified directory files for commit {report['commit']}.")
        for key, item in sorted(new_questions.items()):
            for prefix, formatter in ((PDF_DUPLICATE_PREFIX, format_pdf_duplicate_review),
                                      (PDF_IDENTITY_PREFIX, format_pdf_identity_review),
                                      (PDF_POSTCODE_PREFIX, format_pdf_postcode_review)):
                if key.startswith(prefix):
                    lines.extend(['', 'Held for review', formatter(item)])
                    break
    elif status == 'already_live':
        lines.extend(['These PDF bytes already match the live directory. No listings or locations changed.',
                      f'Live edition: {edition} ({listings}).'])
        if home_note:
            lines.extend(['', home_note])
    else:
        failure = outcome['failure']
        lines.extend([
            'The PDF import was rejected before verified publication.' if status == 'rejected'
            else 'The workflow could not verify the public directory files for this edition.',
            f"Failed stage: {failure['phase']}.",
            f"Reason: {failure['reason']}",
        ])
        summary = outcome.get('candidate_summary')
        if summary:
            lines.append(f"The validated candidate had {summary['candidate_listing_count']:,} listings "
                         f"({summary['added_count']} added, {summary['removed_count']} removed, "
                         f"{summary['updated_count']} changed in the listing file).")
        if outcome.get('baseline_live'):
            lines.append(f'Still live on readback: {edition} ({listings}).')
            if note := homepage_note(outcome.get('baseline_homepage')):
                lines.append(note)
        elif baseline:
            lines.append(f'Previous repository release: {edition} ({listings}). '
                         'The current public release could not be independently confirmed.')
        else:
            lines.append('The previous public release could not be confirmed.')
        if failure['phase'] == VALIDATION_CONFIRMATION_PHASE:
            lines.append('Next action: check the dispatched validation run linked in the repository promotion step.')
        elif status == 'unverified':
            lines.append('Next action: check the Pages build and visitor readback in the linked run, then retry that run.')
        elif failure['phase'] == 'source selection':
            lines.append('Next action: check the submitted file and linked run. Submit one valid root-level directory PDF if a replacement is needed.')
        else:
            lines.append('Next action: inspect the failed step and validation report in the linked run. Correct the source or fix the failed check, then retry.')

    if status in ('published', 'already_live'):
        if previous_questions:
            holds = sum(key.startswith(PDF_REVIEW_PREFIXES) for key in previous_questions)
            lines.extend(['', f'{len(previous_questions)} outstanding questions were previously recorded'
                          + (f', including {holds} held PDF disputes.' if holds else '.')])
            if status == 'already_live':
                for key, item in sorted(previous_questions.items()):
                    if key.startswith(PDF_REVIEW_PREFIXES):
                        lines.append('- ' + held_summary(item))
        routed = {key: item for key, item in {**new_questions, **previous_questions}.items() if item.get('case_url')}
        if routed:
            lines.extend(['', 'Dedicated venue cases:'])
            for key, item in sorted(routed.items()):
                name = item.get('pub_name') or item['observation']['pub_name']
                lines.append(f"- {line(name)}: {item['case_url']}")
        if not (new_questions or previous_questions):
            lines.extend(['', 'There are no outstanding owner decisions.'])

    source_label = 'Repository PDF submission' if outcome.get('kind') == 'push' else 'National Bass Directory on WordPress'
    lines.extend(['', f'Source: {source_label}.', f"Workflow actor: {line(outcome.get('actor', 'Unavailable'))}."])
    if outcome.get('source_edition'):
        lines.append(f"Source edition: {line(outcome['source_edition'])}")
    for name, sha256 in sorted(outcome.get('inputs', {}).items()):
        lines.append(f"Submitted file: {line(name)}" + (f' (SHA-256 {sha256})' if sha256 else ' (bytes unavailable)'))
    if outcome.get('sha256') and not outcome.get('inputs'):
        lines.append(f"Source PDF SHA-256: {outcome['sha256']}")
    elif not outcome.get('sha256') and not any(outcome.get('inputs', {}).values()):
        lines.append('PDF SHA-256: unavailable.')
        if outcome.get('locator_sha256'):
            lines.append(f"Source locator SHA-256: {outcome['locator_sha256']}")
    if outcome.get('event_commit'):
        lines.append(f"Submission commit: {outcome['event_commit']}")
    lines.append(f"Receipt event: {outcome['event_id']}")
    if outcome.get('run_url'):
        lines.append(f"Workflow run: {outcome['run_url']}")
    if outcome.get('origin_url'):
        lines.append(f"Original detection or submission: {outcome['origin_url']}")
    if status != 'published':
        lines.append(f'Homepage: {LIVE_URL}/')
    return subject, '\n'.join(lines)


def held_summary(item):
    observations = item.get('observations')
    if isinstance(observations, dict):
        rows = [row for choices in observations.values() for row in choices]
        retained = any(candidate['published'] for candidate in item['candidates'].values())
    else:
        rows = observations or [item['observation']]
        retained = item.get('disposition', 'retained') == 'retained'
    names = sorted({f"{line(row['pub_name'])} — {line(row['place_name'])}" for row in rows})
    disposition = 'published listing and pin retained for review' if retained else 'incoming listing held off the map'
    return f"{', '.join(names)} ({disposition})."


SOURCE_FIELDS = ('event_id', 'event_commit', 'actor', 'kind', 'run_id', 'mode', 'baseline_commit',
                 'sha256', 'inputs', 'source_edition', 'locator_sha256')
FAILED_STAGES = (
    ('SELECT_PDF', 'source selection', 'The submitted PDF could not be selected.'),
    ('CANONICAL_EVENT', 'source selection', 'The canonical PDF event could not be checked against main.'),
    ('DOWNLOAD_PDF', 'source download', 'The authoritative PDF could not be downloaded.'),
    ('FINGERPRINT', 'source comparison', 'The source or baseline PDF could not be read.'),
    ('IMPORT_PLAN', 'import planning', 'The workflow could not determine which import steps to run.'),
    ('DEPENDENCIES', 'dependency setup', 'The import dependencies could not be installed.'),
    ('CONVERT_PDF', 'PDF extraction', 'The PDF extraction step failed.'),
    ('INGEST', 'candidate ingestion', 'The listing import failed before completing its validation.'),
    ('VALIDATE', 'candidate validation', 'The staged directory did not pass validation.'),
    ('GUARD', 'unchanged-source guard', 'The PDF guard refused the candidate listing changes.'),
    ('BROWSER', 'browser smoke test', 'The candidate failed the visitor browser smoke test.'),
    ('CANDIDATE_ARTIFACT', 'candidate report upload', 'The candidate report could not be uploaded to the workflow run.'),
    ('PROMOTION', 'repository promotion', 'The validated candidate could not be promoted to main.'),
    ('PAGES', 'Pages deployment/readback', 'The candidate did not complete Pages deployment and visitor readback.'),
)


def workflow_output(environ, **fields):
    with Path(environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as stream:
        for name, value in fields.items():
            stream.write(f'{name}={value}\n')


def owner_report(commit):
    try:
        return json.loads(_git_bytes(commit, 'location-review.json'))
    except PagesReleaseError:
        return {}


def finalize(run, store, *, opener=urllib.request.urlopen, smtp_factory=None, case_api=None):
    from homepage_health import notify_homepage, run_channels
    from notify_location_review import notify

    if not run.data.get('failure'):
        for key, phase, reason in FAILED_STAGES:
            if run.env.get(key + '_OUTCOME') != 'failure':
                continue
            if key in ('INGEST', 'VALIDATE', 'PROMOTION'):
                filenames = {'INGEST': 'validation-report.json', 'VALIDATE': 'final-validation.json',
                             'PROMOTION': 'promotion-validation.json'}
                errors = read_json(Path('candidate-release') / filenames[key], {}).get('errors', [])
                if errors:
                    reason = ' | '.join(map(safe_reason, errors[:5]))
            run.fail(phase, reason)
            break
    kwargs = {'smtp_factory': smtp_factory} if smtp_factory is not None else {}
    observation = run.data.get('pages') or run.data.get('readback')

    def pdf_mail():
        nonlocal observation
        outcome = run.outcome(opener=opener)
        if outcome is None:
            return None
        observation = outcome.get('readback', observation)
        repo = run.env.get('GITHUB_REPOSITORY', '')
        run_id = run.env.get('GITHUB_RUN_ID', '')
        if re.fullmatch(r'[\w.-]+/[\w.-]+', repo) and run_id.isdecimal():
            outcome['run_url'] = f'https://github.com/{repo}/actions/runs/{run_id}'
            origin = outcome.get('run_id', '')
            if origin.isdecimal() and origin != run_id:
                outcome['origin_url'] = f'https://github.com/{repo}/actions/runs/{origin}'
        commit = (outcome.get('pages', {}).get('commit') or outcome.get('baseline_commit')
                  or outcome.get('baseline_ref') or 'HEAD')
        if case_api and outcome['status'] in ('published', 'already_live'):
            # A successful outcome needs directory evidence bound to this exact commit.
            from venue_review_cases import cases_at_revision, sync_cases
            require_directory(outcome['readback'])
            commit = outcome['readback']['commit']
            report, cases = cases_at_revision(commit)
            report['case_urls'] = sync_cases(case_api, cases, commit)
        else:
            report = owner_report(commit)
            if case_api:
                report['preserve_case_index'] = True
        notify(report, Path('location-alert-state.json'), state_store=store,
               environ=run.env, upload_outcome=outcome, **kwargs)
        print(f"Owner PDF outcome: {outcome['status']}.")
        return outcome

    def homepage_mail():
        if case_api is None:
            return
        current = observation
        if current is None and (run.data.get('already_recorded') or run.data.get('unchanged')):
            # A rerun may have a PDF receipt already while the homepage alert still needs delivery.
            current = readback(git('rev-parse', 'HEAD'), opener)
        notify_homepage(current, case_api, run.env, **kwargs)

    return run_channels(pdf_mail, homepage_mail)


def main():
    from notify_location_review import GitHubIssueStateStore

    parser = argparse.ArgumentParser()
    parser.add_argument('phase', choices=('download', 'compare', 'convert', 'guard', 'marker', 'promote',
                                         'canonical', 'pages', 'notify'))
    parser.add_argument('source', nargs='?', type=Path)
    args = parser.parse_args()
    run = ImportRun()
    phase = args.phase
    if phase == 'download':
        run.download(args.source)
    elif phase == 'compare':
        store = GitHubIssueStateStore(run.env['GITHUB_REPOSITORY'], run.env['GH_TOKEN'])
        run.compare(args.source, store)
        workflow_output(run.env, eligible='true', unchanged=str(run.data['unchanged']).lower(), sha256=run.data['sha256'],
                        baseline_commit=run.data['baseline_commit'], recovered_commit=run.data.get('verify_commit', ''),
                        already_recorded=str(bool(run.data.get('already_recorded'))).lower())
        print(f"Source PDF SHA-256: {run.data['sha256']}; unchanged={run.data['unchanged']}.")
    elif phase == 'convert':
        import sys
        from convert_pdf_to_csv import main as convert
        from pypdf.errors import PdfReadError
        name = next(iter(run.data['inputs']), '') if run.data['mode'] == 'upload' else ''
        sys.argv = ['convert_pdf_to_csv.py', str(args.source), 'candidate-pubs.csv',
                    '--metadata', 'candidate-directory-meta.json', '--source-name=' + line(name)]
        try:
            convert()
        except (PdfReadError, ValueError) as error:
            reason = safe_reason(error)
            run.fail('PDF extraction', reason)
            raise SystemExit(reason) from None
    elif phase == 'marker':
        print(run.marker())
    elif phase == 'guard':
        from guard_unchanged_pdf import main as check_guard
        guard_args = ['--source-pdf', str(args.source), '--baseline-ref', run.data['baseline_commit']]
        if run.env.get('ALLOW_REINDEX') == 'true':
            guard_args.append('--allow-reindex')
        try:
            check_guard(guard_args)
        except SystemExit as error:
            run.fail('unchanged-source guard', error)
            raise
    elif phase == 'promote':
        from promote_checked_commit import ValidationUnconfirmed, promote
        try:
            promote(run.env['GITHUB_REPOSITORY'], run.env['GH_TOKEN'],
                    run.env['GITHUB_RUN_ID'] + '-' + run.env['GITHUB_RUN_ATTEMPT'])
        except ValidationUnconfirmed as error:
            reason = safe_reason(error)
            run.fail(VALIDATION_CONFIRMATION_PHASE, reason)
            workflow_output(run.env, validation_unconfirmed='true')
            raise SystemExit(reason) from None
        except (PagesReleaseError, ValueError, TimeoutError, RuntimeError) as error:
            reason = safe_reason(error)
            run.fail('repository promotion', reason)
            raise SystemExit(reason) from None
    elif phase == 'canonical':
        current = run.canonical_current()
        workflow_output(run.env, current=str(current).lower())
        print(f'The canonical PDF upload is current on main: {current}.')
    elif phase == 'pages':
        try:
            result = run.verify_pages(run.env['EXPECTED_PAGES_COMMIT'])
        except PagesReleaseError as error:
            if error.readback is not None:
                health = 'failed' if error.readback['homepage']['problems'] else 'passed'
                workflow_output(run.env, homepage_health=health)
            raise SystemExit(safe_reason(error)) from None
        health = 'failed' if result['homepage']['problems'] else 'passed'
        workflow_output(run.env, homepage_health=health, directory_sha256=result['asset_sha256']['directory-release.json'])
        print(json.dumps(result, sort_keys=True))
        warn_health(result)
    else:
        from venue_review_cases import VenueIssues
        store = GitHubIssueStateStore(run.env['GITHUB_REPOSITORY'], run.env['GH_TOKEN'])
        finalize(run, store, case_api=VenueIssues.from_env(run.env))


if __name__ == '__main__':
    main()
