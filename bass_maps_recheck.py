"""Filesystem handoff between the existing credential-free audit and issue consumer."""

from collections import defaultdict
from datetime import timedelta
import re

from build_place_review_queue import digest, signatures
from hermes_google_review import parse_utc
from hermes_google_runner import atomic_json


REQUESTS = 'maps-recheck-requests.json'
ON_DEMAND = 'maps-recheck-on-demand.json'
LIMIT = 10
MAX_QUEUE = 2_000
TOKEN = re.compile(r'[a-f0-9]{64}')
MAX_ON_DEMAND_RUN = timedelta(hours=1)


def outcome_file(state, token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError('invalid_recheck_token')
    return state / f'maps-recheck-result-{token}.json'


def target(check, venue, binding):
    if (type(check) is not dict or set(check) != {'issue', 'issue_id', 'generation', 'attempt', 'due', 'token'}
            or any(type(check[key]) is not int or check[key] < 1 for key in ('issue', 'issue_id', 'attempt'))
            or not TOKEN.fullmatch(check['generation'])
            or check['token'] != digest([venue, binding, *(check[key] for key in
                                                          ('issue', 'issue_id', 'generation', 'attempt', 'due'))])):
        raise ValueError('invalid_recheck_request')
    parse_utc(check['due'])
    return dict(check, venue=venue, binding=binding)


def read_requests(state, read_json):
    path = state / REQUESTS
    if path.is_symlink():
        raise ValueError('linked_recheck_requests')
    if not path.exists():
        return []
    requests = read_json(path)
    if type(requests) is not list or len(requests) > MAX_QUEUE:
        raise ValueError('invalid_recheck_queue')
    checked = []
    for request in requests:
        venue, binding = request['venue'], request['binding']
        checked.append(target({key: value for key, value in request.items() if key not in ('venue', 'binding')},
                              venue, binding))
    return checked


def bindings(bundle):
    return {row['venue_id']: signatures(row, bundle['locations'][row['venue_id']])['binding_signature']
            for row in bundle['rows']}


def demand_runs(state, read_json):
    path = state / ON_DEMAND
    if path.is_symlink():
        raise ValueError('linked_on_demand_rechecks')
    runs = read_json(path) if path.exists() else {}
    if type(runs) is not dict or any(run['digest'] != key or not valid_token_set(run['tokens'], key)
                                    for key, run in runs.items()):
        raise ValueError('invalid_on_demand_runs')
    return runs


def claimed_tokens(runs):
    return {token for run in runs.values() for token in run['tokens']}


def has_outcome(state, token):
    path = outcome_file(state, token)
    return path.is_symlink() or path.exists()


def due_requests(state, bundle, now, read_json):
    live = bindings(bundle)
    claimed = claimed_tokens(demand_runs(state, read_json))
    pending = [request for request in read_requests(state, read_json)
               if parse_utc(request['due']) <= now and live.get(request['venue']) == request['binding']
               and request['token'] not in claimed and not has_outcome(state, request['token'])]
    selected, seen = [], set()
    for request in sorted(pending, key=lambda x: (parse_utc(x['due']), x['issue'])):
        if request['venue'] not in seen:
            selected.append(request)
            seen.add(request['venue'])
        if len(selected) == LIMIT:
            break
    return selected


def on_demand_queue(state, read_json):
    requests = read_requests(state, read_json)
    if (not 1 <= len(requests) <= LIMIT or any(
            len({request[key] for request in requests}) != len(requests)
            for key in ('venue', 'issue', 'issue_id', 'token'))):
        raise ValueError('invalid_on_demand_queue')
    tokens = sorted(request['token'] for request in requests)
    return digest(tokens), tokens, requests


def on_demand_start(grant, token, due, finished):
    if type(grant) is not dict or set(grant) != {'digest', 'tokens', 'issued_at', 'started_at'}:
        raise ValueError('invalid_on_demand_grant')
    tokens = grant['tokens']
    if not valid_token_set(tokens, grant['digest']) or token not in tokens:
        raise ValueError('invalid_on_demand_binding')
    issued, started = (parse_utc(grant[key]) for key in ('issued_at', 'started_at'))
    if not issued <= started <= finished <= issued + MAX_ON_DEMAND_RUN or finished >= due:
        raise ValueError('invalid_on_demand_dates')
    return started


def valid_token_set(tokens, expected):
    return (type(tokens) is list and 1 <= len(tokens) <= LIMIT
            and all(isinstance(item, str) and TOKEN.fullmatch(item) for item in tokens)
            and sorted(set(tokens)) == tokens and digest(tokens) == expected)


def retain_results(state, requested, additions, output, finished):
    by_venue = defaultdict(list)
    for row in additions:
        by_venue[row['venue_id']].append(row)
    for request in requested:
        rows = by_venue[request['venue']]
        path = outcome_file(state, request['token'])
        if not path.exists():
            atomic_json(path, dict(request=request, rows=rows, finished=finished,
                                   audit=output['audit_id'], browser=output['browser_execution_id'],
                                   source=output['source_commit'], release=output['release_id']))
