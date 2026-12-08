import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

from directory_release import read_json, write_json, write_release
from trading_notice_candidate import check_decisions, stage
from venue_review_cases import BOT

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


class TradingPromotionGuardTests(unittest.TestCase):
    def test_current_owner_decision_is_rechecked_before_publishing(self):
        api = Mock(owner='owner', owner_id=91)
        api.url.return_value = 'https://github.test/issues/12'
        owner = dict(id=91, login='owner', type='User')
        original = dict(id=40, user=owner, body='original command', html_url=api.url() + '#issuecomment-40',
                        created_at='2026-12-03T12:00:00Z', updated_at='2026-12-03T12:00:00Z')
        body = 'Case\n\n<!-- bassbeermap-trading-review:v1:fixture -->'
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
