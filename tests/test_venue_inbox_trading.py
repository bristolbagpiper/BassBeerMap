import base64
import copy
import json
import unittest
from html import unescape

from venue_inbox_trading import present
from venue_owner_intent import OWNER_ID, REPOSITORY, TRADING, body_hash, identity, owner_scope, receipt_key
from venue_review_cases import BOT


class TradingInboxTests(unittest.TestCase):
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
            '**Reply:** Open “Reply options” below and copy one template. If unsure, choose **Cannot verify**.',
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
        self.assertEqual(before, (issue, self.bundle, self.registry))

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
