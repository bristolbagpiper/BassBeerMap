"""Offline checks using the regular intake, journal and owner reply formats."""

import copy
from datetime import timedelta
from html import unescape
import re
import unittest
from unittest.mock import patch

import bass_maps_owner as owner
from bass_maps_assessment import panel_details, visitor_approval
from bass_maps_case_intake import case_identity
from bass_maps_cases import payloads, project
from bass_maps_followthrough import journal_comment, read_journal
from tests.test_bass_maps_cases import NOW, build_projection, public_at, run
from tests.test_bass_maps_owner import ADDRESS, OwnerApi
from venue_inbox_maps import CLOSING, HISTORY, MARKDOWN_LINK, TRAILER, action_view, original_issue, present, title_token
from venue_owner_intent import body_hash, digest, receipt_key
from venue_owner_maps import NamedPlace
from venue_owner_workflow import Workflow
from venue_review_cases import BOT


class MapsInboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.public = public_at()
        cls.venue = next(row['venue_id'] for row in cls.public[1]['rows']
                         if row['pub_name'] == 'Rams Head' and row['postcode'] == 'WA3 2EY')
        current, observations, status = build_projection(cls.public, ids=[(cls.venue, 'ambiguous')])
        cls.payload = next(payloads(current, status, project(current, observations, status, cls.public)))

    def setUp(self):
        identity, self.bundle, self.registry = self.public
        self.api = OwnerApi(identity['source_commit'])
        result = run(self.api, self.payload, self.public)['cases'][0]
        self.number, self.issue = result['issue'], self.api.issues[result['issue']]
        self.work = Workflow.__new__(Workflow)
        self.work.api, self.work.head = self.api, self.api.commit
        self.work.bundle, self.work.registry = self.bundle, self.registry
        self.api.writes.clear()

    def render(self):
        return present(self.issue, self.api.comments, self.bundle, self.registry)

    def use(self, result):
        self.issue.update(title=result['title'], body=result['body'])

    def journal(self, *, question=None, **changes):
        latest = read_journal(self.issue, self.api.thread_comments(self.issue['number']), self.venue)
        state = dict(latest, revision=latest['revision'] + 1, **changes)
        if question is not None:
            state['question'] = question
        text = journal_comment(state)
        if question is not None:
            text += f'\n\n{question["text"]}\n\n<!-- bass-maps-owner-question:{question["id"]} -->'
        self.api.add_comment(self.number, text, BOT)
        return state

    def ask(self, action='postal'):
        found = owner.context(self.work, self.number)
        report = None
        if action == 'postal':
            field = 'postal_directions'
            question = owner.make_question(found, field, address=ADDRESS)
        else:
            field = 'maps_link'
            _, _, _, row, location, _ = found
            panels = {cid: NamedPlace(cid, row['pub_name'], ADDRESS['address'], location['lat'], location['lng'])
                      for cid in ('12962205427021070805', '12962205427021070806')}
            if action == 'link':
                panels.pop('12962205427021070806')
            question = owner.make_question(found, field, checked=panels)
            report = owner.primary_report(found, [panel_details(panel) for panel in panels.values()],
                                          [], 'owner_question', [])
        fields = dict(found[1]['fields'], **{field: 'checked_directions_change' if action == 'postal'
                                            else 'checked_destination_change'})
        self.journal(question=question, status='owner_question', due=None, fields=fields, google_primary=report)
        return question

    def test_scheduled_presentation_is_deterministic_and_preserves_original(self):
        old = copy.deepcopy(self.issue)
        comments = copy.deepcopy(self.api.comments)
        result = self.render()
        self.assertEqual(set(result), {'label', 'title', 'body'})
        self.assertEqual(result['label'], 'Investigating')
        self.assertIn('Rams Head, ', result['title'])
        self.assertTrue(result['body'].startswith('**No reply needed.** Automated recheck eligible'))
        self.assertTrue(result['title'].endswith(': checking the Maps listing'))
        self.assertIn('no unique business match', result['body'].split(HISTORY)[0])
        self.assertIn((NOW + timedelta(days=1)).strftime('%d %b %Y, 06:00'), result['body'])
        self.use(result)
        self.assertEqual(result, self.render())
        self.assertEqual(result, present(self.issue, list(reversed(comments)), self.bundle, self.registry))
        self.assertEqual(original_issue(self.issue), old)
        self.assertEqual(case_identity(self.issue, comments), case_identity(old, comments))
        self.assertEqual(TRAILER.search(self.issue['body'])[0], TRAILER.search(old['body'])[0])
        self.assertEqual(self.api.comments, comments)
        self.assertEqual(self.api.writes, [])

    def test_scoped_question_reply_then_staged_approval(self):
        question = self.ask()
        result = self.render()
        self.assertEqual(result['label'], 'Action required')
        opening = result['body'].split('<details>')[0]
        self.assertIn('248 Slag Lane', opening)
        self.assertIn('`approve` or `keep existing`', opening)
        self.use(result)
        found = owner.context(self.work, self.number)
        self.assertTrue(owner.question_current(found, question))
        self.assertIsNone(owner.authenticated_reply(self.work, found))
        reply = self.api.add_comment(self.number, 'Approve')
        self.assertEqual(owner.authenticated_reply(self.work, owner.context(self.work, self.number)), reply)
        self.assertEqual(self.render()['label'], 'Investigating')
        key = receipt_key(self.issue, reply)
        self.work.record(self.number, 'staged', key, 'Candidate staged', 'a' * 40)
        result = self.render()
        self.assertEqual(result['label'], 'Investigating')
        self.assertIn('Publication is unconfirmed.', result['body'])
        self.use(result)
        self.journal(readback_failure={'field': 'postal_directions', 'owner': key, 'reason': 'release-assets',
                                       'attempts': 1, 'retry_on': '2026-12-10'})
        self.assertEqual(self.render()['label'], 'Approved')
        self.assertIn('on or after 2026-12-10 UTC', self.render()['body'])
        self.journal(readback_failure={'field': 'postal_directions', 'owner': key, 'reason': 'release-assets',
                                       'attempts': 3, 'retry_on': '2026-12-12'})
        self.assertEqual(self.render()['label'], 'Blocked')
        self.api.add_comment(self.number, 'Keep existing')
        self.assertEqual(self.render()['label'], 'Investigating')

    def test_choices_and_original_owner_clarification(self):
        question = self.ask('choices')
        result = self.render()
        self.assertEqual(result['label'], 'Action required')
        self.assertNotIn('`approve`', result['body'].split(HISTORY)[0])
        self.assertIn('`12962205427021070805`', result['body'].split(HISTORY)[0])
        self.use(result)
        reply = self.api.add_comment(self.number, 'Approve')
        self.assertEqual(self.render()['label'], 'Investigating')
        self.work.record(self.number, 'ack', receipt_key(self.issue, reply), 'Choose a Maps CID', question['id'])
        self.assertEqual(self.render()['label'], 'Action required')

    def test_compact_house_number_question_links_only_the_relevant_sources(self):
        issue, state, comments, row, location, entry = owner.context(self.work, self.number)
        current = {'street': '6 Example Road', 'postcode': row['postcode']}
        location = dict(location, directions_address=current)
        camra = 'https://camra.org.uk/pubs/example'
        entry = dict(entry, verified_pin={'evidence': [
            {'url': camra, 'reference_address': current['street'], 'reference_postcode': current['postcode'],
             'checked_at': '2026-12-10'},
        ]})
        found = issue, state, comments, row, location, entry
        panel = NamedPlace('1234', 'Example', f"8 Example Rd, {row['postcode']}", location['lat'], location['lng'])
        address = dict(panel_details(panel), named_place=digest(visitor_approval(panel)))
        question = owner.make_question(found, 'postal_directions', address=address)
        label, title, lines = action_view(found, question)
        self.assertEqual(label, 'Action required')
        self.assertEqual(title, 'change 6 to 8 Example Rd?')
        self.assertEqual(unescape(lines[0]), f"**Current:** 6 Example Road, {row['postcode']}")
        self.assertEqual(unescape(lines[1]), f"**Proposed:** 8 Example Rd, {row['postcode']}")
        self.assertEqual(lines[2], f'**Why:** [Google](<{panel.link}>) shows 8. [CAMRA](<{camra}>) shows 6.')
        self.assertLess(len(MARKDOWN_LINK.sub('source', ' '.join(lines)).split()), 50)

    def test_compact_named_link_uses_the_structured_panel(self):
        self.ask('link')
        opening = self.render()['body'].split(HISTORY)[0]
        self.assertEqual(re.findall(r'^\*\*([^*]+):\*\*', opening, re.M), ['Current', 'Proposed', 'Why', 'Reply'])
        self.assertIn('**Proposed:** [Rams Head](<https://www.google.com/maps?cid=12962205427021070805>)', opening)
        self.assertIn('**Reply:** `approve` or `keep existing`, or give the correct link.', opening)
        self.assertNotIn('Sources:', opening)
        self.assertLess(len(MARKDOWN_LINK.sub('name', opening).split()), 50)

    def test_pin_proposal_uses_the_checked_coordinates(self):
        issue, state, comments, row, location, entry = owner.context(self.work, self.number)
        panel = NamedPlace('1234', 'Example', f"8 Example Rd, {row['postcode']}", location['lat'] + 0.002,
                           location['lng'])
        location = dict(location, google_listing={'maps_url': panel.link})
        state = dict(state, google_primary={'panels': [panel_details(panel)]})
        found = issue, state, comments, row, location, entry
        question = owner.make_question(found, 'maps_point', point=visitor_approval(panel))
        _, _, lines = action_view(found, question)
        self.assertEqual(unescape(lines[1]), f'**Proposed:** [{panel.lat}, {panel.lng}](<{panel.link}>)')
        state['google_primary']['panels'][0]['marker']['lat'] += 0.001
        with self.assertRaisesRegex(ValueError, 'differs from the checked proposal'):
            action_view(found, question)

    def test_stale_question_and_edited_reply_do_not_show_as_approved(self):
        self.ask()
        reply = self.api.add_comment(self.number, 'Approve')
        self.work.record(self.number, 'staged', receipt_key(self.issue, reply), 'Candidate staged', 'a' * 40)
        edited = dict(reply, updated_at='2026-12-10T00:00:00Z')
        self.assertEqual(present(self.issue, [*self.api.comments[:-2], edited, self.api.comments[-1]],
                                 self.bundle, self.registry)['label'], 'Blocked')
        changed = copy.deepcopy(self.bundle)
        changed['locations'][self.venue]['lat'] += 0.001
        self.assertEqual(present(self.issue, self.api.comments, changed, self.registry)['label'], 'Investigating')

    def test_public_readback_receipt_finishes_approved_phase(self):
        question = self.ask()
        reply = self.api.add_comment(self.number, 'Approve')
        key = receipt_key(self.issue, reply)
        self.work.record(self.number, 'staged', key, 'Candidate staged', 'a' * 40)
        directions = {k: question['proposal'][k] for k in ('street', 'postcode')}
        bundle, registry = copy.deepcopy((self.bundle, self.registry))
        bundle['locations'][self.venue]['directions_address'] = dict(directions, owner_reviewed=True)
        registry['venues'][self.venue]['reviewed_postal_address'] = dict(
            directions, scope='maps-directions', review_url=reply['html_url'])
        self.assertEqual(present(self.issue, self.api.comments, bundle, registry)['label'], 'Approved')
        self.work.record(self.number, 'public', key, 'Public result verified', 'b' * 40)
        self.assertEqual(present(self.issue, self.api.comments, bundle, registry)['label'], 'Investigating')
        self.assertEqual(self.render()['label'], 'Blocked')

    def test_conflict_technical_retry_and_new_browser_attempt(self):
        self.journal(result={'at': NOW.isoformat(), 'observations': [['not_reached', 'unavailable']]})
        self.assertEqual(self.render()['label'], 'Blocked')
        self.assertIn('eligible from', self.render()['body'].split('<details>')[0])
        self.journal(status='publisher_review', due=None,
                     google_primary={'outcome': 'google_primary_conflict', 'at': NOW.isoformat(),
                                     'current': {'name': 'Rams Head', 'street': '', 'postcode': 'WA3 2EY',
                                                 'marker': {'lat': 52, 'lng': 0}, 'link': None, 'place_id': None},
                                     'panels': [], 'problems': [], 'supplementary': [],
                                     'reasons': ['Checked panels disagree materially.']})
        self.assertEqual(self.render()['label'], 'Blocked')
        self.assertIn('Checked panels disagree materially', self.render()['body'])

    def test_wrong_identity_missing_receipt_incomplete_thread_and_tampering(self):
        original = copy.deepcopy(self.issue)
        self.assertIsNone(present(dict(original, state='closed'), self.api.comments, self.bundle, self.registry))
        self.assertIsNone(present(dict(original, user={}), self.api.comments, self.bundle, self.registry))
        self.assertIsNone(present(dict(original, id=original['id'] + 1), self.api.comments, self.bundle, self.registry))
        self.assertIsNone(present(dict(original, comments=20), self.api.comments, self.bundle, self.registry))
        self.assertIsNone(present(original, self.api.comments[1:], self.bundle, self.registry))
        for injection in ('<img src=x>', '[source](<https://untrusted.example/data>)',
                          '![tracking](<https://www.google.com/maps?cid=1>)', 'https://untrusted.example'):
            tampered = dict(original, body=injection + '\n\n' + original['body'])
            self.assertIsNone(present(tampered, self.api.comments, self.bundle, self.registry))
        result = self.render()
        self.use(result)
        self.issue['body'] = self.issue['body'].replace('No reply needed.', 'Reply with anything.', 1)
        self.assertIsNone(self.render())
        self.use(result)
        self.api.comments[-1]['updated_at'] = '2026-12-10T10:00:00Z'
        self.assertIsNone(self.render())

    def test_reopened_historical_fingerprint_and_owner_authority_survive_presentation(self):
        first = read_journal(self.issue, self.api.thread_comments(self.issue['number']), self.venue)
        check = lambda minute: {'at': (NOW + timedelta(minutes=minute)).isoformat(),
                               'observations': [['ambiguous', 'search']]}
        self.journal(attempts=1, visits=1, result=check(1), checks=[check(1)])
        self.journal(attempts=2, visits=2, result=check(2), checks=[check(1), check(2)])
        self.journal(status='complete', due=None, evidence_retention={'reasons': [], 'urls': [], 'owner_seen': None})
        baseline = copy.deepcopy(self.api.comments)
        closed_at = '2026-12-09T11:30:00Z'
        historical = dict(self.issue, closed_at=closed_at)
        fingerprint = owner.closed_reassessment_token(historical, baseline)
        found = owner.context(self.work, self.number)
        _, _, _, row, location, _ = found
        cid = '12962205427021070805'
        panel = NamedPlace(cid, row['pub_name'], ADDRESS['address'], location['lat'], location['lng'])
        question = owner.make_question(found, 'maps_link', checked={cid: panel})
        self.journal(question=question, status='owner_question', fields=dict(first['fields'], maps_link='checked_destination_change'),
                     google_reassessment={'original': fingerprint, 'closed_at': closed_at})
        with patch.dict(owner.CLOSED_REASSESSMENT, {self.number: fingerprint}):
            self.assertIsNotNone(owner.reassessment_context(self.work, self.number))
            suffix = TRAILER.search(historical['body'])
            old_opening = '**Owner action.** Reply here about the Maps link.'
            old_title = self.render()['title']
            seal = digest([self.number, self.issue['id'], old_title, old_opening,
                           historical['title'], historical['body']])
            self.issue.update(title=old_title, body=(old_opening + HISTORY + historical['body'][:suffix.start()]
                              + CLOSING + title_token(historical['title']) + f':{seal} -->' + suffix[0]))
            self.assertIsNotNone(owner.reassessment_context(self.work, self.number))
            self.use(self.render())
            self.assertIsNotNone(owner.reassessment_context(self.work, self.number))
            recovered = dict(original_issue(self.issue), closed_at=closed_at)
            self.assertEqual(owner.closed_reassessment_token(recovered, baseline), fingerprint)
            reply = self.api.add_comment(self.number, 'Approve')
            payload = dict(issue=self.number, head=self.work.head, evidence=question['id'],
                           comment=reply['id'], hash=body_hash(reply['body']), intent={'action': 'maps-link'})
            self.assertEqual(owner.authorize(self.work, payload)[2], question['proposal'])
            pending = self.render()
            self.assertEqual(pending['label'], 'Investigating')
            self.use(pending)
            self.assertEqual(self.render(), pending)
            self.assertEqual(TRAILER.search(self.issue['body'])[0], suffix[0])
            self.assertIsNotNone(owner.reassessment_context(self.work, self.number))
            # A fresh presentation checksum cannot authorize a changed historical byte.
            self.api.comments[0]['body'] = self.api.comments[0]['body'].replace('Audit evidence', 'Altered evidence')
            self.assertIsNone(self.render())
            self.assertIsNone(owner.reassessment_context(self.work, self.number))
