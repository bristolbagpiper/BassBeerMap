"""Offline clock, dispatch and provenance contracts using fictional GitHub responses."""

from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from bass_pin_review_run import MAIN, request
from hermes_file_lock import acquire_file_lock, release_file_lock
from pin_review_clock import APP_ACTOR, APP_LOGIN, DAILY_TITLE, REPO, WORKFLOW_ID, WORKFLOW_PATH, daily_slot
from venue_owner_intent import OWNER_ID
from windows_pin_review import Actions, auth, execute, task


DAY = '2026-07-12'
WHEN = datetime.fromisoformat(DAY + 'T08:31:00+01:00')
BOT = dict(id=APP_ACTOR, login=APP_LOGIN, type='Bot')
OWNER = dict(id=OWNER_ID, login=REPO.split('/')[0], type='User')
RUN_ID = 111222333
RUN = dict(id=RUN_ID, head_branch='main', path=WORKFLOW_PATH, event='workflow_dispatch',
           actor=BOT, triggering_actor=BOT, run_attempt=1, workflow_id=WORKFLOW_ID,
           display_title=DAILY_TITLE + DAY, repository=dict(full_name=REPO), head_repository=dict(full_name=REPO),
           status='completed', conclusion='success')


class Response(BytesIO):
    status = 200

    def geturl(self):
        return self.url


