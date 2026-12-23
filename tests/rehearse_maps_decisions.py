"""Run the single-case notice route against a complete in-memory REST inventory."""

import argparse
from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re

from bass_maps_assessment import visitor_approval
from bass_maps_case_intake import case_identity, issue_comment, issue_number
from bass_maps_followthrough import read_journal
from bass_maps_owner import comparison_recovery, context, place_from_panel, reconcile, reconciliation_token, review
from bass_pin_review import DUPLICATE, PAIR_LEGACY_OPENING, PAIR_PREVIOUS_OPENING, PAIR_QUESTION
from directory_release import read_json
from tests.rehearse_maps_inventory import load_fixture, public_snapshot
from venue_inbox_maps import present
from venue_owner_evidence import Evidence
from venue_owner_intent import REPOSITORY, bot
from venue_owner_maps import MapsHold, NamedPlace
from venue_owner_workflow import Workflow
from venue_review_cases import BOT


ROOT = Path(__file__).resolve().parents[1]


class Inventory:
    owner = REPOSITORY.split('/')[0]

    def __init__(self, issues, comments, target):
        self.issues = {issue['number']: deepcopy(issue) for issue in issues}
        self.comments = {int(number): deepcopy(thread) for number, thread in comments.items()}
        self.target = target
        self.writes = []
        self.edited = set()
        self.next_id = 1 + max((item['id'] for thread in self.comments.values() for item in thread), default=0)

    def head(self):
        return 'a' * 40

    def url(self, number):
        return f'https://github.com/{REPOSITORY}/issues/{number}'

    def unedited(self, comment):
        return comment['created_at'] == comment['updated_at'] and comment['id'] not in self.edited

    def pages(self, endpoint='', query=''):
        if endpoint == '/comments':
            return deepcopy([item for thread in self.comments.values() for item in thread])
        if match := re.fullmatch(r'/(\d+)/comments', endpoint):
            return deepcopy(self.comments[int(match[1])])
        if not endpoint:
            state = query.partition('state=')[2].partition('&')[0]
            return deepcopy([issue for issue in self.issues.values() if state in ('', 'all', issue['state'])])
        raise AssertionError('Unexpected pagination route')

    def add_comment(self, number, body, user, app=None):
        stamp = max([datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                     *(item['created_at'] for item in self.comments[number])])
        key = self.next_id
        self.next_id += 1
        item = dict(id=key, node_id=f'fixture-{key}', body=body, user=user, created_at=stamp, updated_at=stamp,
                    performed_via_github_app=app, html_url=f'{self.url(number)}#issuecomment-{key}',
                    issue_url=f'https://api.github.com/repos/{REPOSITORY}/issues/{number}')
        self.comments[number].append(item)
        self.issues[number]['comments'] = len(self.comments[number])
        return deepcopy(item)

    def request(self, method, endpoint, payload=None):
        if method == 'GET' and (match := re.fullmatch(r'/comments/(\d+)', endpoint)):
            return deepcopy(next(item for thread in self.comments.values() for item in thread
                                 if item['id'] == int(match[1])))
        if method == 'GET' and (match := re.fullmatch(r'/(\d+)', endpoint)):
            return deepcopy(self.issues[int(match[1])])
        if method == 'POST' and endpoint == f'/{self.target}/comments':
            self.writes.append('comment')
            return self.add_comment(self.target, payload['body'], BOT)
        if method == 'PATCH' and endpoint == f'/{self.target}' and set(payload) == {'body'}:
            issue = self.issues[self.target]
            opening, separator, suffix = issue['body'].partition('\n\n')
            questions = [item for item in self.comments[self.target] if bot(item.get('user'))
                         and issue_comment(item) == self.target and item['created_at'] == item['updated_at']
                         and any(issue_id == str(issue['id']) for issue_id, _ in PAIR_QUESTION.findall(item['body']))]
            if (not bot(issue.get('user')) or issue['state'] != 'open' or issue.get('locked') is not False
                    or not DUPLICATE.search(suffix) or not separator or len(questions) != 1
                    or opening not in (PAIR_LEGACY_OPENING, PAIR_PREVIOUS_OPENING)):
                raise AssertionError('Only an exact duplicate presentation may be updated')
            url = f'{self.url(self.target)}#issuecomment-{questions[0]["id"]}'
            expected = (f'These listings may describe the same venue. See the [owner question](<{url}>) and the latest '
                        f'decision below. Both listings remain published.\n\n{suffix}')
            if payload['body'] != expected:
                raise AssertionError('Duplicate presentation edit changed the question link or evidence')
            self.writes.append('pair-body')
            issue['body'] = payload['body']
            return deepcopy(issue)
        if method == 'PATCH' and endpoint == f'/{self.target}' and set(payload) <= {'state', 'state_reason', 'labels'}:
            self.writes.append('issue')
            issue = self.issues[self.target]
            if 'labels' in payload:
                issue['labels'] = [{'name': label} for label in payload['labels']]
            if payload.get('state') == 'closed' and payload.get('state_reason') == 'completed':
                issue.update(state='closed', state_reason='completed', closed_by=BOT)
            elif 'state' in payload:
                raise AssertionError('Unexpected state change')
            return deepcopy(issue)
        raise AssertionError('Unexpected REST mutation or read')


