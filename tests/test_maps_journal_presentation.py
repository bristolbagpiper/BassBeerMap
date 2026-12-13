"""Offline presentation and compatibility checks for new Maps journal comments."""

import base64
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from bass_maps_cases import encode
from bass_maps_followthrough import journal_comment, journal_states
from bass_maps_owner import question_introduction, update
from tests.test_bass_maps_cases import MemoryIssues
from venue_review_cases import BOT


ISSUE = {'number': 42, 'id': 100042}
VENUE = 'v-5b7a8e74-1d57-5f25-bf27-3a0ac1c18b7c'
FOLD = '<details>\n<summary>Evidence and check history</summary>\n\n'


def state(**changes):
    return dict(dict(issue=ISSUE['number'], issue_id=ISSUE['id'], venue=VENUE, revision=1,
                     postcodes=dict(directory='AB1 2CD', references=['AB12EF'], directions='AB1 2EF'),
                     fields=dict(directory_postcode='source_preserved'), attempts=0, visits=0,
                     due=None, result=None, status='publisher_review'), **changes)


def old_marker(record):
    token = base64.urlsafe_b64encode(encode(record).encode('ascii')).decode('ascii').rstrip('=')
    return f'<!-- bass-maps-followup:v1:{token} -->'


class MapsJournalPresentationTest(unittest.TestCase):
    def test_scheduled_summary_folds_the_exact_legacy_report_and_keeps_marker_outside(self):
        record = state(status='scheduled', due='2026-12-14T06:00:00+00:00',
                       result=dict(at='2026-12-13T07:40:00Z', observations=[['unavailable', 'unavailable']]),
                       evidence_retention=dict(reasons=['Earlier comparison retained.'],
                                               urls=['https://camra.org.uk/pubs/example-170979']))
        original_report = '\n\n'.join([
            '### Maps audit follow-through',
            'Directory source postcode AB1 2CD.',
            'Reference postcodes AB1 2EF.',
            'Published directions postcode AB1 2EF.',
            '- Directory postcode · source preserved.',
            'Targeted audit result at 2026-12-13T07:40:00Z · unavailable.',
            'The browser returned no evidence. This result did not use a check.',
            'Targeted browser check 1 of 2 eligible from 2026-12-14T06:00:00+00:00.',
            '**Evidence-only disposition.** This records what the evidence supports.',
            'Earlier comparison retained&#46;',
            'Recorded evidence [CAMRA](<https://camra.org.uk/pubs/example-170979>).',
        ])
        body = journal_comment(record)
        self.assertEqual(body, 'No owner action yet. The next Maps check is eligible from 14 Dec 2026 at 06:00 UTC.\n\n'
                         f'{FOLD}{original_report}\n\n</details>\n\n{old_marker(record)}')

        newer = dict(record, revision=2)
        comments = [dict(user=BOT, body=journal_comment(newer)),
                    dict(user=BOT, body=f'{original_report}\n\n{old_marker(record)}'),
                    dict(user={'login': 'someone'}, body=journal_comment(newer))]
        self.assertEqual(journal_states(ISSUE, comments, VENUE), [record, newer])

    def test_status_line_reflects_the_current_revision(self):
        earlier_question = dict(text='Approve the earlier recommendation?')
        cases = [
            ('assessment', 'Maps evidence is under assessment.'),
            ('exhausted', 'Targeted Maps checks have ended. Publisher review remains open.'),
            ('postal_evidence_held', 'Directions evidence is awaiting publisher review.'),
            ('owner_reply_preserved', 'The existing owner reply remains on record.'),
            ('publisher_review', 'Publisher review remains open.'),
            ('retained_readback', 'Owner decision recorded. The published field still needs verification.'),
        ]
        for status, summary in cases:
            with self.subTest(status=status):
                body = journal_comment(state(status=status, question=earlier_question))
                self.assertTrue(body.startswith(f'{summary}\n\n{FOLD}'))
                self.assertNotIn(earlier_question['text'], body)

    def test_inconclusive_review_does_not_claim_all_fields_are_settled(self):
        primary = dict(outcome='google_primary_inconclusive', at='2026-12-13', panels=[], problems=[],
                       reasons=[], supplementary=[], current=dict(name='Example', street='', postcode='AB1 2CD',
                                                                   marker=dict(lat=51, lng=-2), link='', place_id=''))
        body = journal_comment(state(status='complete', google_primary=primary,
                                     fields=dict(maps_point='check_marker')))
        self.assertTrue(body.startswith('Evidence review complete. The checks found no supported correction.\n\n'
                                        f'{FOLD}'))

    def test_new_question_is_visible_once_and_remains_an_authenticated_introduction(self):
        api = MemoryIssues('offline')
        issue = api.seed(ISSUE['number'])
        workflow = SimpleNamespace(api=api, assert_main=Mock())
        question = dict(id='a' * 64, text='### Owner decision — Directions address\n\nUse 10 High Street?')
        found = (issue, state(), api.comments)
        revised = update(workflow, found, status='owner_question', question=question)
        introduction = api.comments[0]
        body = introduction['body']
        self.assertTrue(body.startswith('See the top of this issue for any current owner decision.\n\n' + FOLD))
        self.assertIn(f'</details>\n\n{old_marker(revised)}\n\n{question["text"]}', body)
        self.assertEqual(body.count(question['text']), 1)

        update(workflow, (issue, revised, api.comments),
               google_revalidation=dict(at='2026-12-13', problem=dict(kind='technical', reason='unavailable')))
        held_body = api.comments[1]['body']
        self.assertTrue(held_body.startswith('The earlier question is on hold for a fresh Maps check.'))
        self.assertNotIn(question['text'], held_body)
        self.assertIs(question_introduction(api.comments, question), introduction)