class PinClockTests(unittest.TestCase):
    def test_daily_slot_uses_both_dates_and_only_the_present_window(self):
        for stamp, expected in (
            ('2026-01-12T08:31:00+00:00', '2026-01-12'),
            ('2026-07-12T08:31:00+01:00', DAY),
            ('2026-07-12T08:30:59+01:00', None),
            ('2026-07-12T23:00:00+01:00', None),
            ('2026-07-13T00:05:00+01:00', None),
        ):
            self.assertEqual(daily_slot(datetime.fromisoformat(stamp)), expected)

    def test_only_the_app_can_request_current_daily(self):
        env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=REPO, GITHUB_REF=MAIN,
                   GITHUB_ACTOR_ID=str(APP_ACTOR), GITHUB_ACTOR=APP_LOGIN, GITHUB_RUN_ATTEMPT='1',
                   GITHUB_EVENT_NAME='workflow_dispatch', PIN_AUTOMATION_ENABLED='1',
                   PIN_TRIGGER_WORKFLOW_REF=f'{REPO}/{WORKFLOW_PATH}@{MAIN}')
        inputs = dict(mode='daily', daily_slot=DAY)
        event = dict(ref='main', sender=BOT, inputs=inputs,
                     repository=dict(full_name=REPO, owner=OWNER, default_branch='main'))
        for form in (event, dict(event, ref=MAIN, inputs=dict(inputs, venue=''))):
            self.assertEqual(request(env, form, now=WHEN), ('daily', '', '', ''))
        for changed in (dict(GITHUB_EVENT_NAME='schedule'), dict(GITHUB_RUN_ATTEMPT='2'),
                        dict(GITHUB_ACTOR_ID=str(OWNER_ID)), dict(GITHUB_ACTOR=OWNER['login']),
                        dict(PIN_AUTOMATION_ENABLED='0'), dict(PIN_AUTOMATION_ENABLED=''),
                        dict(GITHUB_REF='refs/heads/try'), dict(GITHUB_REPOSITORY='other/repo'),
                        dict(PIN_IMPORT_PDF='f' * 64), dict(PIN_TRIGGER_WORKFLOW_REF='other')):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                request(dict(env, **changed), event, now=WHEN)
        for changed in (dict(sender=OWNER), dict(sender=dict(BOT, type='User')), dict(ref='try'),
                        dict(inputs=dict(inputs, venue='v-00000000-0000-0000-0000-000000000001')),
                        dict(inputs=dict(inputs, import_pdf='f' * 64)),
                        dict(inputs=dict(inputs, daily_slot='2026-07-11')), dict(inputs=dict(mode='daily'))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                request(env, dict(event, **changed), now=WHEN)
        owner_env = dict(env, GITHUB_ACTOR_ID=str(OWNER_ID), GITHUB_ACTOR=OWNER['login'])
        for mode in ('dry-run', 'repeat', 'retrospective'):
            self.assertEqual(request(owner_env, dict(event, sender=OWNER, inputs=dict(mode=mode, daily_slot='')),
                                     now=WHEN), (mode, '', '', ''))
            with self.assertRaises(ValueError):
                request(owner_env, dict(event, sender=OWNER, inputs=dict(mode=mode, daily_slot=DAY)), now=WHEN)

    def test_api_uses_existing_endpoint_shape_and_exact_first_attempt(self):
        responses = []
        requests = []

        def opener(req, timeout):
            requests.append(req)
            result = Response(json.dumps(responses.pop(0)).encode())
            result.url = req.full_url
            return result

        api = Actions('fictional-token', opener=opener)
        endpoint = f'/actions/runs/{RUN_ID}'
        receipt = dict(workflow_run_id=RUN_ID, run_url=api.base + endpoint, html_url=api.repo_url + endpoint)
        responses.extend([receipt, RUN, dict(RUN, path=WORKFLOW_PATH + '@refs/heads/main')])
        self.assertEqual(api.dispatch(DAY), RUN_ID)
        self.assertEqual(requests[0].get_method(), 'POST')
        self.assertEqual(json.loads(requests[0].data), {'ref': 'main', 'inputs': {'mode': 'daily', 'daily_slot': DAY}})
        self.assertEqual(api.run(RUN_ID, DAY), RUN)
        self.assertEqual(api.run(RUN_ID, DAY)['id'], RUN_ID)
        for bad in (dict(run_attempt=2), dict(triggering_actor=OWNER), dict(actor=OWNER),
                    dict(path=WORKFLOW_PATH + '@refs/heads/try'), dict(id=12), dict(head_branch='try')):
            responses.append(dict(RUN, **bad))
            with self.assertRaisesRegex(ValueError, 'daily_run_readback_mismatch'):
                api.run(RUN_ID, DAY)
        for bad in (dict(workflow_run_id=str(RUN_ID)), dict(run_url='https://example.invalid/'),
                    dict(html_url='https://example.invalid/')):
            responses.append(dict(receipt, **bad))
            with self.assertRaisesRegex(ValueError, 'unknown_dispatch_result'):
                api.dispatch(DAY)
        with self.assertRaisesRegex(ValueError, 'app_dispatch_required'):
            Actions(opener=opener).dispatch(DAY)
        self.assertTrue(all(req.get_header('X-github-api-version') == '2026-03-10' for req in requests))

    def test_job_readback_requires_real_review_and_compare_step(self):
        api = Actions(opener=Mock())
        job = dict(name='review', id=17, run_id=RUN_ID, status='completed', conclusion='success',
                   steps=[dict(name='Compare panels and record scoped reviews', status='completed', conclusion='success')])
        api._request = Mock(return_value=dict(total_count=1, jobs=[job]))
        self.assertEqual(api.review_job(RUN_ID), 17)
        for jobs in ([], [dict(job, conclusion='skipped')], [dict(job, steps=[])]):
            api._request.return_value = dict(total_count=len(jobs), jobs=jobs)
            with self.assertRaises(ValueError):
                api.review_job(RUN_ID)

    def test_rehearsal_only_reads_app_identity_and_workflow(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'runs').mkdir()
            probe = Mock(returncode=0, stdout=b'9582ee25-8e82-48e2-8531-51d06d710dc8')
            with (patch('windows_pin_review.ROOT', root), patch('windows_pin_review.subprocess.run', return_value=probe),
                  patch('windows_maps.system_powershell', return_value=Path('powershell.exe')),
                  patch('windows_pin_review.auth') as app, patch('windows_pin_review.Actions') as api):
                self.assertEqual(task(dict(revision='a' * 40), 'rehearsal', 'b' * 64), 0)
                app.assert_called_once()
                app.return_value.installation_token.assert_not_called()
                api.assert_called_once_with()
                api.return_value.workflow_readback.assert_called_once_with()
                api.return_value.dispatch.assert_not_called()
            receipt = json.loads(next((root / 'runs').iterdir()).read_bytes())
            self.assertEqual(receipt['state'], 'get_only_verified')
            self.assertEqual(receipt['task'], 'BassBeerMap Pin Review Rehearsal')

    def test_reuses_windows_consumer_app_with_null_packages(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = dict(app=dict(app_id='12345', packages=None, home=str(root / 'home'),
                                   state_dir=str(root / 'state'), audit_state=str(root / 'browser' / 'state'),
                                   repo=str(root / 'repo'), key_file=str(root / 'key.pem')))
            key = root / 'key.pem'
            with (patch('github_owner_app.check_key_path', return_value=key) as check,
                  patch('github_owner_app.checked_site_packages', return_value=None) as packages,
                  patch('github_owner_app.OwnerReplyApp') as app):
                app.return_value.readback.return_value = {'github_actor_id': APP_ACTOR}
                self.assertIs(auth(config), app.return_value)
                check.assert_called_once_with(key, repo=root / 'repo', home=root / 'home', state=root / 'state')
                packages.assert_called_once_with(None, root / 'home')
                app.assert_called_once_with('12345', key, None)
                app.return_value.installation_token.assert_not_called()

    def test_preflight_duplicates_legacy_window_and_unknown_post(self):
        with TemporaryDirectory() as tmp:
            ledger = Path(tmp)
            api, app, factory = Mock(), Mock(), Mock()
            factory.return_value = api
            api.run.return_value = RUN
            api.dispatch.return_value = RUN_ID
            api.review_job.return_value = 42
            api.runs.return_value = []

            def once(now=WHEN):
                result = {}
                execute(dict(gates={}), ledger, result, now=lambda: now, make_app=app, actions=factory, timeout=0)
                return result

            self.assertEqual(once(WHEN.replace(hour=7))['state'], 'outside_daily_window')
            self.assertEqual(once(WHEN.replace(hour=23))['state'], 'outside_daily_window')
            self.assertFalse(app.called)
            lock = acquire_file_lock(ledger / 'dispatch.lock')
            self.assertIsNotNone(lock)
            try:
                with self.assertRaisesRegex(ValueError, 'daily_claim_lock_busy'):
                    once()
            finally:
                release_file_lock(lock)
            old = dict(id=21, event='schedule', status='in_progress', head_branch='main', created_at=DAY + 'T08:31:00Z')
            api.runs.return_value = [old]
            with self.assertRaisesRegex(ValueError, 'legacy_schedule_still_active'):
                once()
            old['status'] = 'completed'
            self.assertEqual(once()['legacy_run_ids'], [21])
            old.update(created_at='2026-07-11T08:31:00Z', run_started_at=DAY + 'T05:02:00Z')
            self.assertEqual(once()['legacy_run_ids'], [21])
            api.runs.side_effect = [[], [RUN]]
            with self.assertRaisesRegex(ValueError, 'remote_daily_already_exists'):
                once()
            self.assertFalse(api.dispatch.called)
            api.runs.side_effect = None
            api.runs.return_value = []
            api.promoted.side_effect = ValueError('pin_clock_gates_not_on_main')
            with self.assertRaisesRegex(ValueError, 'pin_clock_gates_not_on_main'):
                once()
            self.assertFalse((ledger / f'{DAY}.claim.json').exists())
            api.promoted.side_effect = None

            def uncertain(slot):
                self.assertTrue((ledger / f'{slot}.claim.json').is_file())
                raise TimeoutError

            api.dispatch.side_effect = uncertain
            with self.assertRaises(TimeoutError):
                once()
            with self.assertRaisesRegex(ValueError, 'prior_post_outcome_unknown'):
                once()
            api.dispatch.assert_called_once_with(DAY)
            api.dispatch.side_effect = None
            tomorrow = WHEN.replace(day=13)
            api.run.return_value = dict(RUN, status='queued', conclusion=None)
            with self.assertRaisesRegex(ValueError, 'daily_actions_still_pending'):
                once(tomorrow)
            self.assertTrue((ledger / '2026-07-13.run.json').is_file())
            api.run.return_value = RUN
            self.assertEqual(once(tomorrow)['review_job_id'], 42)
            self.assertEqual(api.dispatch.call_count, 2)


if __name__ == '__main__':
    unittest.main()
