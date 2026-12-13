import base64
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

from directory_release import read_json, write_json, write_release
from trading_notice_candidate import check_decisions, stage
from venue_owner_intent import body_hash, receipt_key
from venue_review_cases import BOT, digest

from test_directory_release import registry_for, row


class TradingCandidateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.today = date.today()
        self.row = row()
        registry = registry_for([self.row])
        self.notice = dict(venue_id=self.row['venue_id'], text='Fixture notice',
                           published_at=(self.today - timedelta(days=7)).isoformat(), review_by=self.today.isoformat())
        write_json(self.root / 'trading-notices.json', dict(schema_version=1, notices=[self.notice], manual_hides=[]))
        write_release(self.root, [self.row], registry, {}, {self.row['postcode']: {'lat': 51.45, 'lng': -2.59}})

    def files(self):
        return {path.name: path.read_bytes() for path in self.root.iterdir() if path.is_file()}

    def test_renewal_and_withdrawal_change_only_notice_files(self):
        before = self.files()
        renewed = dict(self.notice, review_by=(self.today + timedelta(days=14)).isoformat())
        stage(self.root, [dict(old=self.notice, expected=renewed)], self.today)
        identifier = self.row['venue_id']
        bundle = read_json(self.root / 'directory-release.json')
        self.assertEqual(bundle['trading_notices'][identifier], renewed)
        stage(self.root, [dict(old=renewed, expected=None)], self.today)
        final = read_json(self.root / 'directory-release.json')
        self.assertEqual(final['trading_notices'], {})
        self.assertEqual(final['rows'], [self.row])
        self.assertEqual(final['locations'], bundle['locations'])
        after = self.files()
        self.assertEqual(set(before), set(after))
        self.assertEqual({name for name in after if before[name] != after[name]},
                         {'trading-notices.json', 'directory-release.json'})

    def test_stale_or_expired_decisions_fail_before_writing(self):
        before = self.files()
        with self.assertRaisesRegex(ValueError, 'current visible notice'):
            stage(self.root, [dict(old=dict(self.notice, text='Older notice'), expected=None)], self.today)
        with self.assertRaisesRegex(ValueError, 'next review date has arrived'):
            stage(self.root, [dict(old=self.notice, expected=dict(self.notice, text='Expired'))], self.today)
        self.assertEqual(self.files(), before)

    def test_replaying_a_prior_renewal_cannot_restore_a_withdrawn_notice(self):
        renewed = dict(self.notice, review_by=(self.today + timedelta(days=14)).isoformat())
        renewal = dict(old=self.notice, expected=renewed)
        stage(self.root, [renewal], self.today)
        stage(self.root, [dict(old=renewed, expected=None)], self.today)
        withdrawn = self.files()

        with self.assertRaisesRegex(ValueError, 'current visible notice'):
            stage(self.root, [renewal], self.today)

        self.assertEqual(self.files(), withdrawn)
        self.assertEqual(read_json(self.root / 'trading-notices.json')['notices'], [])
        self.assertEqual(read_json(self.root / 'directory-release.json')['trading_notices'], {})


