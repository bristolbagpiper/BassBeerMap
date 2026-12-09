from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from build_place_review_queue import build_queue
from bass_maps_recheck import REQUESTS, outcome_file, target
from hermes_google_audit import (AuditBlocked, MAIN_REF, PUBLIC_RELEASE, audit, baseline, main, prior_snapshot,
                                 read_json, sha256, utc_now)
from hermes_google_browser import _record, _rotated
from hermes_google_runner import atomic_json, execute
from install_hermes_google_audit import APP_FILES, LAUNCHER, LEGACY_APP_FILES, install, launcher_bytes


SOURCE = Path(__file__).resolve().parents[1]
COMMIT, REVISION, JOB = 'a' * 40, 'b' * 40, 'c' * 12
PLACE = 'https://www.google.com/maps/place/Named+Pub/'


def fixture():
    listings = [{'venue_id': f'venue-{number}', 'pub_name': f'Example {number}', 'place_name': 'Bristol',
                 'postcode': 'BS1 1AA', 'country': 'England', 'area': 'Bristol'} for number in range(3)]
    pin = {'precision': 'venue', 'lat': 51.45, 'lng': -2.59}
    bundle = {'schema_version': 1, 'metadata': {'directory_month_year': 'December 2026'}, 'rows': listings,
              'locations': {row['venue_id']: pin for row in listings}}
    bundle['release_id'] = sha256(json.dumps(bundle, sort_keys=True, separators=(',', ':')).encode())
    registry = {'venues': {row['venue_id']: {'listing': row, 'verified_pin': pin} for row in listings}}
    return bundle, registry


class AuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = (Path(temporary.name) / 'audit').resolve()
        self.source = self.state.with_name('source-run')
        self.bundle, self.registry = fixture()
        self.environment = patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def lookup(self, url):
        if url == MAIN_REF:
            return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': COMMIT}}
        if url == PUBLIC_RELEASE or url.endswith(f'/{COMMIT}/directory-release.json'):
            return self.bundle
        if url.endswith(f'/{COMMIT}/venue-registry.json'):
            return self.registry
        raise AssertionError(url)

    def runner(self, *categories, selected=None, stopped=False, post=None):
        def browser(root, path, limit, venue_ids, priority_ids=()):
            queue = build_queue(self.bundle, self.registry, {})
            prior = read_json(path) if path.exists() else {'schema_version': 1, 'observations': []}
            records = list(prior['observations'])
            rotation = _rotated(queue, prior, limit)
            selected_items = ([next(item for item in queue if item['venue_id'] == venue) for venue in priority_ids]
                              + [item for item in rotation if item['venue_id'] not in priority_ids])
            for item, category in zip(selected_items, categories):
                timestamp = utc_now().isoformat()
                checked = None if category == 'unavailable' else timestamp
                records.append(_record(item, category, timestamp, checked, PLACE, item['google_named_search_url']))
            atomic_json(path, {'schema_version': 1, 'observations': records})
            return dict(selected=selected or len(categories), attempted=len(categories),
                        checked=len(categories) - categories.count('unavailable'),
                        ambiguous=categories.count('ambiguous'), unavailable=categories.count('unavailable'), stopped=stopped)

        def run(state, **kwargs):
            import hermes_google_runner
            original = hermes_google_runner.read_json
            with patch.object(hermes_google_runner, 'read_json', side_effect=lambda path, *args:
                              {'commit': REVISION} if path.name == 'implementation.json' else original(path, *args)):
                receipt = execute(state, browser_run=browser, **kwargs)
            if post:
                post()
            return receipt
        return run

    def test_stale_public_edition_blocks_before_browser(self):
        old, _ = fixture()
        old['metadata']['directory_month_year'] = 'November 2026'
        del old['release_id']
        old['release_id'] = sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode())
        lookup = lambda url: old if url == PUBLIC_RELEASE else self.lookup(url)
        with self.assertRaisesRegex(AuditBlocked, 'public_release_differs_from_main'):
            baseline(lookup)
        result = audit(self.state, REVISION, lookup=lookup, runner=lambda *a, **k: self.fail('ran browser'))
        self.assertEqual((result['state'], result['phase']), ('blocked', 'public_precheck'))

    def test_rotation_partial_evidence_and_release_change(self):
        good = audit(self.state, REVISION, lookup=self.lookup, runner=self.runner('pin_conflict'))
        self.assertEqual(good['state'], 'complete')
        self.assertIn('existing pin retained', good['findings'][0]['reason'])
        first = prior_snapshot(self.state)[1]
        partial = audit(self.state, REVISION, lookup=self.lookup,
                        runner=self.runner('identity_and_pin_consistent', 'unavailable', selected=3, stopped=True))
        self.assertEqual(partial['state'], 'partial')
        self.assertEqual(partial['batch']['unavailable'], 1)
        accepted = prior_snapshot(self.state)[1]
        self.assertEqual(accepted['observations'][:1], first['observations'])
        self.assertEqual(len({item['venue_id'] for item in accepted['observations']}), 3)
        old_pointer = (self.state / 'current.json').read_bytes()
        moved = False

        def lookup(url):
            if moved and url == MAIN_REF:
                return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': 'd' * 40}}
            return self.lookup(url.replace('/' + 'd' * 40 + '/', '/' + COMMIT + '/'))

        def move_main():
            nonlocal moved
            moved = True

        failed = audit(self.state, REVISION, lookup=lookup, runner=self.runner('identity_conflict', post=move_main))
        self.assertEqual(failed['reason'], 'baseline_changed_during_audit')
        self.assertEqual((self.state / 'current.json').read_bytes(), old_pointer)
        self.assertEqual(read_json(self.state / 'last-run.json')['state'], 'blocked')

    def test_unavailable_duplicate_and_legacy_context(self):
        scheduler = JOB, 'd' * 32
        unavailable = audit(self.state, REVISION, lookup=self.lookup, scheduler=scheduler,
                            runner=self.runner('unavailable'))
        self.assertEqual(unavailable['state'], 'unavailable')
        duplicate = audit(self.state, REVISION, scheduler=(JOB, 'e' * 32),
                          lookup=lambda _: self.fail('duplicate fetched input'))
        self.assertEqual((duplicate['state'], duplicate['previous_state']), ('duplicate', 'unavailable'))
        for observed_job in ('1353548e1bb7', JOB):
            with patch.dict(os.environ, {'HERMES_CRON_JOB_ID': observed_job, 'HERMES_CRON_EXECUTION_ID': ''}):
                with redirect_stdout(io.StringIO()) as text:
                    self.assertEqual(main(self.state, REVISION, JOB, []), 1)
                self.assertEqual(json.loads(text.getvalue())['reason'], 'native_audit_scheduler_context_required')

    def test_due_target_runs_in_the_read_only_audit_even_if_the_batch_is_unavailable(self):
        from build_place_review_queue import digest

        self.state.mkdir()
        item = build_queue(self.bundle, self.registry, {})[-1]
        venue, binding = item['venue_id'], item['binding_signature']
        due = (utc_now() - timedelta(days=1)).isoformat()
        generation = 'b' * 64
        token = digest([venue, binding, 55, 100055, generation, 1, due])
        request = target(dict(issue=55, issue_id=100055, due=due, generation=generation, attempt=1, token=token),
                         venue, binding)
        atomic_json(self.state / REQUESTS, [request])
        result = audit(self.state, REVISION, lookup=self.lookup, scheduler=(JOB, 'd' * 32),
                       runner=self.runner('unavailable'))
        proof = read_json(outcome_file(self.state, token))
        self.assertEqual(result['state'], 'unavailable')
        self.assertEqual(proof['audit'], result['audit_id'])
        self.assertEqual(proof['request'], request)
        self.assertEqual([(row['venue_id'], row['category']) for row in proof['rows']], [(venue, 'unavailable')])

    def test_adoption_binds_receipts_copies_only_new_observations_and_never_runs_browser(self):
        self.source.mkdir()
        atomic_json(self.source / 'data' / 'directory-release.json', self.bundle)
        atomic_json(self.source / 'data' / 'venue-registry.json', self.registry)
        execution = self.runner('identity_conflict')(self.source, limit=1, fetch=False)
        raw = (self.source / 'last-run.json').read_bytes()
        request = self.source, execution['execution_id'], sha256(raw), COMMIT
        options = dict(lookup=self.lookup, runner=lambda *a, **k: self.fail('adoption ran browser'))
        wrong = audit(self.state, REVISION, adoption=(*request[:3], REVISION), **options)
        self.assertEqual(wrong['reason'], 'adoption_receipt_does_not_match')
        good = audit(self.state, REVISION, adoption=request, **options)
        self.assertEqual((good['state'], good['adopted_observations']), ('adopted', 1))
        good_again = audit(self.state, REVISION, adoption=request, **options)
        self.assertEqual((good_again['state'], good_again['adopted_observations']), ('already_adopted', 0))
        self.assertEqual((self.source / 'last-run.json').read_bytes(), raw)
        self.assertNotIn('scheduler_execution_id', good)
        with (self.source / 'observations.json').open('ab') as evidence:
            evidence.write(b' ')
        bad = audit(self.state, REVISION, adoption=request, **options)
        self.assertEqual(bad['reason'], 'execution_artifact_hash_mismatch')

    def test_stale_adoption_is_rejected(self):
        self.source.mkdir()
        atomic_json(self.source / 'data' / 'directory-release.json', self.bundle)
        atomic_json(self.source / 'data' / 'venue-registry.json', self.registry)
        execution = self.runner('identity_conflict')(self.source, limit=1, fetch=False)
        execution['started_at'] = (utc_now() - timedelta(days=8)).isoformat()
        atomic_json(self.source / 'last-run.json', execution)
        request = self.source, execution['execution_id'], sha256((self.source / 'last-run.json').read_bytes()), COMMIT
        self.assertEqual(audit(self.state, REVISION, adoption=request, lookup=self.lookup)['reason'],
                         'invalid_execution_dates')


