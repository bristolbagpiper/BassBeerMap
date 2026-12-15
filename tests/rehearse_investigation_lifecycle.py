"""Read-only scheduling rehearsal from exported GitHub issues and comments."""

import argparse
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from bass_maps_followthrough import journal_states
from bass_maps_lifecycle import OUTCOMES, advance
from bass_maps_owner import MAX_CASES, bound_context, candidates, investigation, publisher_batch, publisher_order
from bass_pin_review import PinCases, duplicate_leads
from bass_pin_review_run import empty_progress, select, with_link_followups
from tests.rehearse_maps_inventory import ROOT, OfflineInventoryApi, load_fixture


class ReadOnlyInventory(OfflineInventoryApi):
    def __init__(self, issues, comments, *, rest_preview):
        super().__init__(issues, comments)
        self.rest_preview = rest_preview

    def request(self, method, endpoint, payload=None):
        if method != 'GET':
            raise AssertionError('Inventory access is read-only')
        return super().request(method, endpoint, payload)

    def unedited(self, comment):
        return (super().unedited(comment)
                and (self.rest_preview or 'lastEditedAt' in comment and comment['lastEditedAt'] is None))


def unchanged_outcome(state, record):
    if record:
        return record['outcome']
    if state.get('question'):
        return (state.get('google_revalidation') or {}).get('problem', {}).get('kind')
    return (state.get('google_primary') or {}).get('outcome', '').removeprefix('google_primary_')


def clock_model(cases, workflow, start, progress, cohorts, days, *, allow_mail):
    """Project clocks and capacity only. No observations, state transitions or replies are produced."""
    held, named, pairs = cohorts
    named, pairs = dict(named), dict(pairs)
    scopes, outcomes = {}, {}
    for number, (venue, cohort, record) in named.items():
        if cohort not in ('due', 'not-due', 'exhausted'):
            continue
        issue, comments = cases.issues[number], cases.comments[number]
        states = journal_states(issue, comments, venue)
        found = (issue, states[-1], comments, cases.rows[venue], cases.bundle['locations'][venue],
                 cases.registry['venues'][venue])
        scopes[number], _ = investigation(found, question=bool(states[-1].get('question')))
        outcomes[number] = unchanged_outcome(states[-1], record)
    static = duplicate_leads(cases.bundle, cases.registry, {})
    for number, (pair, cohort, record) in pairs.items():
        if cohort in ('due', 'not-due', 'exhausted'):
            scopes[number] = cases.pair_scope(pair, static.get(pair, set()))
            outcomes[number] = record['outcome'] if record else 'duplicate'

    publisher = {}
    for number, venue in candidates(workflow.api).items():
        try:
            found = bound_context(workflow, number, venue)
            if found and not (found[1].get('pin_review') or found[1].get('question')):
                scope, record = investigation(found)
                outcome = unchanged_outcome(found[1], record)
                if outcome in OUTCOMES:
                    publisher[number] = (scope, record, outcome)
        except (ValueError, LookupError, TypeError):
            continue

    projected = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        for group in (named, pairs):
            for number, (members, cohort, record) in group.items():
                if number in scopes:
                    group[number] = (members, cases.cohort(record, day), record)
        selected, _ = select(cases.bundle, progress, 'daily', '', day, investigations=(held, named, pairs))
        pins, duplicates = {}, {}
        for group, output in ((named, pins), (pairs, duplicates)):
            for number, (members, cohort, record) in group.items():
                venues = members if isinstance(members, tuple) else (members,)
                if cohort != 'due' or not set(venues) <= set(selected) or outcomes[number] not in OUTCOMES:
                    continue
                retry = advance(record, scopes[number], day, outcomes[number])
                assert advance(retry, scopes[number], day, outcomes[number]) == retry
                output[number] = retry['attempts']
                group[number] = (members, cases.cohort(retry, day), retry)

        _, publisher_cohorts = publisher_batch(workflow, day, allow_mail=allow_mail)
        for number, (_, record, _) in publisher.items():
            if publisher_cohorts.get(number) in ('assessment', 'technical', 'investigation-exhausted',
                                                 'investigation-not-due'):
                cohort = cases.cohort(record, day)
                if cohort != 'due':
                    publisher_cohorts[number] = 'investigation-' + cohort
        batch = publisher_order(publisher_cohorts, day)[:MAX_CASES]
        assessments = {}
        for number in batch:
            if number in publisher and publisher_cohorts[number] in ('assessment', 'technical'):
                scope, record, outcome = publisher[number]
                retry = advance(record, scope, day, outcome)
                assert advance(retry, scope, day, outcome) == retry
                assessments[number] = retry['attempts']
                publisher[number] = (scope, retry, outcome)
        projected.append(dict(day=day.isoformat(), publisher_order=batch, assessment_clocks=assessments,
                              pin_clocks=pins, pair_clocks=duplicates))
    return dict(days=projected,
                pin_attempts={number: (record or {}).get('attempts', 0) for number, (_, _, record) in named.items()},
                pair_attempts={number: (record or {}).get('attempts', 0) for number, (_, _, record) in pairs.items()},
                publisher_attempts={number: (record or {}).get('attempts', 0)
                                    for number, (_, record, _) in publisher.items()})


