"""Replay a sanitized V4 audit payload against disposable state and fake GitHub."""

import argparse
from collections import Counter
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from bass_maps_cases import (AMBIGUOUS, RECEIPT_VERSION, REPO, WORKFLOW, case_key, digest, encode, load_strict,
                             parse_utc, project_live, validate_payload)
from hermes_bass_maps_cases import RUN_NAME, consume, inspect, verify_receipt
from tests.accept_bass_maps_cases import offline_checkout
from tests.test_bass_maps_cases import ACTOR, ROOT, MemoryIssues, run


class OfflineActions:
    def __init__(self, public, now, *, compare=None):
        self.public = public
        self.now = now
        self.api = MemoryIssues(public[0]['source_commit'], compare=compare)
        self.payloads, self.receipts = [], {}

    def dispatch(self, payload, correlation):
        number = 100 + len(self.payloads)
        self.payloads.append(validate_payload(payload))
        receipt = run(self.api, payload, self.public, now=self.now)
        self.receipts[number] = dict(receipt, v=RECEIPT_VERSION, run_id=number, correlation=correlation,
                                     audit=payload['audit'], browser=payload['browser'], part=payload['part'],
                                     payload_sha256=digest(payload))
        return number

    def run(self, number):
        receipt = self.receipts[number]
        return dict(id=number, path=f'.github/workflows/{WORKFLOW}', head_branch='main',
                    event='workflow_dispatch', run_attempt=1, repository={'full_name': REPO}, actor=ACTOR,
                    display_title=RUN_NAME + receipt['correlation'], status='completed',
                    conclusion='success' if receipt['state'] == 'complete' else 'failure')

    def artifact(self, number):
        return self.receipts[number]


def rehearsal(payload, public, compare):
    validate_payload(payload)
    if 'recheck' in payload or payload['parts'] != 1:
        raise ValueError('Supply a single-part, ordinary V4 payload')
    now = parse_utc(payload['finished'])
    remote = OfflineActions(public, now, compare=compare)
    expected = [row for row in payload['cases'] if row[3] != AMBIGUOUS]
    with TemporaryDirectory(prefix='maps-admission-rehearsal-') as temporary:
        state = Path(temporary)

        def exercise(audit, browser, finished):
            dispatches, writes = len(remote.payloads), len(remote.api.writes)
            remote.now = parse_utc(finished)
            current = dict(mode='scheduled_audit', audit_id=audit, browser_execution_id=browser,
                           source_commit=payload['source'], release_id=payload['release'])
            status = dict(source_execution_finished_at=finished)
            lookup = lambda *args, **kwargs: (current, status, payload['cases'])
            options = dict(now=remote.now, lookup=lookup, discrepancies_only=True)
            consume(state, state, lambda: remote, **options)
            result = consume(state, state, lambda: remote, **options)
            if result['state'] != 'complete':
                raise ValueError('Simulated intake did not complete')
            sent = remote.payloads[dispatches:]
            accepted, dispositions = Counter(), Counter()
            for record in result['receipts']:
                saved = load_strict((state / record['path']).read_bytes())
                attempt = saved['attempts'][-1]
                receipt = verify_receipt(attempt['receipt'], saved['payload'], attempt['run_id'], attempt['correlation'])
                for item in receipt['cases']:
                    accepted[item['kind']] += 1
                    dispositions[item['disposition']] += 1
            if (sent and [row for batch in sent for row in batch['cases']] != expected
                    or accepted != Counter(case_key(row)[1] for row in expected)):
                raise ValueError('Simulated intake did not match admitted cases')
            return dict(dispatches=len(sent), accepted_cases_by_type=dict(accepted), dispositions=dict(dispositions),
                        simulated_issue_writes=len(remote.api.writes) - writes,
                        ignored=result['audit_only']['count'], targeted_requests=len(result['targeted_checks']))

        first = exercise(payload['audit'], payload['browser'], payload['finished'])
        replay = exercise(payload['audit'], payload['browser'], payload['finished'])
        next_audit = exercise(digest([payload['audit'], 'next'])[:32], digest([payload['browser'], 'next'])[:32],
                              (now + timedelta(days=1)).isoformat())
        if (first['dispatches'] != 1 or replay['dispatches'] or replay['simulated_issue_writes']
                or next_audit['dispatches'] != 1 or next_audit['simulated_issue_writes']):
            raise ValueError('Unexpected simulated writes on initial, repeated or next audit')
    return dict(input_cases=len(payload['cases']), output_cases=len(expected), ignored=len(payload['cases']) - len(expected),
                initial=first, same_audit_replay=replay, next_audit=next_audit, live_writes=0, mail=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--payload', type=Path, help='Sanitized, single-part ordinary V4 payload JSON')
    source.add_argument('--inspect', type=Path, help='Read-only projection of a local audit snapshot')
    parser.add_argument('--checkout', type=Path, default=ROOT, help='Trusted local release checkout')
    parser.add_argument('--git', required=True, type=Path, help='Local Git executable, used only to read objects')
    parser.add_argument('--as-of', type=parse_utc, help='Inspection time for a retained snapshot')
    args = parser.parse_args()
    public, compare = offline_checkout(args.checkout, args.git)
    if args.inspect:
        inspect(args.inspect, lookup=partial(project_live, now=args.as_of, lookup=lambda: public))
    else:
        if args.as_of is not None:
            parser.error('--as-of applies only to --inspect')
        print(encode(rehearsal(load_strict(args.payload.read_bytes()), public, compare)))


if __name__ == '__main__':
    main()
