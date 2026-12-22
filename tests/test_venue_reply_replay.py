import base64
import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from bass_maps_owner import RAMS_HEAD, RAMS_HEAD_REPLY
from hermes_owner_decisions import collect, run
from venue_owner_intent import OWNER_ID, REPOSITORY, body_hash
from venue_owner_workflow import Workflow, main, replay_maps, replay_request
from venue_review_cases import BOT


OWNER = {'id': OWNER_ID, 'login': REPOSITORY.split('/')[0], 'type': 'User'}
HEAD = 'a' * 40
DAY = date(2026, 12, 13)


class ReplyReplayTests(unittest.TestCase):
    def setUp(self):
        self.env = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_RUN_ATTEMPT': '1',
                    'GITHUB_ACTOR_ID': str(OWNER_ID), 'GITHUB_REPOSITORY': REPOSITORY,
                    'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID), 'GITHUB_REF': 'refs/heads/main',
                    'GITHUB_EVENT_PATH': 'event.json', 'GH_TOKEN': 'test-token'}
        self.event = {'repository': {'full_name': REPOSITORY}, 'sender': OWNER,
                      'inputs': {'replay_kind': 'maps', 'replay_replies': '[[100,200]]', 'delivery_resolution': 'none'}}

    def invoke(self, mode, **env):
        with patch('sys.argv', ['venue_owner_workflow.py', mode]), \
             patch('venue_owner_workflow.Path.read_text', return_value=json.dumps(self.event)):
            return main(dict(self.env, **env))

    def test_dispatch_requires_exact_pairs_and_exclusive_options(self):
        self.assertEqual(replay_request(self.env, self.event), ('maps', [[100, 200]]))
        invalid = [dict(replay_replies=raw) for raw in ('', '[]', '[[100]]', '[[100,"200"]]',
                   '[[100,true]]', '[[100,2e2]]', '[[0,200]]', '[[100,9007199254740992]]',
                   '[[100,200],[101,201]]', '[[100,200]]; exit 0')]
        invalid.extend({name: '1'} for name in ('owner_decision', 'maps_issue', 'maps_reconcile',
                                                 'maps_reply_comment', 'issue_number', 'maps_overlap',
                                                 'daily_slot', 'unknown_input'))
        invalid.extend(({'replay_kind': 'none'}, {'delivery_resolution': 'confirm_sent'}))
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                replay_request(self.env, dict(self.event, inputs=dict(self.event['inputs'], **change)))
        self.event['inputs']['replay_kind'] = 'trading'
        pairs = [[i, i + 100] for i in range(1, 6)]
        self.event['inputs']['replay_replies'] = json.dumps(pairs)
        self.assertEqual(replay_request(self.env, self.event), ('trading', pairs))
        for bad in (pairs + [[6, 106]], [[1, 101], [1, 102]], [[1, 101], [2, 101]]):
            self.event['inputs']['replay_replies'] = json.dumps(bad)
            with self.assertRaises(ValueError):
                replay_request(self.env, self.event)

    def test_dispatch_rejects_other_actors_modes_and_stale_main(self):
        for env in (dict(GITHUB_ACTOR_ID='99'), dict(GITHUB_RUN_ATTEMPT='2'),
                    dict(GITHUB_REF='refs/heads/topic'), dict(GITHUB_EVENT_NAME='issue_comment')):
            with self.subTest(env=env), patch('venue_owner_workflow.BassGitHub') as api:
                with self.assertRaises(ValueError):
                    self.invoke('replay', **env)
                api.assert_not_called()
        with patch('venue_owner_workflow.BassGitHub') as api:
            self.event['sender'] = dict(OWNER, id=99)
            with self.assertRaises(ValueError):
                self.invoke('replay')
            self.event['sender'] = OWNER
            for mode in ('intake', 'consume', 'maps-notice', 'maps-replay', 'maps-reconcile'):
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    self.invoke(mode)
            api.assert_not_called()
        self.event['inputs']['replay_kind'] = 'trading'
        with patch('venue_owner_workflow.BassGitHub') as api, patch('venue_owner_workflow.git', return_value=HEAD), \
             patch('venue_owner_workflow.workflow_at') as workflow_at:
            api.return_value.head.return_value = 'b' * 40
            with self.assertRaises(ValueError):
                self.invoke('replay')
            api.return_value.head.return_value = HEAD
            self.assertEqual(self.invoke('replay'), 0)
            workflow_at.assert_not_called()

    def test_owner_replay_accepts_explicitly_empty_optional_dispatch_inputs(self):
        self.event['inputs'].update(daily_slot='', maps_overlap='')
        self.assertEqual(replay_request(self.env, self.event), ('maps', [[100, 200]]))
        self.event['inputs']['replay_kind'] = 'trading'
        with patch('venue_owner_workflow.BassGitHub') as api, patch('venue_owner_workflow.git', return_value=HEAD), \
             patch('venue_owner_workflow.workflow_at') as workflow_at:
            api.return_value.head.return_value = HEAD
            self.assertEqual(self.invoke('replay'), 0)
            workflow_at.assert_not_called()

    def test_original_maps_records_reach_event_route_with_mail_disabled(self):
        workflow, evidence, publish = Mock(spec=Workflow), Mock(), Mock()
        issue = {'number': 100, 'id': 300, 'body': 'Original case',
                 'html_url': f'https://github.com/{REPOSITORY}/issues/100'}
        workflow.api = Mock()
        workflow.api.request.return_value = issue
        workflow.api.pages.return_value = []
        reply = {'id': 200, 'body': 'Approve'}
        state = {'status': 'owner_question', 'question': {'field': 'maps_link'}}
        found = (issue, state, [], {}, {}, {})
        with patch('bass_maps_owner.context', return_value=found) as context, \
             patch('bass_maps_owner.authenticated_reply', return_value=reply) as auth, \
             patch('bass_maps_owner.question_current', return_value=True) as current, \
             patch('bass_maps_owner.reply_scope', return_value={'action': 'maps-link'}), \
             patch('bass_maps_owner.review', return_value='awaiting-readback') as review:
            self.assertEqual(replay_maps(workflow, 100, 200, evidence, publish, DAY), 'awaiting-readback')
            review.assert_called_once_with(workflow, 100, evidence, publish, DAY, event={'issue': issue, 'comment': reply})
            review.reset_mock()
            self.assertEqual(replay_maps(workflow, 100, 201, evidence, publish, DAY), 'ineligible-maps-reply')
            self.assertEqual(replay_maps(workflow, RAMS_HEAD[0], RAMS_HEAD_REPLY, evidence, publish, DAY),
                             'use-restricted-maps-replay')
            current.return_value = False
            self.assertEqual(replay_maps(workflow, 100, 200, evidence, publish, DAY), 'ineligible-maps-reply')
            current.return_value = True
            auth.return_value = False
            self.assertEqual(replay_maps(workflow, 100, 200, evidence, publish, DAY), 'ineligible-maps-reply')
            context.return_value = None
            self.assertEqual(replay_maps(workflow, 100, 200, evidence, publish, DAY), 'ineligible-maps-reply')
            review.assert_not_called()

    def test_legacy_replay_still_requires_the_fixed_original(self):
        self.event['inputs'] = {'maps_issue': str(RAMS_HEAD[0]), 'maps_reply_comment': str(RAMS_HEAD_REPLY)}
        with patch('venue_owner_workflow.BassGitHub'), patch('venue_owner_workflow.workflow_at') as workflow_at, \
             patch('venue_owner_workflow.git', return_value=HEAD), \
             patch('bass_maps_owner.replay_rams_head_reply', return_value='already-retained') as replay:
            self.assertEqual(self.invoke('maps-replay'), 0)
            replay.assert_called_once_with(workflow_at.return_value)
            self.event['inputs']['maps_reply_comment'] = str(RAMS_HEAD_REPLY + 1)
            with self.assertRaises(ValueError):
                self.invoke('maps-replay')
            replay.assert_called_once()

    def test_one_word_trading_reply_cannot_trigger_python_recovery_mail_or_publication(self):
        issue = dict(number=100, body='Trading case')
        work = Workflow.__new__(Workflow)
        work.head, work.api = HEAD, Mock(owner=OWNER['login'])
        work.context, work.assert_main, work.public = Mock(), Mock(), Mock()
        work.recover, work.record, work.mail, work.bound = Mock(), Mock(), Mock(), Mock()
        publish = Mock()
        tag = ('trading', 'a', {'notice': {'text': 'Confirm service arrangements before visiting.'}})
        for body in (' \tkeEP\r\n', '\vWithDRAW\f'):
            reply = dict(id=200, body=body, created_at='2026-12-13T01:00:00Z', updated_at='2026-12-13T01:00:00Z')
            work.context.return_value = (issue, tag, reply, {})
            event = {'action': 'created', 'sender': OWNER, 'issue': issue, 'comment': reply}
            self.assertEqual(work.intake(100, event), 'trading-js-reply')
            self.assertEqual(work.intake(100), 'trading-js-reply')
            payload = dict(v=1, issue=100, comment=200, hash=body_hash(body), head=HEAD, evidence='b' * 64)
            for intent in ({'action': 'clarify'}, {'action': 'trading-withdraw'}):
                self.assertEqual(work.consume(dict(payload, intent=intent), Mock(), publish), 'stale-or-superseded')
        for call in (work.recover, work.record, work.mail, work.bound, work.public, publish):
            call.assert_not_called()
        work.recover.return_value = 'fixture-evidence-path'
        for body in ('\ufeffWithDRAW', '\u212aeep', 'keep.', 'keep\nwithdraw'):
            reply = dict(reply, body=body)
            work.context.return_value = (issue, tag, reply, {})
            self.assertEqual(work.intake(100), 'fixture-evidence-path')

        notice = {'text': 'The venue is temporarily closed. Check before travelling.'}
        tag = ('trading', 'a', {'notice': notice})
        work.registry = {'venues': {'a': {'listing': {'postcode': 'BS1 1AA'}}}}
        work.recover.return_value = None
        work.bound.return_value = 'b' * 64
        for body, scope in (('withdraw', None), ('Withdraw the notice. The pub has reopened.', {'action': 'trading-withdraw'})):
            reply = dict(reply, body=body)
            work.context.return_value = (issue, tag, reply, {})
            self.assertEqual(work.intake(100), 'recorded')
            payload = dict(v=1, issue=100, comment=200, hash=body_hash(body), head=HEAD, evidence='b' * 64)
            self.assertEqual(work.authorize(payload)[2], scope)
            if scope is None:
                self.assertEqual(work.consume(dict(payload, intent={'action': 'trading-withdraw'}), Mock(), publish),
                                 'awaiting-owner')
        publish.assert_not_called()

    def test_hermes_census_leaves_original_editorial_replies_to_the_trading_worker(self):
        venue = 'v-11111111-2222-4333-8444-555555555555'
        notice = {'venue_id': venue, 'text': 'Fixture notice.'}
        def case_body():
            key = body_hash(json.dumps(notice, sort_keys=True, separators=(',', ':')))[:24]
            state = dict(key=key, venue={'venue_id': venue}, notice=notice)
            marker = base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip('=')
            return f'Trading case\n\n<!-- bassbeermap-trading-review:v1:{marker} -->'

        issue = dict(number=100, user=BOT, state='open', body=case_body())
        reply = dict(id=200, user=OWNER, html_url=f'https://github.com/{REPOSITORY}/issues/100#issuecomment-200',
                     created_at='2026-12-13T12:00:00Z', updated_at='2026-12-13T12:00:00Z')
        api = Mock()
        api.pages.side_effect = lambda endpoint='', **_: [reply] if endpoint else [issue]
        api.unedited.return_value = True
        interpreter = Mock()
        registry = {'venues': {venue: {'listing': {'postcode': 'BS1 1AA'}}}}
        bundle = {'locations': {venue: {'precision': 'venue'}}, 'trading_notices': {venue: notice}}
        with patch('hermes_owner_decisions.load_cases', return_value=(None, {})), \
             patch('hermes_owner_decisions.read_json', side_effect=lambda path: registry if path.name == 'venue-registry.json' else bundle):
            for body in (' \tKeEp\r\n', '\vWithDRAW\f'):
                reply['body'] = body
                self.assertEqual(run(api, Path('.'), HEAD, True, interpreter=interpreter),
                                 [{'issue': 100, 'state': 'trading-js-reply'}])
            api.unedited.return_value = False
            self.assertEqual(list(collect(api, Path('.'), HEAD, True)), [(100, 'no-immutable-original', None)])
            api.unedited.return_value = True
            for body in ('\u00a0keep', '\u212aeep', 'withdraw.', 'keep\nwithdraw'):
                reply['body'] = body
                _, status, (payload, prompt) = next(collect(api, Path('.'), HEAD, True))
                self.assertEqual(status, 'ready')
                self.assertEqual(payload['hash'], body_hash(body))
                self.assertEqual(prompt['owner_reply'], body)
            api.dispatch.assert_not_called()
            interpreter.assert_not_called()

            notice['text'] = 'CAMRA reports the premises as temporarily closed. Check before travelling.'
            issue['body'] = case_body()
            reply['body'] = 'Withdraw the notice. The pub has reopened.'
            api.head.return_value = HEAD
            interpreter.return_value = {'action': 'trading-withdraw'}
            self.assertEqual(run(api, Path('.'), HEAD, True, interpreter=interpreter),
                             [{'issue': 100, 'state': 'submitted'}])
            self.assertEqual(api.dispatch.call_args.args[0]['hash'], body_hash(reply['body']))


if __name__ == '__main__':
    unittest.main()