def unavailable(*_args, **_kwargs):
    raise MapsHold('google-primary-technical-offline-observation-unavailable')


def forbidden(*_args, **_kwargs):
    raise AssertionError('External access or publication is forbidden')


def workflow(api, bundle, registry, sent):
    work = Workflow.__new__(Workflow)
    work.api, work.root, work.head = api, ROOT, api.head()
    work.bundle, work.registry = deepcopy((bundle, registry))
    work.public = lambda: True  # Fixture assumption. This is no public readback.
    work.visitor = work.directions_visitor = unavailable
    work.send = lambda message: sent.append(deepcopy(message)) or 'accepted'
    return work


def identity(issue, comments):
    keys, valid, anchored, _ = case_identity(issue, comments)
    return dict(number=issue['number'], id=issue['id'], named_bindings=sorted(keys), valid=valid,
                anchored=bool(anchored), pair=DUPLICATE.findall(issue['body']))


def rehearse(issues, comments, number, bundle, registry, day, *, simulate_comparison=False, census_only=False):
    sent = []
    api = Inventory(issues, comments, number)
    work = workflow(api, bundle, registry, sent)
    evidence = Evidence(opener=forbidden, primary=unavailable)
    issue, thread = api.issues[number], api.comments[number]
    before = identity(issue, thread)
    original_body = issue['body']
    original_thread = deepcopy(thread)
    visitor_reads = []
    if simulate_comparison:
        found = context(work, number)
        mode = comparison_recovery(found) if found else None
        if not mode:
            raise ValueError(f'Issue #{number} has no eligible comparison to simulate')
        report = found[1]['google_primary']
        place = place_from_panel(report['panels'][0] if mode == 'pin' else report['problems'][0]['observation'])

        def primary(row, _location, _entry, _registry, cid):
            if row != found[3] or cid not in (None, place.cid):
                raise AssertionError('Unexpected browser evidence request')
            return place

        def visitor(row, location, approval, _site):
            if (row != found[3] or location != found[4]
                    or approval != visitor_approval(place, allow_country_suffix=True)):
                raise AssertionError('Unexpected visitor verification request')
            visitor_reads.append(approval)

        work.visitor = visitor
        evidence.primary = primary

    def run():
        try:
            return review(work, number, evidence, forbidden, day, allow_mail=True, notice_only=True)
        except (KeyError, ValueError, LookupError, RuntimeError, TypeError) as error:
            return f'held:{type(error).__name__}'

    result = 'census-only' if census_only else run()
    counts = len(api.writes), len(sent)
    repeat = 'census-only' if census_only else run()
    repaired = 'pair-body' in api.writes
    labels = [label['name'] for label in issue.get('labels', [])]
    question = sent[0]['body'] if sent else None
    unresolved = inbox_label = None
    if len(before['named_bindings']) == 1:
        venue, kind = before['named_bindings'][0]
        if kind == 'named-listing':
            try:
                state = read_journal(issue, thread, venue) if before['valid'] else None
            except (KeyError, ValueError, TypeError):
                state = None
            if state:
                from bass_maps_followthrough import SETTLED

                unresolved = [field for field, value in state['fields'].items() if value not in SETTLED]
                if state.get('question') and not question:
                    question = state['question']['text']
                inbox = present(issue, thread, work.bundle, work.registry)
                if inbox and issue['state'] == 'open':
                    inbox_label = inbox['label']
    elif before['pair'] and issue['state'] == 'open':
        unresolved = ['duplicate identity']
    return dict(before=before, after=identity(issue, thread), state=issue['state'], labels=labels, inbox_label=inbox_label,
                unresolved_fields=unresolved, action=result, subject=sent[0]['subject'] if sent else None,
                question=question, repeat=repeat, repeat_writes=len(api.writes) - counts[0],
                repeat_emails=len(sent) - counts[1], original_body_unchanged=issue['body'] == original_body,
                original_comments_unchanged=thread[:len(original_thread)] == original_thread,
                duplicate_presentation_repaired=repaired,
                duplicate_evidence_unchanged=(issue['body'].partition('\n\n')[2] ==
                                              original_body.partition('\n\n')[2]) if repaired else None,
                release_unchanged=(work.bundle, work.registry) == (bundle, registry),
                simulated_visitor_reads=len(visitor_reads),
                verification=('Captured evidence and simulated browser, visitor, Pages, GitHub and email.'
                              if simulate_comparison else 'Recorded evidence only. No external effects.'))


