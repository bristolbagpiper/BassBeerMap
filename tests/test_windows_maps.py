from contextlib import nullcontext, redirect_stderr, redirect_stdout
import importlib.util
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request
import uuid
import xml.etree.ElementTree as ET


SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('windows_maps', SOURCE / 'windows_maps.py')
maps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(maps)


class WindowsMapsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for name in ('runs', 'alerts', 'slots'):
            (self.root / name).mkdir()

    def test_launcher_reads_literals_without_executing_and_rejects_changes(self):
        launcher = self.root / 'launcher.py'
        launcher.write_text("from pathlib import Path\nstate = Path('x')\nraise RuntimeError()\n",
                            encoding='ascii')
        self.assertEqual(maps.ast_constants(launcher, {'state'}), {'state': 'x'})
        for statement in ("state = Path(call())", "state = print('x')", "state = 'x'\nstate = 'y'"):
            with self.subTest(statement=statement):
                launcher.write_text(statement, encoding='ascii')
                with self.assertRaises(ValueError):
                    maps.ast_constants(launcher, {'state'})

    def test_slots_use_one_browser_claim_and_sixteen_consumer_slots(self):
        for hour, minute, browser, consumer in (
            (7, 39, None, None), (7, 40, '00', None), (8, 11, '00', None),
            (8, 12, '00', '00'), (8, 26, '00', '00'), (8, 27, '00', '01'),
            (11, 56, '00', '14'), (11, 57, '00', '15'), (23, 59, '00', '15'),
        ):
            for role, wanted in (('browser', browser), ('consumer', consumer)):
                self.assertEqual(maps.slot_for(role, datetime(2026, 12, 12, hour, minute)),
                                 '2026-12-12-' + wanted if wanted else None)

    def test_deadlines_do_not_forget_previous_day_at_midnight(self):
        local = datetime(2026, 12, 13, 0, 30).astimezone(timezone.utc)
        expected = datetime(2026, 12, 12, 11, 57).astimezone(timezone.utc)
        self.assertEqual(maps.last_due('consumer', local), ('2026-12-12-15', expected))

    def test_immutable_run_receipt_cannot_be_replaced(self):
        path = self.root / 'runs' / 'a.json'
        maps.immutable(path, {'ok': True})
        with self.assertRaises(FileExistsError):
            maps.immutable(path, {'ok': False})
        self.assertEqual(json.loads(path.read_bytes()), {'ok': True})
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_native_rejection_precedes_payload_import_and_state_access(self):
        with patch.object(maps.os, 'name', 'nt'), patch.object(maps.sys, 'flags', SimpleNamespace(
            isolated=1, no_site=1,
        )), patch.object(maps.sys, 'dont_write_bytecode', True), patch.dict(maps.os.environ), patch.object(
            maps, 'attest', side_effect=ValueError('native_task_context_required')
        ), patch.object(maps, 'sealed_config') as config:
            with self.assertRaisesRegex(ValueError, 'native_task_context_required'):
                maps.run_task('browser', 'production', '0' * 64)
            config.assert_not_called()

    def record(self, role, phase, state, ok, at, **details):
        native = str(uuid.uuid4())
        receipt = dict(provider='windows-task-scheduler', role=role, phase=phase, job_id=maps.ROLE[role][1],
                       instance=native, started_at=at.isoformat(), state=state, ok=ok, **details)
        path = self.root / 'runs' / (native + '.json')
        maps.immutable(path, receipt)
        return native, maps.sha(path.read_bytes())

    def test_health_catches_missing_slot_and_partial_browser(self):
        armed = datetime(2026, 12, 12, 7, 0).astimezone(timezone.utc)
        private = self.root / 'private.json'
        private.write_bytes(b'fixture')
        proof_hashes = dict((
            self.record('browser', 'rehearsal', 'diagnostic_verified', True, armed),
            self.record('consumer', 'rehearsal', 'retained_receipt_verified', True, armed),
        ))
        maps.immutable(self.root / 'armed.json',
                       {'armed_at': armed.isoformat(), 'proofs': proof_hashes,
                        'config': maps.sha(private.read_bytes())})
        now = datetime(2026, 12, 12, 8, 52).astimezone(timezone.utc)
        self.record('browser', 'production', 'partial', False, now)
        faults, _, _ = maps.monitor(self.root, now)
        self.assertEqual(faults, {'browser': 'partial', 'consumer': 'scheduled_outcome_missing'})
        self.record('consumer', 'production', 'complete', True, now)
        self.assertEqual(maps.monitor(self.root, now)[0], {'browser': 'partial'})
        deadline = now + timedelta(minutes=2)
        self.record('consumer', 'production', 'pending', True, now + timedelta(minutes=1),
                    pending_deadline=deadline.isoformat())
        self.assertEqual(maps.monitor(self.root, deadline)[0]['consumer'], 'consumer_pending_stale')
        self.record('consumer', 'production', 'complete', True, deadline)
        self.assertNotIn('consumer', maps.monitor(self.root, deadline)[0])
        private.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'armed_installation_changed'):
            maps.monitor(self.root, now)

    def test_browser_uses_existing_api_with_native_id_and_failures_propagate(self):
        fake = SimpleNamespace(audit=unittest.mock.Mock(return_value={'state': 'partial', 'reason': 'bad batch'}))
        native = uuid.uuid4()
        config = {'state': str(self.root), 'revision': maps.ROLE['browser'][0]}
        with patch.dict(sys.modules, {'hermes_google_audit': fake}):
            ok, outcome = maps.browser_run(config, native, 'a' * 64)
        self.assertFalse(ok)
        self.assertEqual(outcome, {'state': 'partial', 'reason': 'worker_failed'})
        runner = fake.audit.call_args.kwargs['runner']
        fake.audit.assert_called_once_with(self.root, maps.ROLE['browser'][0],
                                           scheduler=(maps.ROLE['browser'][1], native.hex), runner=runner)
        with patch.object(maps, 'isolated_browser_execute', return_value={'state': 'complete'}) as child:
            self.assertEqual(runner(self.root, limit=45, priority_ids=('v-one',), fetch=False), {'state': 'complete'})
        child.assert_called_once_with(self.root, config=config, seal='a' * 64,
                                      phase='production', limit=45, priority_ids=('v-one',), fetch=False)

    def test_browser_stop_code_requires_a_matching_early_stop(self):
        execution = {'state': 'blocked', 'execution_id': 'b' * 32}
        stopped = dict(state='partial', reason='browser_stopped_before_complete_result',
                       browser_execution_id=execution['execution_id'], browser_state='blocked')

        def check(child, result, expected):
            def audit(state, revision, *, scheduler, runner):
                if child is not None:
                    self.assertIs(runner(state, limit=45, fetch=False), child)
                return result

            with patch.dict(sys.modules, {'hermes_google_audit': SimpleNamespace(audit=audit)}), patch.object(
                maps, 'isolated_browser_execute', return_value=child
            ):
                ok, native_result = maps.browser_run({'state': str(self.root), 'revision': maps.ROLE['browser'][0]},
                                                     uuid.uuid4(), 'a' * 64)
            self.assertEqual(ok, result['state'] == 'complete')
            self.assertEqual(native_result.get('browser_stop_code'), expected)
            self.assertEqual(native_result.get('reason'), result.get('reason'))

        for detail, expected in (
            ('Google consent controls were not visible', 'google_consent_controls_missing'),
            ('Browser navigation failed', 'browser_navigation_failed'),
            ('Temporary browser navigation error persisted or the batch deadline prevented a retry',
             'browser_transient_navigation_or_deadline'),
            ('Browser returned an invalid page response', 'browser_invalid_page_response'),
            ('Browser batch deadline reached before all selected venues were attempted', 'browser_batch_deadline'),
            ('TimeoutError', 'browser_timeout'),
            ('Browser navigation failed\nhttps://private.invalid/?token=secret', 'browser_stop_unknown'),
            ('browser_navigation_failed', 'browser_stop_unknown'),
            (['Google consent controls were not visible'], 'browser_stop_unknown'),
            ({'detail': 'Google consent controls were not visible'}, 'browser_stop_unknown'),
            (None, 'browser_stop_unknown'),
        ):
            with self.subTest(detail=detail):
                check(dict(execution, detail=detail), stopped, expected)
        check(execution, dict(stopped, state='blocked'), 'browser_stop_unknown')

        child = dict(execution, detail='Browser navigation failed')
        for result in (
            dict(stopped, browser_execution_id='c' * 32),
            dict(stopped, browser_execution_id=[]),
            dict(stopped, reason='baseline_changed_during_audit'),
            dict(stopped, state='failed'),
            {'state': 'duplicate', 'previous_state': 'partial'},
        ):
            with self.subTest(result=result):
                check(child, result, None)
        check(dict(child, state='complete'), dict(stopped, browser_state='complete'), None)
        check(dict(child, state='complete'), {'state': 'complete'}, None)
        check(None, stopped, None)
        check(None, {'state': 'blocked', 'reason': 'stale_browser_child_receipt'}, None)

    @unittest.skipUnless(os.name == 'nt', 'Exercises the Windows scheduler task worker')
    def test_scheduled_production_browser_stop_receipt_and_notify_once(self):
        self.scheduled_browser_fixture(stops=True)

    @unittest.skipUnless(os.name == 'nt', 'Exercises the Windows scheduler task worker')
    def test_scheduled_unavailable_and_recovered_venues_reach_receipt_and_notify_once(self):
        self.scheduled_browser_fixture(stops=False)

    def scheduled_browser_fixture(self, *, stops):
        app = self.root / 'browser'
        state = self.root / 'production'
        app.mkdir()
        state.mkdir()
        revision = maps.ROLE['browser'][0] if stops else 'd' * 40
        for name in maps.BROWSER_FILES | set(maps.CODE):
            target = self.root if name in maps.CODE else app
            (target / name).write_bytes((SOURCE / name).read_bytes())
        (app / 'implementation.json').write_bytes(maps.encode({'commit': revision}))
        config = dict(version=1, code={name: maps.sha((self.root / name).read_bytes()) for name in maps.CODE},
                      browser=dict(python=sys.executable, state=str(state), revision=revision,
                                   hashes={path.name: maps.sha(path.read_bytes()) for path in app.iterdir()}))
        private = maps.encode(config)
        (self.root / 'private.json').write_bytes(private)
        seal = maps.sha(private)
        # Use a fixed date at 07:40 in the host timezone.
        now = datetime(2026, 12, 15, 7, 40).astimezone(timezone.utc)
        stamp = now.isoformat()
        proofs = dict((
            self.record('browser', 'rehearsal', 'diagnostic_verified', True, now - timedelta(hours=1)),
            self.record('consumer', 'rehearsal', 'retained_receipt_verified', True, now - timedelta(hours=1)),
        ))
        maps.immutable(self.root / 'armed.json', dict(config=seal, proofs=proofs,
                                                     armed_at=(now - timedelta(minutes=30)).isoformat()))
        rows = [dict(venue_id=f'fixture-{n:02}', pub_name='Fictional Inn' if n < 3 else f'Fictional Inn {n:02}',
                     place_name=f'Fixture Town {n:02}', postcode=f'ZZ1 {n % 10}AA') for n in range(45)]
        locations = {row['venue_id']: dict(lat=51.0, lng=-2.0, precision='venue') for row in rows}
        saved = 'https://www.google.com/maps?cid=42'
        if not stops:
            locations['fixture-00']['google_listing'] = {'maps_url': saved}
        bundle = dict(schema_version=1, rows=rows, locations=locations,
                      metadata={'directory_month_year': 'December 2026'})
        bundle['release_id'] = maps.sha(maps.encode(bundle).rstrip(b'\n'))
        registry = {'venues': {row['venue_id']: dict(listing=row, verified_pin=locations[row['venue_id']])
                               for row in rows}}
        if not stops:
            registry['venues']['fixture-00']['google_listing'] = dict(
                maps_url=saved, checked_at=stamp,
                **{key: rows[0][key] for key in ('pub_name', 'place_name', 'postcode')})
        commit = 'c' * 40
        lookups = []
        staged = {}

        def public_response(request, *, timeout):
            url = request.full_url
            lookups.append(url)
            document = {
                audit.MAIN_REF: {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': commit}},
                f'{audit.RAW_ROOT}/{commit}/directory-release.json': bundle,
                f'{audit.RAW_ROOT}/{commit}/venue-registry.json': registry,
                audit.PUBLIC_RELEASE: bundle,
            }[url]
            response = BytesIO(maps.encode(document))
            response.status = 200
            response.geturl = lambda: url
            return response

        def stopped_browser(data, observations, *, limit, venue_ids):
            self.assertEqual((limit, venue_ids), (45, ()))
            self.assertEqual(json.loads((data / 'directory-release.json').read_bytes()), bundle)
            self.assertEqual(json.loads((data / 'venue-registry.json').read_bytes()), registry)
            records = []
            for index, item in enumerate(review.build_queue(bundle, registry, {})[:27]):
                if index == 26:
                    category, checked = 'unavailable', None
                else:
                    category, checked = ('ambiguous' if index >= 23 else 'identity_and_pin_consistent'), stamp
                url = (item['google_named_search_url'] if index >= 23 else
                       'https://www.google.com/maps/place/Fictional+Inn')
                records.append(browser._record(item, category, stamp, checked, url, item['google_named_search_url']))
            runner.atomic_json(observations, dict(schema_version=1, observations=records))
            return dict(selected=45, attempted=27, checked=26, ambiguous=3, unavailable=1, stopped=True,
                        detail='Google presented an automated-traffic challenge')

        def routine_browser(data, observations, *, limit, venue_ids):
            self.assertEqual((limit, venue_ids), (45, ()))
            queue = review.build_queue(bundle, registry, {})
            by_url = {item['google_named_search_url']: item for item in queue}
            urls = []
            marker = '/@52,-3,17z/data=!4m2!1s0x1:0x2a!3d51!4d-2'

            def navigate(url, **options):
                urls.append(url)
                return {'success': True}

            def read_page(**options):
                item = rows[0] if urls[-1] == saved else by_url[urls[-1]]
                if urls[-1] != saved and item['venue_id'] in ('fixture-00', 'fixture-01', 'fixture-02', 'fixture-03'):
                    dom = {'url': 'https://www.google.com/maps', 'h1': ['Google Maps']}
                else:
                    dom = {'url': 'https://www.google.com/maps/place/Fictional+Inn' + marker,
                           'h1': [item['pub_name']], 'namedBusinessPanel': True,
                           'addressButtons': [{'label': 'Address: ' + item['postcode']}]}
                return {'success': True, 'result': dom}

            fixture = SimpleNamespace(browser_navigate=navigate, browser_console=read_page,
                                      browser_snapshot=lambda **_: {'success': True})
            elapsed = 0

            def sleep(seconds):
                nonlocal elapsed
                elapsed += seconds

            with patch.object(browser, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep)):
                result = browser.run(data, observations, limit=limit, browser=fixture, clock=lambda: stamp)
            self.assertEqual(len(urls), 46)
            self.assertEqual(urls.count(saved), 1)
            result['venue_diagnostics'].extend([
                {'venue_id': 'https://example.invalid/private', 'stage': 'saved_cid', 'code': 'no_bound_link'},
                {'venue_id': 'fixture-04', 'stage': 'saved_cid', 'code': 'raw browser text'},
                {'venue_id': 'fixture-05', 'stage': 'saved_cid', 'code': 'no_bound_link'},
            ])
            return result

        def child(command, *, stdin, cwd, **options):
            self.assertEqual(command, [sys.executable, '-I', '-S', '-B', '-c', worker.BROWSER_BOOTSTRAP,
                                       str(self.root / 'windows_maps.py')])
            self.assertEqual(json.load(stdin)['seal'], seal)
            self.assertEqual(json.loads((cwd / 'observations.json').read_bytes()), audit.EMPTY)
            staged['execution'] = runner.execute(cwd, limit=45, fetch=False,
                                                 browser_run=stopped_browser if stops else routine_browser)
            for name in ('observations.json', 'hermes-google-status.json'):
                staged[name] = (cwd / name).read_bytes()
            return subprocess.CompletedProcess(command, 0)

        spec = importlib.util.spec_from_file_location('fixture_worker', self.root / 'windows_maps.py')
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        native, repeat = uuid.uuid4(), uuid.uuid4()

        def task(instance):
            with patch.object(sys, 'argv', [str(self.root / 'windows_maps.py'), 'task', 'browser', 'production', seal]):
                self.assertEqual(worker.main(), 1)
            return json.loads((self.root / 'runs' / f'{instance}.json').read_bytes())

        def notify():
            with patch.object(sys, 'argv', ['windows_maps.py', 'notify-once']), redirect_stdout(StringIO()) as out:
                self.assertEqual(worker.main(), 0)
            return out.getvalue()

        # Load the sealed modules by their normal names from the fixture installation.
        with (
            patch.object(sys, 'path', [str(app), *sys.path]), patch.dict(sys.modules),
            patch.dict(os.environ, {'USERPROFILE': str(self.root), 'LOCALAPPDATA': str(self.root)}, clear=True),
            patch.object(urllib.request, 'build_opener', return_value=SimpleNamespace(open=public_response)),
        ):
            audit = importlib.import_module('hermes_google_audit')
            browser = importlib.import_module('hermes_google_browser')
            review = importlib.import_module('hermes_google_review')
            runner = importlib.import_module('hermes_google_runner')
            self.assertEqual(Path(audit.__file__).parent, app)
            with (
                patch.object(worker, 'utc_now', return_value=now), patch.object(audit, 'utc_now', return_value=now),
                patch.object(runner, 'now', return_value=stamp),
                patch.object(runner, 'build_status', side_effect=lambda data, document, **kw:
                             review.build_status(data, document, now=now, **kw)),
                patch.object(worker, 'attest', side_effect=[native, repeat]) as attest,
                patch.object(worker, 'browser_job', side_effect=lambda _: nullcontext('fixture-job')),
                patch.object(worker.subprocess, 'run', side_effect=child) as launch,
            ):
                result = task(native)
                self.assertEqual(result['slot'], '2026-12-15-00')
                self.assertEqual(result['state'], 'partial', (result, staged.get('execution')))
                self.assertIs(result['ok'], False)
                generic = 'browser_stopped_before_complete_result' if stops else 'venues_unavailable'
                self.assertEqual(result['reason'], generic)
                self.assertEqual(result['browser_execution_id'], staged['execution']['execution_id'])
                self.assertEqual(result['implementation_commit'], revision)
                if stops:
                    self.assertEqual(result['batch'], dict(selected=45, attempted=27, checked=26, ambiguous=3, unavailable=1))
                    self.assertEqual(result['browser_stop_code'], 'google_traffic_challenge')
                    alert = f'{generic} (google_traffic_challenge)'
                else:
                    self.assertEqual(result['batch'], dict(selected=45, attempted=45, checked=42, ambiguous=0, unavailable=3))
                    self.assertNotIn('browser_stop_code', result)
                    self.assertEqual({(entry['venue_id'], entry['stage'], entry['code'])
                                      for entry in result['venue_diagnostics']}, {
                        ('fixture-00', 'saved_cid', 'verified'),
                        *((f'fixture-{n:02}', 'saved_cid', 'no_bound_link') for n in range(1, 4)),
                    })
                    receipt_rows = json.loads(staged['observations.json'])['observations']
                    for row in receipt_rows:
                        self.assertNotIn('venue_diagnostics', row)
                        if row['category'] == 'unavailable':
                            self.assertIsNone(row['checked_at'])
                            self.assertEqual(row['result_url'], '')
                            self.assertIn('/maps/search/', row['source_url'])
                    alert = f'{generic} (3 unavailable, no_bound_link=3)'
                self.assertEqual(worker.monitor(self.root, now)[0], {'browser': generic})
                self.assertEqual(notify(), 'BassBeerMap Windows scheduler fault ' +
                                 maps.encode({'browser': alert}).decode())
                self.assertEqual(notify(), '')
                duplicate = task(repeat)
                self.assertEqual((duplicate['state'], duplicate['previous_state']), ('duplicate', 'partial'))
                self.assertNotIn('browser_stop_code', duplicate)
                self.assertNotIn('venue_diagnostics', duplicate)
                self.assertEqual(notify(), '')
                self.assertEqual(attest.call_args_list, [unittest.mock.call('browser', 'production', seal)] * 2)
                launch.assert_called_once()

        self.assertEqual(lookups, [audit.MAIN_REF, *(f'{audit.RAW_ROOT}/{commit}/{name}' for name in
                                                   maps.BROWSER_INPUTS), audit.PUBLIC_RELEASE] * 2)
        run_path = self.root / 'runs' / f'{native}.json'
        self.assertTrue(run_path.with_suffix('.started').is_file())
        with self.assertRaises(FileExistsError):
            worker.immutable(run_path, {})
        self.assertEqual(run_path.read_bytes(), maps.encode(result))
        self.assertEqual(len(list((self.root / 'alerts').glob('browser-*.json'))), 1)
        for name in ('last-run.json', 'current.json'):
            saved = json.loads((state / name).read_bytes())
            self.assertEqual(saved['reason'], generic)
            self.assertNotIn('detail', saved)
            self.assertNotIn('browser_stop_code', saved)
            self.assertNotIn('venue_diagnostics', saved)
        for name in ('observations.json', 'hermes-google-status.json'):
            self.assertEqual((state / 'snapshot-0' / name).read_bytes(), staged[name])

    def test_diagnostic_uses_one_child_and_existing_parent_verifier(self):
        result = dict(state='complete', implementation_commit='d' * 40, source_commit=None,
                      release_id='fixture', execution_id='a' * 32, observations_sha256='b' * 64,
                      status_sha256='c' * 64, batch=dict(selected=1, attempted=1, checked=1))
        def write(path, data):
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(maps.encode(data))

        fake = SimpleNamespace(
            baseline=lambda: ({'release_id': 'fixture'}, {'bundle': True}, {'registry': True}),
            atomic_json=write, read_json=lambda path: json.loads(path.read_bytes()),
            INPUT_FILES=maps.BROWSER_INPUTS, EMPTY={'observations': []},
            verified_result=unittest.mock.Mock(return_value=(None, {}, [{'venue_id': 'v-proof'}])),
        )
        config = {'venue': 'v-proof', 'revision': 'd' * 40}
        with patch.dict(sys.modules, {'hermes_google_audit': fake}), patch.object(
            maps, 'ROOT', self.root
        ), patch.object(maps, 'isolated_browser_execute', return_value=result) as child:
            ok, receipt = maps.diagnostic(config, 'a' * 64)
        self.assertTrue(ok)
        self.assertEqual(receipt['state'], 'diagnostic_verified')
        work, = child.call_args.args
        child.assert_called_once_with(work, limit=1, venue_ids=('v-proof',), config=config, seal='a' * 64,
                                      phase='rehearsal', fetch=False)
        self.assertEqual(fake.verified_result.call_args.args, (work, result, {'bundle': True}, fake.EMPTY))
        self.assertFalse(work.exists())

    def fixture_browser_child(self, production_workspace_length=None):
        app = self.root / 'browser'
        app.mkdir()
        revision = maps.ROLE['browser'][0]
        runtime = self.root / 'runtime'
        runtime.mkdir()
        state = self.root / 'production'
        if production_workspace_length is not None:
            padding = production_workspace_length - len(str(self.root / 'audit-work-abcdefgh')) - 1
            self.assertGreater(padding, 0)
            state = self.root / ('s' * padding)
        state.mkdir()
        (app / 'implementation.json').write_bytes(maps.encode({'commit': revision}))
        (app / 'hermes_google_runner.py').write_text(r"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

def execute(work, limit, venue_ids, fetch, *, priority_ids):
    global lease
    assert fetch is False and 'HERMES_CRON_JOB_ID' not in os.environ and 'DUMMY_SECRET' not in os.environ
    started = datetime.now(timezone.utc).isoformat()
    path = work / 'browser-home' / 'pm-runtime' / '.leases' / 'lease'
    path.parent.mkdir(parents=True)
    lease = path.open('w')
    lease.write('held until the interpreter exits')
    lease.flush()
    if venue_ids == ('v-timeout',):
        time.sleep(60)
    if priority_ids == ('v-long',):
        base = work / 'browser-home' / 'installs' / 'fixture' / 'pm-runtime' / 'generations'
        suffix = Path('Lib/site-packages/packaging-26.0.dist-info/licenses/LICENSE.APACHE')
        license = base / ('g' * (260 - len(str(base / suffix)) - 1)) / suffix
        assert len(str(license)) == 260
        extended = Path('\\\\?\\' + str(license))
        extended.parent.mkdir(parents=True)
        extended.write_text('browser fixture', encoding='ascii')
    (work / 'last-run.json').write_text(json.dumps({
        'schema_version': 1, 'provider': 'hermes-browser', 'state': 'complete',
        'execution_id': 'a' * 32, 'implementation_commit': '%s',
        'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat(),
        'selection': [limit, venue_ids, priority_ids],
    }), encoding='utf-8')
""" % revision, encoding='ascii')
        browser_config = dict(python=str(Path(sys.executable)), state=str(state), runtime=str(runtime),
                              venue='v-proof', revision=revision,
                              hashes={file.name: maps.sha(file.read_bytes()) for file in app.iterdir()})
        code = {}
        for name in maps.CODE:
            contents = (SOURCE / name).read_bytes()
            (self.root / name).write_bytes(contents)
            code[name] = maps.sha(contents)
        config = maps.encode(dict(version=1, code=code, browser=browser_config))
        (self.root / 'private.json').write_bytes(config)
        return browser_config, maps.sha(config), state

    def stage_browser_work(self, work):
        (work / 'data').mkdir()
        for name in maps.BROWSER_INPUTS:
            (work / 'data' / name).write_bytes(b'{}')
        (work / 'observations.json').write_bytes(b'{"observations":[]}')

    @unittest.skipUnless(os.name == 'nt', 'Exercises the Windows process job and inherited runtime lease')
    def test_browser_child_exits_before_cleanup_in_both_modes(self):
        config, seal, state = self.fixture_browser_child()
        clock = SimpleNamespace(parse_utc=datetime.fromisoformat)
        for phase, parent, prefix, selection in (
            ('rehearsal', self.root / 'runs', 'bass-maps-proof-', {'limit': 1, 'venue_ids': ('v-proof',)}),
            ('production', state, 'audit-work-', {'limit': 45, 'priority_ids': ('v-due',)}),
        ):
            with self.subTest(phase=phase), patch.object(maps, 'ROOT', self.root), patch.dict(
                sys.modules, {'hermes_google_review': clock}
            ), patch.dict(os.environ, DUMMY_SECRET='fixture', HERMES_CRON_JOB_ID='fabricated'):
                with TemporaryDirectory(dir=parent, prefix=prefix) as path:
                    work = Path(path)
                    self.stage_browser_work(work)
                    receipt = maps.isolated_browser_execute(work, config=config, seal=seal, phase=phase, **selection)
                    self.assertEqual(receipt['selection'], [
                        selection['limit'], list(selection.get('venue_ids', ())),
                        list(selection.get('priority_ids', ())),
                    ])
                    self.assertFalse((work / 'browser-home').exists())
                self.assertFalse(work.exists())

    @unittest.skipUnless(os.name == 'nt', 'Exercises actual Windows extended-length path deletion')
    def test_production_workspace_removes_only_browser_home_with_a_max_path_file(self):
        config, seal, state = self.fixture_browser_child(production_workspace_length=98)
        cleanup = maps.cleanup_browser_home

        def check_profile(work):
            profile = Path('\\\\?\\' + str(work / 'browser-home'))
            license, = profile.rglob('LICENSE.APACHE')
            self.assertEqual(len(str(license)[4:]), 260)
            self.assertEqual(license.read_text(encoding='ascii'), 'browser fixture')
            with patch.object(maps.shutil, 'rmtree', wraps=maps.shutil.rmtree) as remove:
                cleanup(work)
            remove.assert_called_once_with(profile)

        clock = SimpleNamespace(parse_utc=datetime.fromisoformat)
        with patch.object(maps, 'ROOT', self.root), patch.dict(sys.modules, {'hermes_google_review': clock}):
            with TemporaryDirectory(dir=state, prefix='audit-work-') as folder:
                work = Path(folder)
                self.assertEqual(len(str(work)), 98)
                self.stage_browser_work(work)
                prior = (work / 'observations.json').read_bytes()
                inputs = {path.name: path.read_bytes() for path in (work / 'data').iterdir()}
                with patch.object(maps, 'cleanup_browser_home', side_effect=check_profile) as remove_home:
                    receipt = maps.isolated_browser_execute(work, config=config, seal=seal, phase='production',
                                                           limit=45, priority_ids=('v-long',))
                remove_home.assert_called_once_with(work)
                self.assertEqual(receipt['state'], 'complete')
                self.assertFalse((work / 'browser-home').exists())
                self.assertEqual((work / 'observations.json').read_bytes(), prior)
                self.assertEqual({path.name: path.read_bytes() for path in (work / 'data').iterdir()}, inputs)
                self.assertTrue((work / 'last-run.json').is_file())
            self.assertFalse(work.exists())

    @unittest.skipUnless(os.name == 'nt', 'Exercises the Windows reparse attribute check')
    def test_browser_cleanup_rejects_a_reparse_entry_before_traversal(self):
        profile = self.root / 'browser-home'
        profile.mkdir()
        sentinel = profile / 'untouched'
        sentinel.touch()
        entry = unittest.mock.Mock()
        entry.stat.return_value = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        entries = unittest.mock.MagicMock()
        entries.__enter__.return_value = [entry]
        with patch.object(maps.os, 'scandir', return_value=entries) as scan:
            with self.assertRaisesRegex(ValueError, 'reparse_point_in_browser_home'):
                maps.cleanup_browser_home(self.root)
        scan.assert_called_once()
        entry.stat.assert_called_once_with(follow_symlinks=False)
        self.assertTrue(sentinel.exists())

    @unittest.skipUnless(os.name == 'nt', 'Exercises actual Windows file sharing')
    def test_browser_cleanup_retries_a_transient_sharing_violation(self):
        profile = self.root / 'browser-home'
        profile.mkdir()
        sentinel = self.root / 'observations.json'
        sentinel.touch()
        with (profile / 'lease').open('w') as lease:
            with patch.object(maps.time, 'sleep', side_effect=lambda _: lease.close()) as sleep:
                maps.cleanup_browser_home(self.root)
            sleep.assert_called_once_with(0.05)
        self.assertFalse(profile.exists())
        self.assertTrue(sentinel.is_file())

    @unittest.skipUnless(os.name == 'nt', 'Exercises a persistent Windows sharing violation')
    def test_browser_cleanup_propagates_a_persistent_sharing_violation(self):
        profile = self.root / 'browser-home'
        profile.mkdir()
        with (profile / 'lease').open('w'), patch.object(maps.time, 'sleep') as sleep:
            with self.assertRaises(PermissionError) as raised:
                maps.cleanup_browser_home(self.root)
            self.assertEqual(raised.exception.winerror, 32)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.05, 0.1, 0.2, 0.4])
        self.assertTrue((profile / 'lease').is_file())

    @unittest.skipUnless(os.name == 'nt', 'Exercises Windows retry safety checks')
    def test_browser_cleanup_rechecks_reparse_points_before_retrying(self):
        profile = self.root / 'browser-home'
        profile.mkdir()
        entry = unittest.mock.Mock()
        entry.stat.return_value = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        entries = unittest.mock.MagicMock()
        entries.__enter__.return_value = [entry]
        with os.scandir(profile) as initial, patch.object(maps.os, 'scandir', side_effect=[initial, entries]):
            with patch.object(maps.shutil, 'rmtree', side_effect=OSError(13, 'fixture', None, 32)) as remove:
                with patch.object(maps.time, 'sleep') as sleep:
                    with self.assertRaisesRegex(ValueError, 'reparse_point_in_browser_home'):
                        maps.cleanup_browser_home(self.root)
            remove.assert_called_once()
            sleep.assert_called_once_with(0.05)

    @unittest.skipUnless(os.name == 'nt', 'Exercises child timeout and Windows process-job cleanup')
    def test_browser_timeout_drains_the_child_before_workspace_cleanup(self):
        config, _, _ = self.fixture_browser_child()
        config['venue'] = 'v-timeout'
        path = self.root / 'private.json'
        wrapper = json.loads(path.read_bytes())
        wrapper['browser'] = config
        path.write_bytes(maps.encode(wrapper))
        seal = maps.sha(path.read_bytes())
        cleanup = maps.cleanup_browser_home

        def check_lease(work):
            self.assertTrue((work / 'browser-home/pm-runtime/.leases/lease').is_file())
            cleanup(work)

        with patch.object(maps, 'ROOT', self.root), patch.object(maps, 'BROWSER_TIMEOUT', 3):
            with TemporaryDirectory(dir=self.root / 'runs', prefix='bass-maps-proof-') as folder:
                work = Path(folder)
                self.stage_browser_work(work)
                with patch.object(maps, 'cleanup_browser_home', side_effect=check_lease) as remove_home:
                    with self.assertRaisesRegex(ValueError, 'browser_child_timeout'):
                        maps.isolated_browser_execute(work, config=config, seal=seal, phase='rehearsal',
                                                      limit=1, venue_ids=('v-timeout',))
                remove_home.assert_called_once_with(work)
                self.assertFalse((work / 'browser-home').exists())
            self.assertFalse(work.exists())

    def test_browser_rejects_stale_or_out_of_scope_workspace(self):
        config, _, state = self.fixture_browser_child()
        with TemporaryDirectory(dir=state, prefix='audit-work-') as path:
            work = Path(path)
            self.stage_browser_work(work)
            (work / 'last-run.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'unexpected_browser_workspace_inventory'):
                maps.browser_workspace(work, config, 'production')
            with patch.object(maps, 'ROOT', self.root):
                with self.assertRaisesRegex(ValueError, 'invalid_browser_workspace'):
                    maps.browser_workspace(work, config, 'rehearsal')
        now = datetime(2026, 12, 12, 8, 12, tzinfo=timezone.utc)
        receipt_path = self.root / 'last-run.json'
        receipt_path.write_bytes(b'{"state":"complete","state":"failed"}')
        with self.assertRaisesRegex(ValueError, 'duplicate_browser_json_key'):
            maps.browser_execution_receipt(receipt_path, config, now, now)
        receipt_path.write_bytes(maps.encode({
            'schema_version': 1, 'provider': 'hermes-browser', 'implementation_commit': config['revision'],
            'state': 'complete', 'execution_id': 'a' * 32,
            'started_at': (now - timedelta(seconds=2)).isoformat(),
            'finished_at': (now - timedelta(seconds=1)).isoformat(),
        }))
        with patch.dict(sys.modules, {'hermes_google_review': SimpleNamespace(parse_utc=datetime.fromisoformat)}):
            with self.assertRaisesRegex(ValueError, 'stale_browser_child_receipt'):
                maps.browser_execution_receipt(receipt_path, config, now, now)

    def test_consumer_rehearsal_only_reads_and_verifies_retained_receipt(self):
        digest = 'a' * 64
        (self.root / f'receipt-{digest}.json').write_bytes(maps.encode({
            'payload': {}, 'state': 'complete',
            'attempts': [{'run_id': 123, 'correlation': 'x', 'receipt': {'state': 'complete'}}],
        }))
        run = {'status': 'completed', 'conclusion': 'success'}
        actions = SimpleNamespace(run=unittest.mock.Mock(return_value=run))
        fake = SimpleNamespace(load_strict=json.loads, validate_payload=lambda payload: payload,
                               digest=lambda payload: digest, verify_receipt=lambda receipt, *args: receipt,
                               Actions=lambda: actions, verify_run=unittest.mock.Mock())
        with patch.dict(sys.modules, {'hermes_bass_maps_cases': fake}):
            ok, result = maps.consumer_proof({'state_dir': str(self.root), 'receipt': digest})
        self.assertTrue(ok)
        self.assertEqual(result['actions_run_id'], 123)
        actions.run.assert_called_once_with(123)
        fake.verify_run.assert_called_once_with(run, 'x', 123)

    def test_pending_deadline_and_preceding_attempt_failure_are_retained(self):
        file = self.root / f'receipt-{"a" * 64}.json'
        initial = datetime(2026, 12, 12, 8, 12, tzinfo=timezone.utc)
        deadline = initial + timedelta(hours=2)
        attempts = [{'started': initial.isoformat()}]

        def scheduled(*args, discrepancies_only):
            self.assertTrue(discrepancies_only)
            print(json.dumps({'state': 'pending', 'receipts': [
                {'error': None, 'state': 'pending', 'path': file.name, 'run_id': 123},
            ]}))
            return 0

        fake = SimpleNamespace(load_strict=json.loads, scheduled=scheduled, parse_utc=datetime.fromisoformat,
                               STALLED=timedelta(hours=2))
        cfg = dict(audit_state=str(self.root), state_dir=str(self.root), home=self.root, app_id=123,
                   key_file=self.root / 'unused-key.pem', packages=None, repo=self.root)
        with patch.dict(sys.modules, {'hermes_bass_maps_cases': fake}), patch.object(maps, 'utc_now') as now:
            file.write_bytes(maps.encode({'attempts': attempts}))
            now.return_value = deadline - timedelta(seconds=1)
            ok, result = maps.consumer_run(cfg)
            self.assertTrue(ok)
            self.assertEqual(result['pending_deadline'], deadline.isoformat())
            now.return_value = deadline
            ok, result = maps.consumer_run(cfg)
            self.assertFalse(ok)
            self.assertEqual(result['reason'], 'consumer_pending_stale')
            attempts[0]['terminal'] = 'failure'
            attempts.append({'started': (initial + timedelta(minutes=15)).isoformat()})
            file.write_bytes(maps.encode({'attempts': attempts}))
            ok, result = maps.consumer_run(cfg)
            self.assertFalse(ok)
            self.assertEqual(result['reason'], 'consumer_receipt_failed')
            self.assertEqual(result['pending_deadline'], deadline.isoformat())

    def test_revised_consumer_requires_exact_origin_main_and_ancestry(self):
        selected = '1' * 40
        installed = maps.ROLE['consumer'][0]
        git = self.root / 'git.exe'
        for revision, responses, reason in (
            ('main', [], 'full_consumer_revision_required'),
            (installed, [], 'consumer_revision_must_descend_from_installed_pin'),
            (selected, [(b'2' * 40) + b'\n'], 'consumer_revision_not_local_origin_main'),
            (selected, [selected.encode(), subprocess.CalledProcessError(1, 'merge-base')],
             'consumer_revision_must_descend_from_installed_pin'),
        ):
            with self.subTest(revision=revision, reason=reason), patch.object(
                maps, 'git_read', side_effect=responses
            ), patch.object(maps, 'verified_objects') as payload:
                with self.assertRaisesRegex(ValueError, reason):
                    maps.revised_consumer_objects(self.root, git, revision)
                payload.assert_not_called()
        with patch.object(maps, 'git_read', side_effect=[selected.encode(), b'']) as git_read, patch.object(
            maps, 'verified_objects'
        ) as payload:
            maps.revised_consumer_objects(self.root, git, selected)
        self.assertEqual(git_read.call_args_list, [
            unittest.mock.call(self.root, git, 'show-ref', '--verify', '--hash', 'refs/remotes/origin/main'),
            unittest.mock.call(self.root, git, 'merge-base', '--is-ancestor', installed, selected),
        ])
        payload.assert_called_once_with(self.root, git, 'consumer', None, revision=selected)

    def test_revised_browser_requires_exact_origin_main_and_ancestry(self):
        revision = '2' * 40
        historical = maps.ROLE['browser'][0]
        for selected, responses, reason in (
            ('main', [], 'full_browser_revision_required'),
            (historical, [], 'browser_revision_must_descend_from_installed_pin'),
            (revision, [b'1' * 40], 'browser_revision_not_local_origin_main'),
            (revision, [revision.encode(), subprocess.CalledProcessError(1, 'merge-base')],
             'browser_revision_must_descend_from_installed_pin'),
        ):
            with self.subTest(selected=selected, reason=reason), patch.object(
                maps, 'git_read', side_effect=responses
            ), patch.object(maps, 'verified_objects') as payload:
                with self.assertRaisesRegex(ValueError, reason):
                    maps.revised_browser_objects(self.root, self.root / 'git.exe', selected)
                payload.assert_not_called()

    def test_unavailable_notice_handles_legacy_and_unknown_reasons(self):
        self.assertEqual(maps.unavailable_notice({}), 'venues_unavailable')
        record = {'batch': {'unavailable': 2}, 'venue_diagnostics': [
            {'venue_id': 'fictional', 'stage': 'saved_cid', 'code': 'destination_unverified'},
            {'venue_id': 'fictional', 'stage': 'saved_cid', 'code': 'marker_missing'},
            {'venue_id': 'other', 'stage': 'discovery', 'code': 'https://private.invalid'},
        ]}
        self.assertEqual(maps.unavailable_notice(record),
                         'venues_unavailable (2 unavailable, destination_unverified=1, unknown=1)')

    def test_monitor_shim_fails_visibly_and_passes_through_worker_stdout(self):
        env = dict(os.environ, LOCALAPPDATA=str(self.root))
        command = [sys.executable, '-I', '-S', '-B', str(SOURCE / 'windows_maps_monitor.py')]
        missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(missing.returncode, 1)
        self.assertIn('could not run', missing.stderr)
        install = self.root / 'BassBeerMap-MapsScheduler-v1'
        install.mkdir()
        worker = install / 'windows_maps.py'
        worker.write_text("print('fixture notice')\n", encoding='ascii')
        passed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual((passed.returncode, passed.stdout.strip(), passed.stderr), (0, 'fixture notice', ''))
        worker.write_text("raise SystemExit(7)\n", encoding='ascii')
        failed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(failed.returncode, 7)
        self.assertIn('worker failed', failed.stderr)

    @unittest.skipUnless(os.name == 'nt', 'Stages a Windows installation into a disposable directory')
    def test_stage_seals_config_without_reading_the_key(self):
        home = self.root / 'fixture-hermes'
        destination = self.root / 'standalone'
        runtime = home / 'bass-audit-runtime-bf0203a794'
        browser_dir = home / maps.BROWSER_DIR
        consumer_dir = home / 'bass-maps-audit-cases'
        browser_python = home / 'hermes-agent/.venv/Scripts/python.exe'
        consumer_python = home / 'bass-owner-decisions/runtime/Scripts/python.exe'
        key = home / 'keys/key-that-does-not-exist.pem'
        git = self.root / 'git.exe'
        for file in (git, browser_python, consumer_python, runtime / 'tools/browser_tool.py',
                     runtime / 'tools/browser_tool_lifecycle.py'):
            file.parent.mkdir(exist_ok=True, parents=True)
            file.touch()
        browser_dir.mkdir(parents=True)
        browser_rev, browser_job = maps.ROLE['browser']
        consumer_rev, consumer_job = maps.ROLE['consumer']
        revision = '1' * 40

        def fixture_payload(pin):
            return {'fixture.py': b'import sys\n', 'implementation.json': maps.encode({'commit': pin})}

        browser_payload, consumer_payload = map(fixture_payload, (browser_rev, consumer_rev))
        browser = dict(state=browser_dir, revision=browser_rev, python=browser_python, runtime=runtime,
                       job_id=browser_job, hashes=maps.object_hashes(browser_payload))
        consumer = dict(app_dir=consumer_dir / ('app-' + consumer_rev), python=consumer_python,
                        hashes=maps.object_hashes(consumer_payload),
                        audit_state=browser_dir / 'state', state_dir=consumer_dir, home=home, app_id=123,
                        key_file=key, packages=None, repo=self.root / 'bass-automatic-maps-cases', job=consumer_job)
        for path, values in (
            (browser_dir / 'run-bass-google-audit.py', browser),
            (home / 'scripts/bass_maps_cases_daily.py', consumer),
        ):
            source = '\n'.join(f'{name} = {(str(val) if isinstance(val, Path) else val)!r}'
                               for name, val in values.items())
            path.write_text(source + '\nraise RuntimeError()\n', encoding='utf-8')
        options = SimpleNamespace(hermes_home=home, destination=destination, venue='v-fixture', receipt='a' * 64,
                                  browser_python=None, browser_runtime=None, repo=self.root, git=git,
                                  consumer_revision=None, browser_repo=None, browser_revision=None)
        with patch.object(maps, 'verified_objects', side_effect=[browser_payload, consumer_payload]), patch(
            'builtins.print'
        ):
            self.assertEqual(maps.stage(options), 0)
        cfg = maps.sealed_config(root=destination)
        self.assertEqual(cfg['consumer']['key_file'], str(key))
        self.assertFalse(key.exists())
        self.assertEqual(maps.checked_payload('browser', cfg['browser'], destination), destination / 'browser')
        self.assertEqual(cfg['consumer']['revision'], consumer_rev)

        options.consumer_revision = revision
        options.destination = self.root / 'revised'
        with patch.object(maps, 'verified_objects', side_effect=[
            browser_payload, ValueError('git_and_launcher_hashes_differ'),
        ]), patch('builtins.print'), patch.object(maps, 'revised_consumer_objects') as revised:
            with self.assertRaisesRegex(ValueError, 'git_and_launcher_hashes_differ'):
                maps.stage(options)
            revised.assert_not_called()
        revised_payload = fixture_payload(revision)
        with patch.object(maps, 'verified_objects', side_effect=[browser_payload, consumer_payload, revised_payload]
                          ) as verified, patch.object(maps, 'git_read', side_effect=[revision.encode(), b'',
                                                                                    revision.encode()]) as git_read:
            with patch('builtins.print'):
                self.assertEqual(maps.stage(options), 0)
        self.assertEqual(verified.call_args_list, [
            unittest.mock.call(self.root, git, 'browser', browser['hashes']),
            unittest.mock.call(self.root, git, 'consumer', consumer['hashes']),
            unittest.mock.call(self.root, git, 'consumer', None, revision=revision),
        ])
        self.assertEqual(git_read.call_count, 3)
        cfg = maps.sealed_config(root=options.destination)
        self.assertEqual(cfg['consumer']['revision'], revision)
        self.assertEqual(cfg['consumer']['hashes'], maps.object_hashes(revised_payload))
        self.assertEqual(cfg['browser']['revision'], browser_rev)

        options.browser_repo = self.root / 'browser-checkout'
        options.browser_repo.mkdir()
        options.destination = self.root / 'revised-browser'
        with self.assertRaisesRegex(ValueError, 'browser_repo_and_revision_required_together'):
            maps.stage(options)
        options.browser_revision = '2' * 40
        new_pin = options.browser_revision.encode()
        old_consumer_pin = revision.encode()
        new_browser = fixture_payload(options.browser_revision)
        with patch.object(maps, 'verified_objects', side_effect=[
            browser_payload, consumer_payload, revised_payload, new_browser,
        ]) as verified, patch.object(maps, 'git_read', side_effect=[
            old_consumer_pin, b'', new_pin, b'', old_consumer_pin, new_pin,
        ]) as git_read, patch('builtins.print'):
            self.assertEqual(maps.stage(options), 0)
        git_read.assert_has_calls([
            unittest.mock.call(options.browser_repo, git, 'show-ref', '--verify', '--hash', maps.ORIGIN_MAIN),
            unittest.mock.call(options.browser_repo, git, 'merge-base', '--is-ancestor', browser_rev, options.browser_revision),
            unittest.mock.call(self.root, git, 'show-ref', '--verify', '--hash', maps.ORIGIN_MAIN),
            unittest.mock.call(options.browser_repo, git, 'show-ref', '--verify', '--hash', maps.ORIGIN_MAIN),
        ])
        verified.assert_has_calls([
            unittest.mock.call(self.root, git, 'browser', browser['hashes']),
            unittest.mock.call(self.root, git, 'consumer', consumer['hashes']),
            unittest.mock.call(self.root, git, 'consumer', None, revision=revision),
            unittest.mock.call(options.browser_repo, git, 'browser', None, revision=options.browser_revision),
        ])
        cfg = maps.sealed_config(root=options.destination)
        self.assertEqual(cfg['consumer']['revision'], revision)
        self.assertEqual(cfg['consumer']['hashes'], maps.object_hashes(revised_payload))
        self.assertEqual(cfg['browser']['revision'], options.browser_revision)
        self.assertEqual(cfg['browser']['hashes'], maps.object_hashes(new_browser))
        maps.checked_payload('browser', cfg['browser'], options.destination)

    @unittest.skipUnless(os.name == 'nt', 'Uses Windows PowerShell without registering tasks')
    def test_disabled_task_xml(self):
        ps = str(maps.system_powershell())
        script = self.root / 'windows_maps_task.ps1'
        check = subprocess.run(
            [ps, '-NoProfile', '-NonInteractive', '-Command',
             "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value + ':' + [TimeZoneInfo]::Local.Id"],
            check=True, capture_output=True, text=True,
        )
        sid, zone = check.stdout.strip().split(':', 1)
        if zone != 'GMT Standard Time':
            self.skipTest('Task generator requires the Windows London time zone')
        code = {name: (SOURCE / name).read_bytes() for name in maps.CODE}
        for name, data in code.items():
            (self.root / name).write_bytes(data)
        config = {'version': 1, 'sid': sid, 'code': {name: maps.sha(data) for name, data in code.items()}}
        (self.root / 'private.json').write_bytes(maps.encode(config))
        ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        for role in maps.ROLE:
            for phase in ('rehearsal', 'production'):
                result = subprocess.run([ps, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
                                         '-File', str(script), '-Operation', 'Xml', '-Role', role, '-Phase', phase],
                                        check=True, capture_output=True, text=True)
                root = ET.fromstring(result.stdout)
                self.assertEqual(root.findtext('t:Settings/t:Enabled', namespaces=ns), 'false')
                self.assertEqual(root.findtext('t:Settings/t:MultipleInstancesPolicy', namespaces=ns), 'IgnoreNew')
                self.assertEqual(root.findtext('t:Principals/t:Principal/t:LogonType', namespaces=ns),
                                 'InteractiveToken')
                triggers = root.find('t:Triggers', ns)
                self.assertEqual([trigger.attrib for trigger in triggers],
                                 [] if phase == 'rehearsal' else [{'id': 'daily'}, {'id': 'logon'}])
                interval = root.findtext('t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval', namespaces=ns)
                self.assertEqual(interval, 'PT15M' if (role, phase) == ('consumer', 'production') else None)


class MonitorRetryTest(unittest.TestCase):
    @staticmethod
    def at(hour, minute, second=0, microsecond=0):
        return datetime(2026, 12, 15, hour, minute, second, microsecond, tzinfo=timezone.utc)

    def fixture(self, root):
        self.install = root / 'BassBeerMap-MapsScheduler-v1'
        self.state = root / 'fixture-hermes/bass-maps-audit-cases'
        scripts = self.state.parent / 'scripts'
        scripts.mkdir(parents=True)
        self.state.mkdir()
        self.shim = scripts / 'windows_maps_monitor.py'
        self.shim.write_bytes((SOURCE / self.shim.name).read_bytes())
        spec = importlib.util.spec_from_file_location('fixture_monitor', self.shim)
        self.monitor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.monitor)
        for name in ('runs', 'alerts'):
            (self.install / name).mkdir(parents=True)
        code = {name: (SOURCE / name).read_bytes() for name in maps.CODE}
        for name, raw in code.items():
            (self.install / name).write_bytes(raw)
        private = self.install / 'private.json'
        private.write_bytes(maps.encode({'version': 1, 'code': {name: maps.sha(raw) for name, raw in code.items()}}))
        proofs = {}
        for role, state in (('browser', 'diagnostic_verified'), ('consumer', 'retained_receipt_verified')):
            path = self.native(role, state, True, self.at(7, 0), phase='rehearsal')
            proofs[path.stem] = maps.sha(path.read_bytes())
        (self.install / 'armed.json').write_bytes(maps.encode(dict(
            armed_at=self.at(7, 15).isoformat(), config=maps.sha(private.read_bytes()), proofs=proofs,
        )))
        self.native('browser', 'complete', True, self.at(7, 40))
        first = self.at(8, 12, 3, 475272)
        retry = self.at(8, 27, 7)
        ids = list(range(8101, 8109))
        self.receipts = []
        self.initial = self.native('consumer', 'pending', True, self.at(8, 12), slot='2026-12-15-00',
                                   parts=8, failed_parts=0, pending_parts=8, attention=0, actions_run_ids=ids,
                                   pending_deadline=(first + timedelta(hours=2)).isoformat())
        self.failed = self.native('consumer', 'pending', False, self.at(8, 27, 3, 522668),
                                  finished_at=self.at(8, 27, 23, 556940).isoformat(), slot='2026-12-15-01',
                                  parts=8, failed_parts=2, pending_parts=2, attention=2,
                                  actions_run_ids=ids[:6] + [8110, 8111],
                                  pending_deadline=(first + timedelta(hours=2)).isoformat(),
                                  reason='consumer_receipt_failed')
        for part, run_id in enumerate(ids, 1):
            payload = dict(v=4, audit='a' * 32, browser='b' * 32, part=part, parts=8, source='c' * 40,
                           release='d' * 64, finished=self.at(8, 0).isoformat(), cases=[])
            digest = maps.sha(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode())
            path = self.state / f'receipt-{digest}.json'
            attempt = dict(correlation=uuid.uuid4().hex, started=first.isoformat(), run_id=run_id)
            attempt['receipt'] = self.receipt(payload, digest, attempt, 'complete' if part <= 6 else 'blocked')
            record = dict(payload=payload, attempts=[attempt], state='complete')
            if part > 6:
                attempt['terminal'] = 'failure'
                attempt['receipt']['reason'] = 'HTTPError'
                record['state'] = 'pending'
                record['attempts'].append(dict(correlation=uuid.uuid4().hex, started=retry.isoformat(),
                                               run_id=8110 + part - 7))
            path.write_bytes(maps.encode(record))
            self.receipts.append(path)

    @staticmethod
    def receipt(payload, digest, attempt, state):
        return dict(v=4, state=state, payload_sha256=digest, run_id=attempt['run_id'],
                    correlation=attempt['correlation'], cases=[],
                    **{field: payload[field] for field in ('audit', 'browser', 'part')})

    def native(self, role, state, ok, started, **details):
        instance = str(uuid.uuid4())
        record = dict(v=1, provider='windows-task-scheduler', role=role, job_id=maps.ROLE[role][1],
                      phase='production', instance=instance, implementation_commit='e' * 40,
                      started_at=started.isoformat(), finished_at=(started + timedelta(seconds=12)).isoformat(),
                      state=state, ok=ok)
        record.update(details)
        path = self.install / 'runs' / f'{instance}.json'
        path.write_bytes(maps.encode(record))
        return path

    def next_pending(self, **changes):
        run = json.loads(self.failed.read_bytes())
        run.update(started_at=self.at(8, 42).isoformat(), finished_at=self.at(8, 42, 9).isoformat(),
                   slot='2026-12-15-02', instance=str(uuid.uuid4()))
        run.update(changes)
        path = self.failed.parent / f'{run["instance"]}.json'
        path.write_bytes(maps.encode(run))

    def poll(self, now):
        commands = []
        fixture_worker = self.install / 'windows_maps.py'
        sealed = maps.sealed_config

        def cli(args, **kwargs):
            # Run the real workbench worker CLI with a fixture root and clock.
            self.assertEqual(args[:-1], [sys.executable, '-I', '-S', '-B', str(fixture_worker)])
            commands.append(args[-1])
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertFalse(kwargs['check'])
            with patch.object(sys, 'argv', args[-2:]), patch.object(maps, 'ROOT', self.install), patch.object(
                maps, 'utc_now', return_value=now
            ), patch.object(maps, 'sealed_config', side_effect=lambda: sealed(root=self.install)):
                if kwargs.get('capture_output'):
                    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                        code = maps.main()
                    return subprocess.CompletedProcess(args, code, output.getvalue().encode(), errors.getvalue().encode())
                return subprocess.CompletedProcess(args, maps.main())

        clock = SimpleNamespace(fromisoformat=datetime.fromisoformat, now=lambda tz: now)
        with patch.dict(os.environ, LOCALAPPDATA=str(self.install.parent)), patch.object(
            self.monitor, 'datetime', clock
        ), patch.object(self.monitor.subprocess, 'run', side_effect=cli), redirect_stdout(
            StringIO()
        ) as output, redirect_stderr(StringIO()) as errors:
            self.assertEqual(self.monitor.main(), 0, errors.getvalue())
            self.assertEqual(errors.getvalue(), '')
        return commands, output.getvalue()

    def test_legacy_browser_stop_receipt_keeps_generic_notification(self):
        with TemporaryDirectory() as directory:
            self.fixture(Path(directory).resolve())
            reason = 'browser_stopped_before_complete_result'
            self.native('browser', 'partial', False, self.at(8, 32), reason=reason)
            self.native('consumer', 'complete', True, self.at(8, 33))
            expected = 'BassBeerMap Windows scheduler fault ' + maps.encode({'browser': reason}).decode()
            self.assertEqual(self.poll(self.at(8, 34)), (['health', 'notify-once'], expected))
            self.assertEqual(self.poll(self.at(8, 35)), (['health', 'notify-once'], ''))

    def test_recorded_retry_sequence_stays_quiet_without_consuming_alert(self):
        with TemporaryDirectory() as directory:
            self.fixture(Path(directory).resolve())
            before = {path: path.read_bytes() for path in (*self.receipts, self.initial, self.failed)}
            self.failed.unlink()
            for path in self.receipts:
                record = json.loads(before[path])
                attempt = record['attempts'][0]
                record.update(state='pending', attempts=[{
                    field: attempt[field] for field in ('started', 'correlation', 'run_id')
                }])
                path.write_bytes(maps.encode(record))
            self.assertEqual(self.poll(self.at(8, 13)), (['health', 'notify-once'], ''))
            for path, raw in before.items():
                path.write_bytes(raw)
            self.native('consumer', 'slot_already_attempted', True, self.at(8, 33))
            self.assertEqual(self.poll(self.at(8, 35)), (['health'], ''))
            self.assertEqual(self.poll(self.at(8, 36)), (['health'], ''))
            self.assertEqual(list((self.install / 'alerts').iterdir()), [])
            self.assertEqual({path: path.read_bytes() for path in before}, before)

            for path in self.receipts[-2:]:
                record = json.loads(path.read_bytes())
                last = record['attempts'][-1]
                last['receipt'] = self.receipt(record['payload'], path.stem.removeprefix('receipt-'), last, 'complete')
                record['state'] = 'complete'
                path.write_bytes(maps.encode(record))
            self.native('consumer', 'complete', True, self.at(8, 42), slot='2026-12-15-02',
                        parts=8, failed_parts=0, pending_parts=0, attention=0,
                        actions_run_ids=json.loads(before[self.failed])['actions_run_ids'])
            self.assertEqual(self.poll(self.at(8, 43)), (['health', 'notify-once'], ''))
            self.assertEqual(list((self.install / 'alerts').iterdir()), [])

    def test_failed_unproven_or_overdue_retries_use_original_notification(self):
        for fault in ('second failure', 'third dispatch', 'exhausted', 'missing record', 'malformed',
                      'mismatched ID', 'missing replacement ID', 'unrelated error', 'other role',
                      'retry grace', 'pending deadline', 'missing native outcome'):
            with self.subTest(fault=fault), TemporaryDirectory() as directory:
                self.fixture(Path(directory).resolve())
                now = self.at(8, 35)
                path = self.receipts[-1]
                record = json.loads(path.read_bytes())
                first, last = record['attempts']
                if fault in ('second failure', 'third dispatch', 'exhausted'):
                    last['terminal'] = 'failure'
                    if fault == 'third dispatch':
                        now = self.at(8, 43)
                        record['attempts'].append(dict(correlation=uuid.uuid4().hex,
                                                       started=self.at(8, 42, 3).isoformat(), run_id=8112))
                        ids = json.loads(self.failed.read_bytes())['actions_run_ids']
                        self.next_pending(actions_run_ids=ids[:-1] + [8112])
                    if fault == 'exhausted':
                        record['state'] = 'attempts_exhausted'
                elif fault == 'mismatched ID':
                    last['run_id'] += 1
                elif fault == 'missing replacement ID':
                    del last['run_id']
                elif fault == 'unrelated error':
                    first['receipt']['reason'] = 'ValueError'
                elif fault == 'other role':
                    self.native('browser', 'failed', False, self.at(8, 33), reason='browser_failed')
                elif fault == 'retry grace':
                    self.next_pending()
                    self.assertEqual(self.poll(self.at(8, 57, 6)), (['health'], ''))
                    now = self.at(8, 57, 7)
                elif fault == 'pending deadline':
                    for pending in self.receipts[-2:]:
                        saved = json.loads(pending.read_bytes())
                        saved['attempts'][0]['started'] = self.at(6, 35).isoformat()
                        pending.write_bytes(maps.encode(saved))
                    first['started'] = self.at(6, 35).isoformat()
                    path.write_bytes(maps.encode(record))
                    run = json.loads(self.failed.read_bytes())
                    run['pending_deadline'] = now.isoformat()
                    self.failed.write_bytes(maps.encode(run))
                    self.assertEqual(self.poll(self.at(8, 34, 59)), (['health'], ''))
                elif fault == 'missing native outcome':
                    self.failed.unlink()
                    now = self.at(9, 15)
                path.write_bytes(maps.encode(record))
                if fault == 'malformed':
                    path.write_bytes(b'{')
                elif fault == 'missing record':
                    path.unlink()

                commands, output = self.poll(now)
                self.assertEqual(commands, ['health', 'notify-once'])
                expected = ('scheduled_outcome_missing' if fault == 'missing native outcome' else
                            'consumer_receipt_failed')
                self.assertIn(expected, output)
                self.assertEqual(
                    len(list((self.install / 'alerts').glob('consumer-*.json'))), 1,
                )
                if fault == 'other role':
                    self.assertIn('browser_failed', output)
                self.assertEqual(self.poll(now), (['health', 'notify-once'], ''))


if __name__ == '__main__':
    unittest.main()
