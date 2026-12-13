import base64
import copy
import json
import subprocess
import unittest
from html import unescape

from venue_inbox import make_plan
from venue_inbox_trading import present
from venue_owner_intent import OWNER_ID, REPOSITORY, TRADING, body_hash, identity, owner_scope, receipt_key
from venue_review_cases import BOT, digest


class TradingInboxTests(unittest.TestCase):
    ADVISORY = 'Confirm service arrangements before making a special journey.'
    SHORT_REPLIES = (
        '**`keep`** keeps the notice as written and schedules the next review 14 days after your comment (UTC).',
        '**`withdraw`** removes the notice only. The venue stays on the map.',
    )

    def setUp(self):
        self.venue_id = 'v-11111111-2222-4333-8444-555555555555'
        self.venue = dict(venue_id=self.venue_id, pub_name='The Example Inn', place_name='Exampletown')
        self.notice = dict(venue_id=self.venue_id, text='The venue is temporarily closed. Check before travelling.',
                           source='CAMRA', source_url='https://camra.org.uk/pubs/example-inn-123456',
                           published_at='2026-12-01', review_by='2026-12-10')
        self.state = dict(venue=self.venue, notice=self.notice, delivery='accepted')
        self.bundle = dict(rows=[dict(self.venue, postcode='BS1 1AA')],
                           locations={self.venue_id: {'precision': 'venue'}},
                           trading_notices={self.venue_id: self.notice})
        self.registry = {'venues': {self.venue_id: {'listing': dict(self.venue, postcode='BS1 1AA')}}}
        self.number = 123
        self.url = f'https://github.com/{REPOSITORY}/issues/{self.number}'

    def issue(self, audit=''):
        self.state['key'] = key = body_hash(json.dumps(self.notice, sort_keys=True, separators=(',', ':'),
                                                     ensure_ascii=False))[:24]
        venue, notice = self.venue, self.notice
        prefix = f'/review-trading-notice {key}'
        marker_json = json.dumps(self.state, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        marker = base64.urlsafe_b64encode(marker_json.encode()).decode().rstrip('=')
        delivery = {
            'accepted': 'SMTP accepted the reminder. Inbox delivery is unconfirmed.',
            'failed_pre_send': 'Could not start sending. The next scan can retry.',
        }[self.state['delivery']]
        return dict(
            number=self.number, html_url=self.url, state='open', user=dict(BOT),
            created_at='2026-12-10T00:00:00Z',
            title=f"Trading notice review: {venue['pub_name']} — {venue['place_name']} ({notice['review_by']} UTC)",
            body='\n\n'.join((
                f"{venue['pub_name']} | {venue['place_name']}",
                'Is the trading notice still accurate, or should it be amended or withdrawn?',
                f"Review by {notice['review_by']} (UTC).", f"Notice: {notice['text']}",
                f"Existing evidence: {notice['source']} — {notice['source_url']}",
                '### Owner response',
                'Post one command below as a new comment from the repository owner account. Replace the date and URL with your values.',
                f'`{prefix} still-accurate YYYY-MM-DD https://evidence-url`',
                f'`{prefix} amend YYYY-MM-DD https://evidence-url`',
                f'`{prefix} withdraw https://evidence-url`', f'`{prefix} cannot-verify`',
                audit or 'An accepted change goes through the protected release process.',
                f'### Reminder delivery\n\n{delivery}', f'<!-- bassbeermap-trading-review:v1:{marker} -->',
            )),
        )

    def render(self, issue, *comments):
        return present(issue, list(comments), self.bundle, self.registry)

    def comment(self, body, *, id=129, user=None):
        return dict(id=id, html_url=f'{self.url}#issuecomment-{id}', body=body,
                    user=user or dict(id=OWNER_ID, login=REPOSITORY.split('/')[0], type='User'),
                    created_at='2026-12-12T12:00:00Z', updated_at='2026-12-12T12:00:00Z')

    def decision(self, *, withdrawal=False):
        self.issue()
        action = 'withdraw' if withdrawal else 'still-accurate'
        date = '2026-12-31'
        url, evidence = self.notice['source_url'], 'CAMRA confirms the current trading position.'
        args = url if withdrawal else f'{date} {url}'
        reply = self.comment(f"/review-trading-notice {self.state['key']} {action} {args}\nEvidence: {evidence}")
        self.state['decision'] = dict(action=action, url=url, evidence=evidence, id=reply['id'],
                                      submittedDay='2026-12-12', commentUrl=reply['html_url'],
                                      expected=None if withdrawal else dict(self.notice, review_by=date))
        return reply

    def test_legacy_issue_becomes_action_first_and_is_idempotent(self):
        self.notice['text'] = self.ADVISORY
        issue = self.issue()
        before = copy.deepcopy((issue, self.bundle, self.registry))
        result = self.render(issue)
        self.assertEqual(set(result), {'label', 'title', 'body'})
        self.assertEqual(result['label'], 'Action required')
        self.assertEqual(result['title'], 'Trading notice review: The Example Inn — Exampletown | Keep, amend or withdraw?')
        first_screen, options = result['body'].split('<details>', 1)
        self.assertEqual(unescape(first_screen).strip().split('\n\n'), [
            '**Keep, amend or withdraw this notice?**',
            f"**Current notice:** {self.notice['text']}",
            '**Review due:** 2026-12-10 (UTC)',
            *self.SHORT_REPLIES,
        ])
        reply_options = options.split('</details>', 1)[0]
        self.assertIn('a dated operator update', reply_options)
        prefix = f"/review-trading-notice {self.state['key']}"
        for command in ('still-accurate YYYY-MM-DD https://evidence-url', 'amend YYYY-MM-DD https://evidence-url',
                        'withdraw https://evidence-url', 'cannot-verify'):
            self.assertNotIn(prefix, first_screen)
            self.assertIn(f'{prefix} {command}\n', reply_options)
        suffix = TRADING.search(issue['body'])[0]
        self.assertTrue(result['body'].endswith(suffix))
        self.assertIn(issue['body'].removesuffix(suffix), result['body'])
        updated = dict(issue, **result)
        self.assertEqual(identity(updated), identity(issue))
        self.assertEqual(self.render(updated), result)
        legacy_head = '\n\n'.join(first_screen.strip().split('\n\n')[:3] + [
            '**Reply:** Open “Reply options” below and copy one template. If unsure, choose **Cannot verify**.',
        ])
        self.assertEqual(self.render(dict(updated, body=legacy_head + '\n\n<details>' + options)), result)
        self.assertEqual(before, (issue, self.bundle, self.registry))

    def test_simple_closure_offers_evidence_and_migrates_old_folded_headings(self):
        issue = self.issue()
        result = self.render(issue)
        self.assertIn('current independent evidence for the same premises', result['body'])
        self.assertNotIn('`keep`', result['body'])
        self.assertNotIn('`withdraw`', result['body'])
        previous = result['body'].replace(
            '**Reply:** Open “Reply options” below and copy one template. If unsure, choose **Cannot verify**.',
            '\n\n'.join(self.SHORT_REPLIES),
        )
        self.assertEqual(self.render(dict(issue, title=result['title'], body=previous)), result)
        old_native = issue['body'].replace('### Owner response\n\n', '### Owner response\n\n'
            'Reply with exactly `keep` to keep the existing notice and set its next review 14 days after your reply (UTC), '
            'or exactly `withdraw` to remove only the notice. These editorial replies leave the venue and pin in place.\n\n')
        updated = self.render(dict(issue, body=old_native))
        first_screen, _, history = updated['body'].partition('<summary>Original review and technical history</summary>')
        self.assertNotIn('`keep`', first_screen)
        self.assertIn('exactly `keep`', history)
        self.assertEqual(self.render(dict(issue, **updated)), updated)
        for word, action in (('keep', 'still-accurate'), ('withdraw', 'withdraw')):
            reply = self.comment(word)
            effect = dict(self.notice, review_by='2026-12-26') if word == 'keep' else None
            self.state['decision'] = dict(kind='owner-editorial', action=action, id=reply['id'],
                                          commentUrl=reply['html_url'], submittedDay='2026-12-12', expected=effect)
            self.assertIsNone(self.render(self.issue(), reply))

    def test_reply_is_pending_until_an_authenticated_stage_or_question(self):
        issue = self.issue()
        reply = self.comment('Keep the notice. Review on 2026-12-31.')
        self.assertEqual(owner_scope(reply['body'], 'trading', ''),
                         {'action': 'trading-keep', 'review_by': '2026-12-31'})
        key = receipt_key(issue, reply)
        stage = f"<!-- bass-owner-decision:v1:staged:{key}:{'a' * 40} -->"
        question = f"<!-- bass-owner-decision:v1:question:{key}:{'a' * 64} -->"
        old_presentation = dict(issue, **self.render(issue))
        self.assertEqual(self.render(old_presentation, reply)['label'], 'Investigating')
        self.assertEqual(self.render(issue, reply, self.comment(stage, id=130))['label'], 'Investigating')
        self.assertEqual(self.render(issue, reply, self.comment(stage, user=BOT, id=130))['label'], 'Approved')
        self.assertEqual(self.render(issue, reply, self.comment(question, user=BOT, id=130))['label'], 'Action required')
        self.assertEqual(self.render(issue, dict(reply, updated_at='2026-12-12T13:00:00Z'))['label'], 'Action required')

    def test_structured_approval_readback_and_failure(self):
        earlier_title = self.render(self.issue())['title']
        reply = self.decision()
        issue = self.issue()
        self.assertEqual(self.render(issue, reply)['label'], 'Approved')
        self.assertEqual(self.render(dict(issue, title=earlier_title), reply), self.render(issue, reply))
        self.assertEqual(self.render(issue, dict(reply, body='Different command'))['label'], 'Blocked')
        self.state['progress'] = dict(phase='blocked', label='Protected promotion was not confirmed. See the Actions run. The next scan checks main before any retry.')
        self.assertEqual(self.render(self.issue(), reply)['label'], 'Blocked')
        del self.state['progress']
        self.bundle['trading_notices'][self.venue_id] = self.state['decision']['expected']
        result = self.render(issue, reply)
        self.assertEqual(result['label'], 'Approved')
        self.assertIn('verify the public notice change', result['title'])
        self.assertIsNone(self.render(issue))

    def test_withdrawal_waits_for_public_readback_when_record_is_removed(self):
        reply = self.decision(withdrawal=True)
        del self.bundle['trading_notices'][self.venue_id]
        self.assertEqual(self.render(self.issue(), reply)['label'], 'Approved')

    def test_short_commands_require_the_exact_original_reply_and_notice_effect(self):
        self.notice['text'] = self.ADVISORY
        for action, word in (('still-accurate', 'keep'), ('withdraw', 'withdraw')):
            with self.subTest(action=action):
                reply = self.comment(f' \t{word.upper()}\r\n')
                expected = dict(self.notice, review_by='2026-12-26') if word == 'keep' else None
                self.state['decision'] = dict(kind='owner-editorial', action=action, id=reply['id'],
                                              commentUrl=reply['html_url'], submittedDay='2026-12-12', expected=expected)
                self.bundle['trading_notices'][self.venue_id] = self.notice
                self.assertEqual(self.render(self.issue(), reply)['label'], 'Approved')
                self.assertEqual(self.render(self.issue(), dict(reply, body=word + '.'))['label'], 'Blocked')
                self.assertEqual(self.render(self.issue(), dict(reply, updated_at='2026-12-12T13:00:00Z'))['label'], 'Blocked')
                newer = self.comment('Owner reply recorded. Please wait.', id=reply['id'] + 1)
                self.assertEqual(self.render(self.issue(), reply, newer)['label'], 'Investigating')
                marker = f'<!-- bass-owner-decision:v1:ack:{receipt_key(self.issue(), reply)}:'
                wrong = self.comment(f"{marker}{'0' * 64} -->", user=BOT, id=130)
                valid = dict(wrong, body=f'{marker}{digest(self.notice)} -->')
                self.assertEqual(self.render(self.issue(), reply, wrong)['label'], 'Blocked')
                self.assertEqual(self.render(self.issue(), reply, valid)['label'], 'Approved')
                self.assertEqual(self.render(self.issue(), reply, valid, dict(valid, id=131))['label'], 'Blocked')
                self.assertEqual(self.render(self.issue(), reply, reply)['label'], 'Blocked')
                saved = self.state['decision'].pop('kind')
                self.assertIsNone(self.render(self.issue(), reply))
                self.state['decision']['kind'] = saved
                self.state['decision']['expected'] = dict(self.notice, review_by='2026-12-27')
                self.assertIsNone(self.render(self.issue(), reply))

    def test_real_js_editorial_states_are_projected_by_the_inbox(self):
        self.notice['text'] = self.ADVISORY
        for body, effect in ((' \tKEeP\r\n', dict(self.notice, review_by='2026-12-26')),
                             ('\vWiThDrAw\f', None)):
            with self.subTest(body=body):
                issue = {key: value for key, value in self.issue().items() if key not in ('title', 'body')}
                issue.update(id=42, labels=[{'name': 'Approved'}])
                reply = self.comment(body)
                receipt = f'<!-- bass-owner-decision:v1:ack:{receipt_key(issue, reply)}:{digest(self.notice)} -->'
                comments = [reply, self.comment(receipt, user=BOT, id=130)]
                for comment in comments:
                    comment['issue_url'] = f'https://api.github.com/repos/{REPOSITORY}/issues/{self.number}'
                result = subprocess.run(['node', 'tests/emit_trading_inbox_states.mjs'],
                                        input=json.dumps(dict(template=issue, comments=comments, bundle=self.bundle,
                                                              venue=self.venue_id,
                                                              publishedNotice=effect)),
                                        check=True, capture_output=True, encoding='utf-8')
                states = json.loads(result.stdout)
                self.assertEqual(states['pending']['comments'][0]['body'], body)
                for name, notice, label, title in (
                    ('open', self.notice, 'Action required', 'Keep, amend or withdraw?'),
                    ('pending', self.notice, 'Approved', 'publish the checked notice decision'),
                    ('held', self.notice, 'Blocked', 'check the trading release failure'),
                    ('readback', effect, 'Approved', 'verify the public notice change'),
                ):
                    state = states[name]
                    bundle = dict(self.bundle, trading_notices={self.venue_id: notice} if notice else {})
                    updated = present(state['issue'], state['comments'], bundle, self.registry)
                    self.assertEqual(updated['label'], label, name)
                    self.assertIn(title, updated['title'])
                    wrapped = dict(state['issue'], **updated)
                    self.assertEqual(present(wrapped, state['comments'], bundle, self.registry), updated)
                    changes, held, _ = make_plan([state['issue']], {str(self.number): state['comments']},
                                                 bundle, self.registry, [present])
                    self.assertEqual(held, [])
                    self.assertEqual(changes[0].label, label)
                    self.assertEqual(changes[0].fields['body'], updated['body'])
                pending = states['pending']
                thread = pending['comments'][:1]
                changes, held, _ = make_plan([dict(pending['issue'], comments=1)], {str(self.number): thread},
                                             self.bundle, self.registry, [present])
                self.assertEqual(held, [])
                self.assertEqual(changes[0].label, 'Approved')
                self.assertEqual(changes[0].fields, {})
                self.assertEqual(states['closed'], states['replay'])
                for name in ('closed', 'replay', 'stale'):
                    state = states[name]
                    notice = state.get('notice', effect)
                    bundle = dict(self.bundle, trading_notices={self.venue_id: notice} if notice else {})
                    self.assertIsNone(present(state['issue'], state['comments'], bundle, self.registry))
                    changes, held, _ = make_plan([state['issue']], {str(self.number): state['comments']},
                                                 bundle, self.registry, [present])
                    if name == 'stale':
                        self.assertEqual((changes, held), ([], [self.number]))
                    else:
                        self.assertEqual(held, [])
                        self.assertEqual(changes[0].operations(), ['remove Approved'])

    def test_unverifiable_notice_and_failed_reminder(self):
        self.issue()
        reply = self.comment(f"/review-trading-notice {self.state['key']} cannot-verify")
        self.state['decision'] = dict(action='cannot-verify', id=reply['id'], submittedDay='2026-12-12',
                                      commentUrl=reply['html_url'])
        self.assertEqual(self.render(self.issue(), reply)['label'], 'Action required')
        del self.state['decision']
        self.state['delivery'] = 'failed_pre_send'
        self.assertEqual(self.render(self.issue())['label'], 'Blocked')

    def test_opaque_legacy_evidence_is_inert_and_preserved(self):
        self.notice['text'] = 'Closure? <img src=x onerror=alert(1)> [link](https://evil.invalid) @test'
        issue = self.issue(audit='`````\n</details>\n[link](https://evil.invalid)')
        result = self.render(issue)
        above_archive, archive = result['body'].split('<summary>Original review and technical history</summary>')
        self.assertNotIn('<img', above_archive)
        self.assertNotIn('https://evil.invalid', above_archive)
        self.assertNotIn('@test', above_archive)
        self.assertIn('\n``````text\nThe Example Inn', archive)
        self.assertEqual(self.render(dict(issue, **result)), result)

    def test_closed_unrelated_unbound_and_tampered_issues_are_ignored(self):
        issue = self.issue()
        edited = dict(issue, **self.render(issue))
        edited['body'] = 'Owner notes\n\n' + edited['body']
        for other in (dict(issue, state='closed'), dict(issue, pull_request={}), dict(issue, locked=True),
                      dict(issue, comments=1), dict(issue, title='Unrelated owner issue'),
                      dict(issue, html_url='https://github.com/other/repo/issues/123'),
                      dict(issue, user=dict(BOT, id=42)), dict(issue, body='<!-- bass-maps-audit-case:sample -->'),
                      dict(issue, body=issue['body'] + '\n'), edited,
                      dict(issue, body=issue['body'].replace('### Owner response', '<!-- bass-trading-test:extra -->\n\n### Owner response'))):
            with self.subTest(other=other.get('title')):
                self.assertIsNone(self.render(other))
        self.bundle['rows'].append(dict(self.bundle['rows'][0]))
        self.assertIsNone(self.render(issue))
        self.bundle['rows'].pop()
        self.bundle['trading_notices'][self.venue_id] = dict(self.notice, text='Changed material evidence.')
        self.assertIsNone(self.render(issue))

    def test_tampered_decision_controls_are_ignored(self):
        reply = self.decision()
        self.state['progress'] = dict(phase='staged', label='Approved instantly')
        self.assertIsNone(self.render(self.issue(), reply))
        del self.state['progress']
        self.state['decision']['expected']['text'] = 'Unapproved wording'
        self.assertIsNone(self.render(self.issue(), reply))


if __name__ == '__main__':
    unittest.main()
