"""Filesystem handoff between the existing credential-free audit and issue consumer."""

from collections import defaultdict
import re

from build_place_review_queue import digest, signatures
from hermes_google_review import parse_utc
from hermes_google_runner import atomic_json


REQUESTS = 'maps-recheck-requests.json'
LIMIT = 10
MAX_QUEUE = 2_000
TOKEN = re.compile(r'[a-f0-9]{64}')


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


def due_requests(state, bundle, now, read_json):
    path = state / REQUESTS
    if path.is_symlink():
        raise ValueError('linked_recheck_requests')
    if not path.exists():
        return []
    requests = read_json(path)
    if type(requests) is not list or len(requests) > MAX_QUEUE:
        raise ValueError('invalid_recheck_queue')
    live = {row['venue_id']: signatures(row, bundle['locations'][row['venue_id']])['binding_signature']
            for row in bundle['rows']}
    pending = []
    for request in requests:
        venue, binding = request['venue'], request['binding']
        checked = target({key: value for key, value in request.items() if key not in ('venue', 'binding')},
                         venue, binding)
        if (parse_utc(checked['due']) <= now and live.get(venue) == binding
                and not outcome_file(state, checked['token']).exists()):
            pending.append(checked)
    selected, seen = [], set()
    for request in sorted(pending, key=lambda x: (parse_utc(x['due']), x['issue'])):
        if request['venue'] not in seen:
            selected.append(request)
            seen.add(request['venue'])
        if len(selected) == LIMIT:
            break
    return selected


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
