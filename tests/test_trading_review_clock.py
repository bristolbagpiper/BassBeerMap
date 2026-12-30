"""Exercise the daily Actions authority and the real Python intake entry offline."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import trading_review_clock as clock
from venue_owner_workflow import OWNER_ID, main
from venue_inbox import workflow_mode


NOW = datetime(2026, 12, 23, 5, 23, tzinfo=timezone.utc)
SLOT = NOW.date().isoformat()
HEAD = 'a' * 40
BOT = dict(id=clock.ACTOR, login=clock.LOGIN, type='Bot')
REPO = dict(id=17, full_name=clock.REPOSITORY, default_branch='main')
ENV = dict(GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF=clock.MAIN,
           GITHUB_REF_PROTECTED='true', GITHUB_REPOSITORY=clock.REPOSITORY,
           GITHUB_REPOSITORY_OWNER_ID=str(OWNER_ID), GITHUB_EVENT_PATH='fixture-event.json',
           GITHUB_ACTOR=clock.LOGIN, GITHUB_ACTOR_ID=str(clock.ACTOR), GITHUB_TRIGGERING_ACTOR=clock.LOGIN,
           GITHUB_WORKFLOW_REF=f'{clock.REPOSITORY}/{clock.PATH}@{clock.MAIN}',
           GITHUB_RUN_ID='123', GITHUB_SHA=HEAD, GITHUB_RUN_ATTEMPT='1', GH_TOKEN='fixture')
EVENT = dict(ref='main', repository=REPO, sender=BOT, inputs={
    'daily_slot': SLOT, 'replay_kind': 'none', 'delivery_resolution': 'none'})
RUN = dict(id=123, workflow_id=clock.WORKFLOW_ID, run_attempt=1, event='workflow_dispatch',
           head_branch='main', path=clock.PATH, name=clock.NAME, head_sha=HEAD, status='in_progress',
           repository=REPO, head_repository=REPO, actor=BOT, triggering_actor=BOT,
           display_title=clock.TITLE + SLOT, created_at=NOW.isoformat())


class TradingClockAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.env = ENV.copy()
        self.event = deepcopy(EVENT)
        self.enterContext(patch.object(clock, 'datetime')).now.return_value = NOW

    def test_only_the_original_unmixed_app_dispatch_has_the_daily_date(self):
        self.assertEqual(clock.daily_intake(self.env, self.event), NOW.date())
        for key in ('GITHUB_ACTIONS', 'GITHUB_EVENT_NAME', 'GITHUB_REF', 'GITHUB_REF_PROTECTED',
                    'GITHUB_REPOSITORY', 'GITHUB_WORKFLOW_REF', 'GITHUB_ACTOR_ID', 'GITHUB_ACTOR',
                    'GITHUB_TRIGGERING_ACTOR', 'GITHUB_RUN_ATTEMPT'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                clock.daily_intake(dict(self.env, **{key: 'other'}), self.event)
        for change in ({'ref': 'topic'}, {'repository': dict(REPO, default_branch='topic')},
                       {'repository': dict(REPO, full_name='other/repo')},
                       *({'sender': dict(BOT, **{key: 'other'})} for key in BOT)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                clock.daily_intake(self.env, dict(self.event, **change))
        for key in clock.EMPTY_INPUTS | clock.DEFAULT_INPUTS | {'unknown'}:
            with self.subTest(key=key), self.assertRaises(ValueError):
                clock.daily_intake(self.env, dict(self.event, inputs=dict(EVENT['inputs'], **{key: 'other'})))
        for stale in ((NOW - timedelta(days=1)).date().isoformat(), '2026-02-29', SLOT + ' '):
            with self.subTest(stale=stale), self.assertRaises(ValueError):
                clock.daily_intake(self.env, dict(self.event, inputs={'daily_slot': stale}))
        self.assertIsNone(clock.daily_intake(self.env, dict(self.event, inputs={})))

    def test_run_readback_requires_exact_workflow_title_original_actor_and_no_competitor(self):
        with patch('zoneinfo.ZoneInfo', return_value=timezone.utc), patch('trading_review_clock.Actions') as api:
            api.return_value.get.return_value = RUN
            api.return_value.duplicates.return_value = []
            api.return_value.legacy.return_value = []
            clock.admit(self.env, self.event)
            api.return_value.get.assert_called_once_with('/actions/runs/123')
            api.return_value.duplicates.assert_called_once_with(NOW.date(), exclude=123)
            for change in ({'run_attempt': 2}, {'workflow_id': 1}, {'event': 'schedule'},
                           {'triggering_actor': dict(BOT, id=1)}, {'display_title': clock.NAME},
                           {'name': clock.TITLE + '2026-12-22'},
                           {'name': RUN['display_title'], 'display_title': clock.TITLE + '2026-12-22'},
                           {'created_at': (NOW - timedelta(days=1)).isoformat()}, {'head_sha': 'b' * 40}):
                api.return_value.get.return_value = dict(RUN, **change)
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'unexpected_trading_daily_run'):
                    clock.admit(self.env, self.event)
            api.return_value.get.return_value = RUN
            api.return_value.legacy.return_value = [{'id': 456}]
            with self.assertRaisesRegex(ValueError, 'competing_trading_daily_run'):
                clock.admit(self.env, self.event)
            api.return_value.legacy.return_value = []
            api.return_value.duplicates.return_value = [{'id': 456}]
            with self.assertRaisesRegex(ValueError, 'competing_trading_daily_run'):
                clock.admit(self.env, self.event)

    def test_admission_reads_the_original_run_and_daily_history_from_fixed_provider(self):
        # Run this fixture with python -S to exercise the pre-pip dependency chain.
        def readback(request, *, timeout):
            target = urlsplit(request.full_url)
            self.assertEqual((target.scheme, target.netloc), ('https', 'api.github.com'))
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(request.get_header('Authorization'), 'Bearer fixture')
            self.assertEqual(timeout, 15)
            prefix = '/repos/' + clock.REPOSITORY + '/actions'
            if target.path == prefix + '/runs/123':
                self.assertFalse(target.query)
                payload = dict(RUN, name=RUN['display_title'])
            else:
                self.assertEqual(target.path, f'{prefix}/workflows/{clock.WORKFLOW_ID}/runs')
                query = parse_qs(target.query)
                self.assertEqual(query['branch'], ['main'])
                self.assertIn(query['event'], (['schedule'], ['workflow_dispatch']))
                payload = {'workflow_runs': [], 'total_count': 0}
            response = BytesIO(json.dumps(payload).encode())
            response.status = 200
            response.geturl = request.get_full_url
            return response

        with patch('zoneinfo.ZoneInfo', return_value=timezone.utc), \
             patch('github_owner_app.open_exact', side_effect=readback) as request:
            clock.admit(self.env, self.event)
            self.assertEqual(request.call_count, 13)
            request.reset_mock()
            for path in ('https://example.invalid/', '//example.invalid/', '/../../other/repo',
                         '/%2e%2e/other', '/actions/runs/123#other'):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'invalid_actions_read_path'):
                    clock.Actions('trading', token='fixture').get(path)
            request.assert_not_called()

    def test_daily_check_cli_rejects_omitted_and_empty_slots(self):
        entry = str(Path(clock.__file__))
        with patch.dict('os.environ', self.env, clear=True), patch('sys.argv', [entry, 'check']), \
             patch('github_owner_app.open_exact') as request:
            for inputs in ({}, {'daily_slot': ''}):
                event = dict(self.event, inputs=inputs)
                with self.subTest(inputs=inputs), \
                     patch('pathlib.Path.read_bytes', return_value=json.dumps(event).encode()), \
                     self.assertRaisesRegex(SystemExit, 'A trading daily dispatch is required'):
                    runpy.run_path(entry, run_name='__main__')
            request.assert_not_called()

    def invoke(self, mode='intake'):
        with patch('sys.argv', ['venue_owner_workflow.py', mode]), \
             patch('venue_owner_workflow.Path.read_text', return_value=json.dumps(self.event)):
            return main(self.env)

    def test_production_intake_preserves_pages_recovery_batch_priority_and_mail_switch(self):
        with patch('venue_owner_workflow.BassGitHub') as api, \
             patch('venue_owner_workflow.workflow_at') as workflow, \
             patch('venue_owner_workflow.git', return_value=HEAD), \
             patch('venue_owner_workflow.today', return_value=NOW.date()), \
             patch('venue_owner_workflow.identity', return_value=True), \
             patch('bass_maps_owner.MAX_CASES', 1), \
             patch('bass_maps_owner.publisher_batch', return_value=([7, 8], {6: 'decision', 9: 'no-change'})) as batch, \
             patch('bass_maps_owner.review', return_value='fixture') as review:
            api.return_value.pages.return_value = [{'number': 5}]
            api.return_value.head.return_value = workflow.return_value.head = HEAD
            workflow.return_value.intake.return_value = 'recorded'
            self.env['BASS_MAPS_OWNER_EMAIL'] = '1'
            for trigger in ('workflow_dispatch', 'schedule'):
                with self.subTest(trigger=trigger):
                    self.env['GITHUB_EVENT_NAME'] = trigger
                    self.event['inputs'] = EVENT['inputs'] if trigger == 'workflow_dispatch' else {}
                    self.invoke()
                    workflow.assert_called_once_with(api.return_value, HEAD, recover_pages=True)
                    workflow.return_value.intake.assert_called_once_with(5)
                    batch.assert_called_once_with(workflow.return_value, NOW.date(), allow_mail=True)
                    self.assertEqual([call.args[1] for call in review.call_args_list], [6, 7, 9])
                    self.assertTrue(all(call.kwargs == dict(allow_mail=True, scheduled=True)
                                        for call in review.call_args_list))
                    for mock in (workflow, workflow.return_value.intake, batch, review):
                        mock.reset_mock()

            self.env['GITHUB_EVENT_NAME'] = 'workflow_dispatch'
            self.event['inputs'] = EVENT['inputs']
            self.env.pop('BASS_MAPS_OWNER_EMAIL')
            api.return_value.head.return_value = 'b' * 40
            self.invoke()
            batch.assert_called_once_with(workflow.return_value, NOW.date(), allow_mail=False)
            self.assertEqual([call.args[1] for call in review.call_args_list], [6])
            workflow.reset_mock()
            batch.reset_mock()
            review.reset_mock()

            self.event['inputs'] = {}
            self.invoke()
            workflow.assert_called_once_with(api.return_value, HEAD, recover_pages=False)
            workflow.return_value.intake.assert_called_once_with(5)
            batch.assert_not_called()
            review.assert_not_called()

    def test_daily_cannot_enter_consumer_replay_or_single_case_routes(self):
        with patch('venue_owner_workflow.BassGitHub') as api:
            for mode in ('consume', 'replay', 'maps-notice', 'maps-replay', 'maps-reconcile'):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'requires_intake'):
                    self.invoke(mode)
            self.event['sender'] = dict(BOT, id=1)
            with self.assertRaisesRegex(ValueError, 'unauthorized_trading_daily_dispatch'):
                self.invoke()
            api.assert_not_called()

    def test_existing_inbox_accepts_daily_completion_and_still_excludes_maps_overlap(self):
        run = dict(path=clock.PATH, actor=BOT, event='workflow_dispatch', head_branch='main',
                   conclusion='success', head_repository=REPO, display_title=clock.TITLE + SLOT)
        event = dict(repository=REPO, action='completed', workflow_run=run)
        env = dict(self.env, GITHUB_EVENT_NAME='workflow_run')
        self.assertEqual(workflow_mode(env, event), ('apply', None, ''))
        run['display_title'] = 'Maps trading overlap'
        with self.assertRaisesRegex(ValueError, 'Untrusted inbox workflow trigger'):
            workflow_mode(env, event)