def rehearse_formatting(issues, comments, number, bundle, registry, place):
    api = Inventory(issues, comments, number)
    work = workflow(api, bundle, registry, [])
    work.send = forbidden
    visitor_reads = []

    def visitor(row, location, approval, site, *, ordinary_directions):
        if not ordinary_directions:
            raise AssertionError('Expected the ordinary visitor directions check')
        visitor_reads.append((row['venue_id'], location, approval, site))

    work.visitor = visitor
    evidence = Evidence(opener=forbidden, primary=lambda *_: place)
    found = context(work, number)
    report = dict(issue=number, token=None, result='reconciliation-held',
                  verification='Recorded panel and simulated visitor, Pages and GitHub readback only.')
    if not found or ((found[1].get('question') or {}).get('proposal') or {}).get('action') != 'maps-directions':
        return report
    token = reconciliation_token(found)
    report['result'] = reconcile(work, number, token, evidence=evidence)
    report['simulated_visitor_reads'] = len(visitor_reads)
    report['writes'] = list(api.writes)
    if report['result'] == 'closed':
        report['repeat'] = reconcile(work, number, token, evidence=evidence)
        if (len(visitor_reads) != 1 or api.writes != ['comment', 'issue'] or report['repeat'] != 'already-reconciled'
                or api.comments[number][:-1] != found[2]
                or any(api.issues[number][field] != found[0][field] for field in ('title', 'body'))):
            raise AssertionError('Unexpected retirement or replay footprint')
        report['token'] = token
    elif api.writes:
        raise AssertionError('A held retirement wrote to the simulated inventory')
    if (work.bundle, work.registry) != (bundle, registry):
        raise AssertionError('Retirement changed the simulated release')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path, required=True)
    parser.add_argument('--comments', type=Path, required=True)
    parser.add_argument('--issue', type=int)
    parser.add_argument('--simulate-comparison', type=int, action='append', default=[], metavar='ISSUE',
                        help='Simulate fresh evidence for this original. Other issues are census-only.')
    parser.add_argument('--formatting-panel', type=Path,
                        help='Rehearse token-guarded retirement using a recorded NamedPlace JSON object')
    args = parser.parse_args()
    if args.formatting_panel and args.issue is None:
        parser.error('Formatting retirement requires exactly one --issue')
    if args.formatting_panel and args.simulate_comparison:
        parser.error('Select either formatting retirement or comparison simulation.')
    issues, comments = load_fixture(args.issues, args.comments)
    if any(not issue_number(issue) or issue.get('comments') != len(comments[str(issue['number'])]) for issue in issues):
        parser.error('Provide complete REST issue and comment records for every issue.')
    numbers = [issue['number'] for issue in issues]
    if args.issue is not None:
        if args.issue not in numbers:
            parser.error('The selected issue must be present in the inventory.')
        numbers = [args.issue]
    targets = set(args.simulate_comparison)
    if not targets <= set(numbers):
        parser.error('Each simulated comparison must be in the selected inventory.')
    before = public_snapshot()
    bundle = read_json(ROOT / 'directory-release.json')
    registry = read_json(ROOT / 'venue-registry.json')
    if args.formatting_panel:
        place = NamedPlace(**read_json(args.formatting_panel))
        report = rehearse_formatting(issues, comments, args.issue, bundle, registry, place)
    else:
        day = date.today()
        report = [rehearse(issues, comments, number, bundle, registry, day,
                           simulate_comparison=number in targets, census_only=bool(targets and number not in targets))
                  for number in sorted(numbers)]
    print(json.dumps(report, indent=2))
    if public_snapshot() != before:
        raise AssertionError('Release files changed during rehearsal')


if __name__ == '__main__':
    main()
