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
from bass_maps_cases import payloads, project, signatures
from bass_maps_followthrough import initial_state, journal_comment, read_journal
from directory_release import distance_metres
from tests.test_bass_maps_cases import NOW, build_projection, public_at, run
from tests.test_bass_maps_owner import ADDRESS, OwnerApi
from tests.test_venue_inbox import OWNER, VENUE, anchor, comment, issue
from venue_inbox import make_plan, rehearse
from venue_inbox_maps import (AUDIT_END, CLOSING, HISTORY, MARKDOWN_LINK, TRAILER, action_view, original_issue,
                             present, title_token)
from venue_owner_intent import body_hash, digest, receipt_key
from venue_owner_maps import NamedPlace
from venue_owner_workflow import Workflow
from venue_review_cases import BOT


class RetainedDirectionsInboxTests(unittest.TestCase):
    def setUp(self):
        self.issue = issue()
        trailer = f'<!-- bass-maps-audit-browser:{"a" * 32} release:{"b" * 64} -->'
        self.issue['body'] = self.issue['body'].replace('\n\n', f'\n\n{AUDIT_END}\n\n{trailer}\n\n', 1)
        self.comments = [anchor(self.issue)]
        self.row = dict(venue_id=VENUE, pub_name='Example Inn', place_name='Example Town', postcode='AB1 2CD')
        self.location = dict(lat=51.5, lng=-0.1, precision='venue',
                             directions_address=dict(street='12 Example Road', postcode=self.row['postcode']))
        self.entry = {'listing': {key: value for key, value in self.row.items() if key != 'venue_id'}}
        self.bundle = {'rows': [self.row], 'locations': {VENUE: self.location}}
        self.registry = {'venues': {VENUE: self.entry}}

    def add(self, body, author=BOT):
        item = comment(self.issue['number'], body, author=author, comment_id=1000 + len(self.comments))
        self.comments.append(item)
        self.issue['comments'] = len(self.comments)
        return item

    def journal(self, state, **changes):
        updated = dict(state, **changes)
        if len(self.comments) > 1:
            updated['revision'] += 1
        text = journal_comment(updated)
        if question := changes.get('question'):
            text += f'\n\n{question["text"]}\n\n<!-- bass-maps-owner-question:{question["id"]} -->'
        self.add(text)
        return updated

    def found(self, state):
        return self.issue, state, self.comments, self.row, self.location, self.entry

    def start(self):
        binding = signatures(self.row, self.location)['binding_signature']
        return self.journal(initial_state(self.issue, [VENUE, binding, None, 0, []], self.row,
                                          self.location, self.entry, None))

    def retain(self, *, next_pin=False, reply_body='keep existing', decision_changes=None):
        panel = NamedPlace('1234', self.row['pub_name'], '14 Example Road, AB1 2CD', 51.50012, -0.1)
        if not next_pin:
            self.location['google_listing'] = {'maps_url': panel.link}
        found = self.found(self.start())
        details = panel_details(panel)
        address = dict(details, named_place=digest(visitor_approval(panel)))
        report = owner.primary_report(found, [details], [], 'google_primary_conflict' if next_pin else 'owner_question',
                                      ['The checked panel shows a different directions street.'])
        report['at'] = NOW.isoformat()
        question = owner.make_question(found, 'postal_directions', address=address,
                                       observation={'panel': details, 'at': report['at']} if next_pin else None)
        fields = dict(found[1]['fields'], postal_directions='checked_directions_change', maps_name='primary_agrees',
                      maps_link='no_verified_public_link' if next_pin else 'candidate_matches_saved_cid',
                      maps_point='awaiting_exact_marker_comparison')
        asked = self.journal(found[1], question=question, status='owner_question', fields=fields, google_primary=report)
        previous = present(self.issue, self.comments, self.bundle, self.registry)
        self.issue.update(title=previous['title'], body=previous['body'])
        reply = self.add(reply_body, OWNER)
        decision = dict(action='retained', field='postal_directions', owner=receipt_key(self.issue, reply),
                        url=reply['html_url'])
        decision.update(decision_changes or {})
        fields = dict(fields, postal_directions='owner_retained')
        settled = self.journal(asked, question=None, status='publisher_review', fields=fields,
                               last_owner_disposition=decision, exact_visitor=None, investigation=None)
        if next_pin:
            fields = dict(fields)
            question = owner.panel_question(self.found(settled), details, report['at'], fields)
            self.journal(settled, question=question, status='owner_question', fields=fields)
        return panel, reply, settled

    def plan(self):
        args = self.bundle, self.registry, (present,)
        threads = {str(self.issue['number']): self.comments}
        changes, held, _ = make_plan([self.issue], threads, *args)
        self.assertEqual(held, [])
        rehearse([self.issue], threads, changes, held, *args, None, report=False)
        return changes[0]

    def test_new_pin_question_keeps_the_marker_and_original_reply_instruction(self):
        panel, _, _ = self.retain(next_pin=True)
        original = original_issue(self.issue)
        comments = copy.deepcopy(self.comments)
        change = self.plan()
        self.assertEqual(change.label, 'Action required')
        self.assertTrue(change.fields['title'].endswith('is the saved pin in the right place?'))
        opening = change.fields['body'].split(HISTORY)[0]
        self.assertTrue(opening.startswith('**Directions kept.** 12 Example Road, AB1 2CD.'))
        self.assertIn(f'Marker `{panel.lat}, {panel.lng}`', opening)
        self.assertIn(f'({distance_metres(self.location, panel.point):.2f} m from the saved pin)', opening)
        self.assertEqual(opening.count('Reply **keep existing** or describe what needs correcting on this issue.'), 1)
        self.assertNotIn('Is the saved pin in the right spot', opening)
        self.assertEqual(original_issue(dict(self.issue, **change.fields)), original)
        self.assertEqual(self.comments, comments)
        self.issue.update(change.fields)
        self.add('The saved pin is correct.', OWNER)
        pending = present(self.issue, self.comments, self.bundle, self.registry)
        self.assertEqual(pending['label'], 'Investigating')
        self.assertIn('processing is pending', pending['body'].split(HISTORY)[0])

    def test_remaining_checks_need_no_owner_reply(self):
        _, _, settled = self.retain()
        change = self.plan()
        self.assertEqual(change.label, 'Investigating')
        self.assertTrue(change.fields['title'].endswith('check the Maps link and saved pin'))
        opening = change.fields['body'].split(HISTORY)[0]
        self.assertTrue(opening.startswith('**Directions kept.** 12 Example Road, AB1 2CD.'))
        self.assertIn('**No reply needed.**', opening)
        self.assertIn('verify the Maps link and compare the exact Google marker', opening)
        self.assertNotIn('different directions street', opening)
        self.assertNotIn('You can reply', opening)
        scope, _ = owner.investigation(self.found(settled))
        self.journal(settled, google_primary=dict(settled['google_primary'], outcome='google_primary_conflict',
                                                  reasons=['The checked listings disagree about the saved pin.']),
                     investigation=dict(scope=scope, day=NOW.date().isoformat(), attempts=1, outcome='conflict'))
        blocked = present(self.issue, self.comments, self.bundle, self.registry)
        self.assertEqual(blocked['label'], 'Blocked')
        self.assertIn('checked listings disagree', blocked['body'].split(HISTORY)[0])
        self.assertIn('eligible from', blocked['body'].split(HISTORY)[0])

    def test_attribution_requires_original_reply_current_scope_and_matching_disposition(self):
        for case in ('edited', 'changed body', 'changed address', 'wrong user', 'wrong scope',
                     'wrong receipt', 'wrong URL'):
            with self.subTest(case=case):
                self.setUp()
                decision_changes = {'wrong receipt': {'owner': 'a' * 64}, 'wrong URL': {'url': 'unbound'}}.get(case)
                _, reply, _ = self.retain(reply_body='approve' if case == 'wrong scope' else 'keep existing',
                                          decision_changes=decision_changes)
                if case == 'edited':
                    reply['updated_at'] = '2026-01-02T00:00:00Z'
                if case == 'changed body':
                    reply['body'] = 'keep existing.'
                if case == 'changed address':
                    self.location['directions_address']['street'] = '16 Example Road'
                if case == 'wrong user':
                    reply['user'] = dict(OWNER, id=OWNER['id'] + 1)
                opening = present(self.issue, self.comments, self.bundle, self.registry)['body'].split(HISTORY)[0]
                self.assertNotIn('Directions kept', opening)
                self.assertNotIn('verify the Maps link and compare the exact Google marker', opening)

    def test_observed_postal_heading_describes_the_known_difference(self):
        found = self.found(self.start())
        for street, code, expected in (
                ('14 Example Rd', 'AB1 2CD', 'change 12 to 14 Example Rd?'),
                ('12 Other Road', 'AB1 2CD', 'change directions to 12 Other Road?'),
                ('12 Example Rd', 'AB1 3EF', 'which postcode should visitors use?'),
                ('', 'AB1 3EF', 'which directions address should visitors use?')):
            with self.subTest(street=street, code=code):
                panel = panel_details(NamedPlace('1234', self.row['pub_name'], f'{street or "Example Town"}, {code}',
                                                 51.5, -0.1))
                address = panel if street else None
                question = owner.make_question(found, 'postal_directions', address=address,
                                               observation={'panel': panel, 'at': NOW.isoformat()})
                self.assertEqual(action_view(found, question)[1], expected)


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