def report(issues, comments, day, days, *, allow_mail=True):
    api = ReadOnlyInventory(issues, comments, rest_preview=True)
    bundle, registry = (json.loads((ROOT / name).read_bytes()) for name in ('directory-release.json', 'venue-registry.json'))
    workflow = SimpleNamespace(api=api, head=api.head(), bundle=bundle, registry=registry)
    identity = dict(source_commit=workflow.head, release_id=bundle['release_id'])
    cases = PinCases(workflow, identity, write=False, allow_mail=False)
    held, named, pairs = cases.investigations(day)
    pdf = sha256((ROOT / 'latest-bass-directory.pdf').read_bytes()).hexdigest()
    lost = empty_progress(pdf)
    processed = dict(lost, priority=sorted(venue for venue, location in bundle['locations'].items()
                                           if location.get('new_or_returning') is True))
    cold, cold_rotated = select(bundle, lost, 'daily', '', day, investigations=(held, named, pairs))
    selected, rotated = select(bundle, processed, 'daily', '', day, investigations=(held, named, pairs))
    order, publisher = publisher_batch(workflow, day, allow_mail=allow_mail)
    strict = SimpleNamespace(api=ReadOnlyInventory(issues, comments, rest_preview=False), head=workflow.head,
                             bundle=bundle, registry=registry)
    verified_order, verified = publisher_batch(strict, day, allow_mail=allow_mail)

    def summarize(group):
        return {number: dict(venues=members, cohort=cohort, attempts=(record or {}).get('attempts', 0),
                             last_day=(record or {}).get('day')) for number, (members, cohort, record) in group.items()}

    return dict(day=day.isoformat(), publisher_order=order, publisher_next=order[:MAX_CASES], publisher_cohorts=publisher,
                publisher_with_edit_attestation=verified_order[:MAX_CASES],
                reply_proofs_needed=sorted(number for number in verified if verified[number] != publisher[number]),
                pin_cohorts=summarize(named), pair_cohorts=summarize(pairs), rotation_exclusions=sorted(held),
                same_pdf_next=with_link_followups(cases, selected), same_pdf_rotation=rotated,
                cache_loss_next=with_link_followups(cases, cold), cache_loss_rotation=cold_rotated,
                projection=clock_model(cases, workflow, day, processed, (held, named, pairs), days,
                                       allow_mail=allow_mail),
                notes=['Publisher order assumes production GraphQL confirms REST-original replies. '
                       'The attested batch requires captured lastEditedAt metadata.',
                       'The projection advances clocks conditionally on work being reached and remaining unresolved '
                       'with the same outcome. Other cohorts and source data are fixed.'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path, required=True)
    parser.add_argument('--comments', type=Path, required=True)
    parser.add_argument('--day', type=date.fromisoformat, required=True)
    parser.add_argument('--days', type=int, default=14, choices=range(1, 32), metavar='1..31')
    parser.add_argument('--no-mail', action='store_true', help='Use the publisher order with question email disabled')
    args = parser.parse_args()
    result = report(*load_fixture(args.issues, args.comments), args.day, args.days, allow_mail=not args.no_mail)
    print(json.dumps(result, sort_keys=True, indent=2))