@unittest.skipUnless(shutil.which('git'), 'Git required to construct the temporary fixture repository')
class InstallerTests(unittest.TestCase):
    def test_installs_exact_pin_and_rejects_tampering_without_a_scheduler(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, state, runtime = (root / part for part in ('repo', 'installed', 'legacy'))
            repo.mkdir()
            (runtime / 'tools').mkdir(parents=True)
            for name in ('browser_tool.py', 'browser_tool_lifecycle.py'):
                (runtime / 'tools' / name).touch()
            git = Path(shutil.which('git'))

            def local_git(*args):
                return subprocess.check_output([str(git), '-C', str(repo), *args], stderr=subprocess.PIPE)

            local_git('init', '-q')
            for filename in APP_FILES:
                shutil.copyfile(SOURCE / filename, repo / filename)
            local_git('add', '--', *APP_FILES)
            local_git('-c', 'user.name=Audit Fixture', '-c', 'user.email=audit@example.invalid',
                      '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture audit implementation')
            revision = local_git('rev-parse', 'HEAD').decode().strip()
            (repo / 'hermes_google_audit.py').write_text('uncommitted worktree content', encoding='utf-8')
            args = repo, git, revision, state, Path(sys.executable), runtime, JOB
            result = install(*args)
            self.assertEqual(result, install(*args, check=True))
            app = state / ('app-' + revision)
            self.assertEqual((app / 'hermes_google_audit.py').read_bytes(),
                             local_git('cat-file', 'blob', revision + ':hermes_google_audit.py'))
            self.assertFalse((app / 'hermes_google_handoff.py').exists())
            launcher = state / LAUNCHER
            env = {key: value for key, value in os.environ.items() if not key.startswith('HERMES_CRON_')}
            proc = subprocess.run([sys.executable, '-I', '-B', str(launcher)], env=env, capture_output=True, check=False)
            self.assertEqual((proc.returncode, json.loads(proc.stdout)['reason']),
                             (1, 'native_audit_scheduler_context_required'), proc.stderr)
            with launcher.open('ab') as handle:
                handle.write(b'\n# tampered\n')
            with self.assertRaisesRegex(ValueError, 'launcher differs'):
                install(*args, check=True)
            with self.assertRaisesRegex(ValueError, 'launcher differs'):
                install(*args)
            (app / 'hermes_google_browser.py').write_text('tampered', encoding='utf-8')
            proc = subprocess.run([sys.executable, '-I', '-B', str(launcher)], env=env, capture_output=True, check=False)
            self.assertEqual((proc.returncode, json.loads(proc.stdout)['reason']), (1, 'installed_payload_hash_mismatch'))


    def test_upgrade_old_audit_launcher_keeps_original_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            state, repo, runtime = (root / name for name in ('audit', 'repo', 'legacy-hermes'))
            (state / 'state').mkdir(parents=True)
            (runtime / 'tools').mkdir(parents=True)
            for name in ('browser_tool.py', 'browser_tool_lifecycle.py'):
                (runtime / 'tools' / name).touch()
            (state / 'bass-google-audit-install.json').write_bytes(
                b'{"mode": "bass-google-browser-audit", "schema_version": 1}\n')
            old, new = COMMIT, REVISION
            inventory = {revision: {name: f'{revision} {name}'.encode()
                                   for name in (*filenames, 'implementation.json')}
                         for revision, filenames in ((old, LEGACY_APP_FILES), (new, APP_FILES))}
            previous = state / ('app-' + old)
            previous.mkdir()
            for name, data in inventory[old].items():
                (previous / name).write_bytes(data)
            original = state / 'state' / 'current.json'
            original.write_bytes(b'retained observation pointer')
            python = Path(sys.executable).resolve()
            (state / LAUNCHER).write_bytes(launcher_bytes(state, old, inventory[old], python, runtime, JOB))
            with patch('install_hermes_google_audit.committed_files',
                       side_effect=lambda _repo, _git, revision, _files=APP_FILES: inventory[revision]):
                args = repo, root / 'git.exe', new, state, python, runtime, JOB
                result = install(*args)
                self.assertEqual(result, install(*args, check=True))
            self.assertEqual(original.read_bytes(), b'retained observation pointer')
            self.assertEqual((previous / 'hermes_google_audit.py').read_bytes(), inventory[old]['hermes_google_audit.py'])


if __name__ == '__main__':
    unittest.main()
