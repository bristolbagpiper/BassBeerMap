"""Inject fictional owner replies into a saved complete issue inventory, in memory."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from bass_maps_case_intake import API_ISSUES
from bass_maps_followthrough import read_journal
from bass_maps_owner import context, review
from bass_pin_review import DUPLICATE
from directory_release import read_json
from tests.rehearse_maps_inventory import OfflineInventoryApi, ROOT, load_fixture, public_snapshot
from venue_owner_intent import OWNER_ID
from venue_owner_workflow import Workflow, replay_maps


class ReplyApi(OfflineInventoryApi):
    def __init__(self, issues, comments, number):
        super().__init__(issues, comments)
        self.target = number
        self.edited = set()
        self.clock = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.commit = 'f17c7100' * 5

    def head(self):
        return self.commit

    def unedited(self, comment):
        return super().unedited(comment) and comment['id'] not in self.edited

    def tick(self):
        self.clock += timedelta(seconds=1)
        self.stamp = self.clock.strftime('%Y-%m-%dT%H:%M:%SZ')
        return self.stamp

    def inject(self, body):
        number = self.target
        comment_id = max((item['id'] for group in self.comments.values() for item in group), default=0) + 1
        at = self.tick()
        comment = dict(id=comment_id, node_id=f'fictional_{comment_id}', body=body, created_at=at, updated_at=at,
                       user=dict(id=OWNER_ID, login=self.owner, type='User'), performed_via_github_app=None,
                       author_association='OWNER', issue_url=f'{API_ISSUES}/{number}',
                       html_url=f'{self.url(number)}#issuecomment-{comment_id}')
        self.comments[number].append(comment)
        self.issues[number]['comments'] = len(self.comments[number])
        return {'issue': deepcopy(self.issues[number]), 'comment': deepcopy(comment)}

    def request(self, method, endpoint, payload=None):
        if method == 'POST':
            self.tick()
        response = super().request(method, endpoint, payload)
        if method == 'POST':
            self.issues[self.target]['comments'] = len(self.comments[self.target])
        return response


def forbidden(*args, **kwargs):
    raise AssertionError('An external operation was attempted in an offline rehearsal')


def fixture_workflow(api, bundle, registry):
    workflow = Workflow.__new__(Workflow)
    workflow.api, workflow.head, workflow.root = api, api.head(), ROOT
    workflow.bundle, workflow.registry = deepcopy((bundle, registry))
    workflow.public = lambda: True  # Exact public assets are simulated, not fetched.
    workflow.send = workflow.visitor = workflow.directions_visitor = workflow.effect_on_main = forbidden
    workflow.pages_retry = None
    return workflow


def rehearse(issues, comments, number):
    before = public_snapshot()
    bundle = read_json(ROOT / 'directory-release.json')
    registry = read_json(ROOT / 'venue-registry.json')
    pair = '<!-- bass-pin-duplicate:v1:' in next(issue['body'] for issue in issues if issue['number'] == number)
    replies = [('These are duplicates', 'duplicate-proposed'), ('Ignore this discrepancy', 'closed')] if pair else [
        ('Everything is correct', 'closed'), ('The pin is correct', None), ('Ignore this discrepancy', 'closed'),
        ('Use this address instead', 'clarification-recorded')]
    results = []
    for body, expected in replies:
        api = ReplyApi(issues, comments, number)
        workflow = fixture_workflow(api, bundle, registry)
        event = api.inject(body)
        before_case = context(workflow, number) if not pair else None
        result = review(workflow, number, None, forbidden, api.clock.date(), event=event)
        writes = deepcopy(api.mutations)
        replay = replay_maps(workflow, number, event['comment']['id'], None, forbidden, api.clock.date())
        if api.mutations != writes or (workflow.bundle, workflow.registry) != (bundle, registry):
            raise AssertionError('Unexpected replay or listing mutation')
        if expected and result != expected or not expected and result not in ('closed', 'publisher_review', 'owner_question'):
            raise AssertionError(f'The selected original case held the fictional reply ({result})')
        confirmation = None
        if result == 'duplicate-proposed':
            first, _ = DUPLICATE.search(api.issues[number]['body']).groups()
            choice = api.inject(f'Keep listing {first} as the survivor')
            confirmation = review(workflow, number, None, forbidden, api.clock.date(), event=choice)
            if (confirmation != 'duplicate-confirmed' or api.issues[number]['state'] != 'open'
                    or (workflow.bundle, workflow.registry) != (bundle, registry)):
                raise AssertionError('The fictional pair choice did not stay within the original issue')
        retained = None
        if before_case:
            state = before_case[1]
            after = read_journal(api.issues[number], api.comments[number], state['venue'])
            decision = (after or {}).get('last_owner_disposition') or {}
            retained = dict(pin=before_case[4].get('lat') is not None,
                            directions=bool(before_case[4].get('directions_address')),
                            link=bool(before_case[4].get('google_listing')),
                            field=decision.get('field'),
                            remaining=((after or {}).get('direct_decision') or {}).get('remaining'),
                            original_status=state['status'])
        results.append(dict(scenario=body, result=result, replay=replay, confirmation=confirmation,
                            in_memory_writes=len(api.mutations),
                            retained=retained, both_listings_preserved=pair))
    if public_snapshot() != before:
        raise AssertionError('Checkout data changed')
    return dict(issue=number, fictional_events=True, public_mutation=False, results=results)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', required=True, type=Path)
    parser.add_argument('--comments', required=True, type=Path)
    parser.add_argument('--issue', required=True, type=int)
    args = parser.parse_args()
    issues, comments = load_fixture(args.issues, args.comments)
    print(json.dumps(rehearse(issues, comments, args.issue), indent=2))