class TradingPromotionGuardTests(unittest.TestCase):
    def test_current_owner_decision_is_rechecked_before_publishing(self):
        api = Mock(owner='owner', owner_id=91)
        api.url.return_value = 'https://github.test/issues/12'
        owner = dict(id=91, login='owner', type='User')
        original = dict(id=40, user=owner, body='original command', html_url=api.url() + '#issuecomment-40',
                        created_at='2026-12-03T12:00:00Z', updated_at='2026-12-03T12:00:00Z')
        body = 'Case\n\n<!-- bassbeermap-trading-review:v1:e30 -->'
        api.request.return_value = dict(number=12, state='open', user=BOT, body=body)
        api.pages.return_value = [original]
        guards = [dict(number=12, body=body, comment=original, reviewBy='2026-12-06')]
        check_decisions(api, guards, date(2026, 12, 5))
        with self.assertRaisesRegex(ValueError, 'next review date'):
            check_decisions(api, guards, date(2026, 12, 6))
        api.pages.return_value = [original, dict(original, id=41, body='Please wait')]
        with self.assertRaisesRegex(ValueError, 'latest owner decision changed'):
            check_decisions(api, guards, date(2026, 12, 5))
        api.request.return_value['body'] += 'updated'
        with self.assertRaisesRegex(ValueError, 'case changed'):
            check_decisions(api, guards, date(2026, 12, 5))

    def test_editorial_guard_verifies_the_original_and_only_the_exact_notice_effect(self):
        api = Mock(owner='owner', owner_id=91)
        api.url.return_value = 'https://github.test/issues/12'
        owner = dict(id=91, login='owner', type='User')
        old = dict(venue_id='fixture', text='Existing notice', source='Fixture operator',
                   published_at='2026-11-19', review_by='2026-12-03')
        for word in ('keep', 'withdraw'):
            with self.subTest(word=word):
                review = '2026-12-18' if word == 'keep' else None
                expected = dict(old, review_by=review) if review else None
                original = dict(id=40, user=owner, body=f' \t{word.upper()}\r\n', node_id='IC_fixture',
                                html_url=api.url() + '#issuecomment-40', created_at='2026-12-04T00:05:00Z',
                                updated_at='2026-12-04T00:05:00Z', performed_via_github_app=None)
                state = dict(notice=old, venue=dict(venue_id='fixture'),
                             key=body_hash(json.dumps(old, sort_keys=True, separators=(',', ':')))[:24],
                             decision=dict(kind='owner-editorial', action='still-accurate' if review else 'withdraw',
                                           expected=expected, id=40, commentUrl=original['html_url'],
                                           submittedDay='2026-12-04'))
                marker = base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip('=')
                issue = dict(number=12, state='open', user=BOT, created_at='2026-12-03T01:00:00Z',
                             body=f'Case\n\n<!-- bassbeermap-trading-review:v1:{marker} -->')
                guard = dict(number=12, body=issue['body'], comment=original, reviewBy=review)
                api.request.side_effect = lambda method, endpoint: issue if endpoint == '/12' else original
                ack = f'<!-- bass-owner-decision:v1:ack:{receipt_key(issue, original)}:{digest(old)} -->'
                api.pages.return_value = [original, dict(id=41, user=BOT, body=ack)]
                api.unedited.return_value = True
                candidate = {'fixture': expected} if expected else {}
                today = date(2026, 12, 6)
                releases = ({'fixture': old}, candidate)
                check_decisions(api, [guard], today, releases)
                api.unedited.assert_called_with(original)
                api.pages.return_value[1]['body'] = ack.replace(digest(old), '0' * 64)
                with self.assertRaisesRegex(ValueError, 'acknowledgement binds a different notice'):
                    check_decisions(api, [guard], today, releases)
                api.pages.return_value[1]['body'] = ack
                with self.assertRaisesRegex(ValueError, 'staged notice differs'):
                    check_decisions(api, [guard], today, (releases[0], {'fixture': dict(old, source='Different')}))
                with self.assertRaisesRegex(ValueError, 'does not bind'):
                    check_decisions(api, [guard], date(2026, 12, 11), releases)
                api.unedited.return_value = False
                with self.assertRaisesRegex(ValueError, 'could not be verified'):
                    check_decisions(api, [guard], today, releases)
                api.unedited.return_value = True
                for invalid in (word + '.', '\ufeff' + word, '\u212aeep', word + '\nkeep'):
                    original['body'] = invalid
                    with self.assertRaisesRegex(ValueError, 'must belong to one original trading case'):
                        check_decisions(api, [guard], today, releases)
                original['body'] = f' \t{word.upper()}\r\n'
                api.pages.return_value += [dict(original, id=42, body='Wait')]
                with self.assertRaisesRegex(ValueError, 'latest owner decision changed'):
                    check_decisions(api, [guard], today, releases)

                closure = dict(old, text='CAMRA reports the premises as temporarily closed. Check before travelling.')
                closure_effect = dict(closure, review_by=review) if review else None
                state.update(notice=closure, key=body_hash(json.dumps(closure, sort_keys=True, separators=(',', ':')))[:24],
                             decision=dict(state['decision'], expected=closure_effect))
                marker = base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip('=')
                issue['body'] = guard['body'] = f'Case\n\n<!-- bassbeermap-trading-review:v1:{marker} -->'
                api.pages.return_value = [original, dict(id=41, user=BOT, body=ack.replace(digest(old), digest(closure)))]
                releases = ({'fixture': closure}, {'fixture': closure_effect} if review else {})
                with self.assertRaisesRegex(ValueError, 'simple closure notice requires a decision with current evidence'):
                    check_decisions(api, [guard], today, releases)
