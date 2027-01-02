"""Bind individual owner cases to material evidence in a verified release."""
import hashlib
import html
import json
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from directory_release import REDIRECTS, RELEASE_FILES, listing_fields, read_json, read_rows, validate_release
from location_review import (PDF_DUPLICATE_PREFIX, PDF_IDENTITY_PREFIX, PDF_POSTCODE_PREFIX, duplicate_review_item,
                             format_pdf_duplicate_review, format_pdf_identity_review, notification_items,
                             pending_pdf_duplicates)
from owner_location_review import listing_snapshot


VENUE_ID = r'v-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SHA = r'[0-9a-f]{40}'
DIGEST = r'[0-9a-f]{64}'
MARKER = re.compile(rf'^<!-- bass-venue-review:(coordinate|pdf-postcode|pdf-identity|pdf-duplicate):({VENUE_ID}) -->$', re.M)
WRITABLE_VENUE_KINDS = ('coordinate', 'pdf-postcode')
BINDING = re.compile(rf'^<!-- bass-venue-evidence:v1:({SHA}):({DIGEST}) -->$', re.M)
MANAGED_END = '\n<!-- bass-venue-review-managed-end -->'
BOT = {'login': 'github-actions[bot]', 'id': 41898282, 'type': 'Bot'}
LEGACY_ISSUE = 5
# Refresh timestamps and discovery counters carry no new venue evidence.
VOLATILE = {'checked_at', 'last_checked', 'first_seen', 'records_returned', 'reported_total', 'history'}


def material(value):
    if isinstance(value, dict):
        return {key: material(item) for key, item in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        return sorted((material(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def owner_user(user, owner, owner_id):
    return user.get('login') == owner and user.get('type') == 'User' and user.get('id') == owner_id


def trusted_issue(issue, owner, owner_id):
    user = issue.get('user') or {}
    return (type(issue.get('number')) is int and issue['number'] > 0 and issue['number'] != LEGACY_ISSUE
            and 'pull_request' not in issue
            and (owner_user(user, owner, owner_id) or all(user.get(k) == v for k, v in BOT.items())))


def safe_text(value):
    value = ' '.join(str(value or '').split())
    return html.escape(value).replace('@', '&#64;').replace('[', '&#91;').replace(']', '&#93;')


def source_link(value):
    parts = urlsplit(value or '')
    if (parts.scheme == 'https' and parts.hostname and parts.username is None
            and re.fullmatch(r'https://[^\s<>\\]+', value)):
        return f'<{value}>'
    return ''


def case_marker(case):
    return f"<!-- bass-venue-review:{case['kind']}:{case['venue_id']} -->"


def load_cases(root):
    """Use only actionable release records and real stable venue identities."""
    root = Path(root)
    report = read_json(root / 'location-review.json')
    state = read_json(root / 'venue-registry.json')
    registry = state['venues']
    reviewed_survivors = {review['survivor'] for review in state.get(REDIRECTS, {}).values()}
    rows = {row['venue_id']: row for row in read_rows(root / 'pubs.csv')}
    released = read_json(root / 'directory-release.json')['locations']
    ledger = read_json(root / 'coordinate-verification.json')['records']
    duplicates = pending_pdf_duplicates(state)
    cases = {}
    for key, item in notification_items(report).items():
        if key.startswith('venue:'):
            identifier = key.removeprefix('venue:')
            record = report['records'][identifier]
            if record.get('review_category') in ('source_warning', 'confirmed'):
                continue
            coordinate_reason = any(not reason.startswith(('Trading status needs review:', 'Google trading'))
                                    and 'unavailable' not in reason.casefold()
                                    for reason in record.get('reasons', []))
            if record.get('review_category') == 'trading_check' and not (record.get('unverified') or coordinate_reason):
                continue
            kind = 'coordinate'
        elif key.startswith(PDF_POSTCODE_PREFIX):
            identifier = item['venue_id']
            record = {}
            kind = 'pdf-postcode'
        elif key.startswith(PDF_DUPLICATE_PREFIX):
            venue_key = item['venue_key']
            if venue_key not in duplicates or duplicate_review_item(venue_key, duplicates[venue_key]) != (key, item):
                raise ValueError('PDF duplicate case does not match the registry evidence')
            if item['disposition'] == 'withheld':
                continue
            binding = state['pdf_duplicates'][venue_key]
            identifier = binding['venue_id']
            companions = binding.get('also_retained_venue_ids', [])
            if (venue_key not in registry[identifier]['aliases']
                    or any(not re.fullmatch(VENUE_ID, venue) or venue not in rows or venue not in released
                           for venue in [identifier, *companions])
                    or listing_fields(rows[identifier]) != item['published']):
                raise ValueError('PDF duplicate case does not identify the retained published listing')
            kind = 'pdf-duplicate'
            point = {field: released[identifier].get(field) for field in ('lat', 'lng', 'precision')}
            case = dict(kind=kind, venue_id=identifier, point=point, listing=item['published'],
                        item_key=key, detail=item, digest=digest([item, point, companions]))
            if (kind, identifier) in cases:
                raise ValueError('Multiple actionable evidence sets claim one venue case')
            cases[kind, identifier] = case
            continue
        elif key.startswith(PDF_IDENTITY_PREFIX):
            candidates = item['candidates']
            pairs = item.get('reviewed_pairs', {})
            if not pairs.keys() <= reviewed_survivors or not pairs.keys() <= candidates.keys():
                raise ValueError('PDF identity case does not identify a reviewed pair')
            if not candidates or any(not re.fullmatch(VENUE_ID, identifier) or identifier not in registry
                                     or candidate['listing'] != listing_fields(registry[identifier]['listing'])
                                     or candidate['published'] != (identifier in rows and identifier in released)
                                     for identifier, candidate in candidates.items()):
                raise ValueError('PDF identity case does not identify the held registry venues')
            identifier = min(pairs or candidates)
            kind = 'pdf-identity'
            evidence = item
            if not pairs:
                def without_sighting(row):
                    return {field: value for field, value in row.items() if field != 'last'}

                evidence = dict(item, observations={source: list(map(without_sighting, observations))
                                                     for source, observations in item['observations'].items()},
                                candidates={venue: dict(candidate, listing=without_sighting(candidate['listing']))
                                            for venue, candidate in candidates.items()})
            case = dict(kind=kind, venue_id=identifier, point=released.get(identifier, {}),
                        listing=candidates[identifier]['listing'], item_key=key, detail=item,
                        digest=digest(material(evidence)))
            if (kind, identifier) in cases:
                raise ValueError('Multiple actionable evidence sets claim one venue case')
            cases[kind, identifier] = case
            continue
        else:
            continue
        if not re.fullmatch(VENUE_ID, identifier) or identifier not in rows or identifier not in registry or identifier not in released:
            raise ValueError('Venue case does not identify a currently published listing')
        row, entry = rows[identifier], registry[identifier]
        if kind == 'pdf-postcode' and item['published_postcode'] != row['postcode']:
            raise ValueError('Held PDF postcode disagrees with the published venue')
        point = {k: released[identifier].get(k) for k in ('lat', 'lng', 'precision')}
        pin = entry.get('verified_pin') or {}
        saved = {k: pin[k] for k in ('lat', 'lng') if k in pin}
        case = dict(kind=kind, venue_id=identifier, listing=listing_snapshot(row), point=point,
                    saved=saved, item_key=key, detail=item, record=record, entry=entry,
                    can_place=ledger[entry['current_key']]['display_precision'] != 'venue')
        evidence = dict(kind=kind, listing=case['listing'], current_key=entry['current_key'], display=point,
                        pin=pin, can_place=case['can_place'])
        if kind == 'coordinate':
            evidence.update({k: record.get(k) for k in ('reasons', 'review_category', 'reference',
                             'google_conflict', 'manual_review_request', 'research', 'source_checks')})
            evidence['verification_attempt'] = entry.get('verification_attempt')
        else:
            evidence['hold'] = {k: item[k] for k in ('published_postcode', 'reference_postcode',
                                                     'reference_source_url', 'source_url', 'venue_key')}
            evidence['hold']['observation'] = listing_snapshot(item['observation'])
        case['digest'] = digest(material(evidence))
        if (kind, identifier) in cases:
            raise ValueError('Multiple actionable evidence sets claim one venue case')
        cases[kind, identifier] = case
    return report, cases


def head_commit():
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()


def verified_cases(commit, *, opener=urllib.request.urlopen):
    """Check the public directory files before accepting venue evidence."""
    from request_pages_release import PagesReleaseError, verify_directory_at

    if not re.fullmatch(SHA, commit):
        raise ValueError('Use a full Git revision for venue cases')
    try:
        verify_directory_at(commit, opener=opener)
    except PagesReleaseError as error:
        raise ValueError(f'Venue case evidence requires the current verified Pages release. {error}') from error
    return cases_at_revision(commit)


def cases_at_revision(commit):
    """Validate evidence from a revision already bound to Pages readback."""
    from request_pages_release import _git_bytes

    if not re.fullmatch(SHA, commit):
        raise ValueError('Use a full Git revision for venue cases')
    with tempfile.TemporaryDirectory(prefix='bass-venue-cases-') as directory:
        root = Path(directory)
        for name in (*RELEASE_FILES, 'venue-coordinate-overrides.json', 'trading-notices.json'):
            (root / name).write_bytes(_git_bytes(commit, name))
        errors = validate_release(root, allow_expired=True)
        if errors:
            raise ValueError('Venue case evidence failed release validation: ' + '; '.join(errors))
        return load_cases(root)


class VenueIssues:
    """GitHub issues and comments for the trusted repository."""

    def __init__(self, repository, token, owner, owner_id, opener=urllib.request.urlopen):
        if (not re.fullmatch(r'[\w.-]+/[\w.-]+', repository or '') or not token
                or owner != repository.split('/')[0] or not str(owner_id).isdecimal() or int(owner_id) < 1):
            raise ValueError('Verified repository-owner context is required for venue cases')
        self.repository, self.owner, self.owner_id = repository, owner, int(owner_id)
        self.token, self.opener = token, opener

    @classmethod
    def from_env(cls, environ, opener=urllib.request.urlopen):
        return cls(environ['GITHUB_REPOSITORY'], environ['GH_TOKEN'], environ['GITHUB_REPOSITORY_OWNER'],
                   environ['GITHUB_REPOSITORY_OWNER_ID'], opener)

    def request(self, method, endpoint, payload=None):
        url = f'https://api.github.com/repos/{self.repository}/issues{endpoint}'
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=body, method=method, headers={
            'Authorization': f'Bearer {self.token}', 'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json'})
        with self.opener(req, timeout=25) as resp:
            return json.load(resp)

    def pages(self, endpoint='', query=''):
        for page in range(1, 1001):
            batch = self.request('GET', f'{endpoint}?{query}per_page=100&page={page}')
            yield from batch
            if len(batch) < 100:
                return
        raise RuntimeError('GitHub venue case pagination exceeded its bound')

    def index(self):
        issues = {}
        for issue in self.pages(query='state=all&'):
            if not trusted_issue(issue, self.owner, self.owner_id):
                continue
            markers = MARKER.findall(issue.get('body') or '')
            if len(markers) > 1:
                raise ValueError(f"Trusted venue issue #{issue['number']} contains multiple markers")
            if markers:
                issues.setdefault(markers[0], []).append(issue)
        return issues

    def url(self, number):
        return f'https://github.com/{self.repository}/issues/{number}'


def case_token(case, revision):
    return digest([case['kind'], case['venue_id'], revision, case['digest']])


def _coordinate_instructions(case, token):
    listing, record = case['listing'], case['record']
    lines = ['Compare the mapped point with the named premises and its full address.']
    for reason in record.get('reasons', []):
        lines.append('- ' + safe_text(reason))
    sources = record.get('source_checks', {})
    for name, check in sorted(sources.items()):
        if url := source_link(check.get('url')):
            lines.append(f"- {safe_text(name.upper())} ({safe_text(check.get('status'))}) {url}")
    for entry in (record.get('manual_review_request') or {}, record.get('reference') or {}):
        if url := source_link(entry.get('source_url')):
            lines.append(f'- Comparison evidence {url}')
        if entry.get('listed') and entry.get('reference'):
            lines.append(f"- Directory postcode {safe_text(entry['listed'])}, reference {safe_text(entry['reference'])}.")
    if conflict := record.get('google_conflict'):
        lines.append(f"- {safe_text(conflict.get('detail'))} {safe_text(conflict.get('address'))} "
                     f"{source_link(conflict.get('maps_url'))} {source_link(conflict.get('pin_url'))}")
    for proposal in record.get('research', {}).get('proposals', []):
        url = source_link(proposal['url'])
        lines.append(f"- CAMRA candidate {safe_text(proposal.get('name'))}, {safe_text(proposal.get('address'))}, "
                     f"{safe_text(proposal.get('postcode'))}. {url}")
        if case['can_place'] and url and re.fullmatch(r'https://camra\.org\.uk/pubs/[a-z0-9-]+', proposal['url']):
            lines.append(f"  After checking the named address and map, use `/verify-location {token} {proposal['url']}`.")
    if sources.get('fsa', {}).get('url') and not (record.get('research') or {}).get('proposals'):
        lines += ['Use the FSA record to identify the premises and compare its full address with the named place on Maps. '
                  'Check the entrance or serving building against that address. Use the named-place approval below '
                  'if it supplies a matching full postcode and exact marker.']
    if case['can_place']:
        lines += ['', 'A named CAMRA page is checked against the venue and area before it can change the pin. '
                  'A postcode disagreement remains an address question.',
                  f'`/verify-location {token} https://camra.org.uk/pubs/<venue>`',
                  'For an exact named Google Maps marker with its full address, provide the marker coordinates '
                  'and the name and address shown by that listing.',
                  f'`/verify-location {token} google <lat> <lng> <Google Maps place URL> "<name>" "<full address>"`']
    if case['saved']:
        lat, lng = case['saved']['lat'], case['saved']['lng']
        lines += ['', 'After checking that the saved point identifies the actual building or entrance, '
                  'confirm it with a matching CAMRA reference already recorded in the venue evidence.',
                  f'`/verify-location {token} retain {lat} {lng} <recorded CAMRA URL>`']
        for evidence in (case['entry'].get('verified_pin') or {}).get('evidence', []):
            if evidence.get('source') == 'camra' and (url := source_link(evidence.get('url'))):
                lines.append(f'- Saved coordinate evidence {url}')
    if not case['can_place']:
        lines += ['', 'A move of an already verified pin requires the repository owner to review the new premises '
                  'evidence and stage a complete release under the maintained location audit process. '
                  'Record the old and proposed point and two independent named address sources on this case.']
    return lines


def _case_body(case, revision, api, original=''):
    from urllib.parse import quote

    token = case_token(case, revision)
    listing, point = case['listing'], case['point']
    title = f"{listing['pub_name']} · {listing['place_name']}"
    lines = [case_marker(case), f"<!-- bass-venue-evidence:v1:{revision}:{case['digest']} -->", '',
             f"## {safe_text(title)}", '']
    evidence = f"Evidence checked against [release `{revision[:12]}`](https://github.com/{api.repository}/tree/{revision})."
    if case['kind'] in ('pdf-identity', 'pdf-duplicate'):
        lines += [evidence, '']
        if case['kind'] == 'pdf-duplicate':
            lines += [f"Retained venue ID `{case['venue_id']}`."]
            if point.get('lat') is not None and point.get('lng') is not None:
                lat, lng = point['lat'], point['lng']
                lines += [f"Published point [{lat}, {lng}](https://www.google.com/maps/search/?api=1&query={lat},{lng})."]
            lines += ['', 'Record the evidence and directory decision on this issue. Check the published outcome before closing it.', '']
            review = format_pdf_duplicate_review(case['detail'])
        else:
            review = format_pdf_identity_review(case['detail'])
        lines.extend(safe_text(line) for line in review.splitlines())
        lines += ['', f'[Read the source PDF](https://github.com/{api.repository}/blob/{revision}/latest-bass-directory.pdf)']
    else:
        lines += [f"Venue ID `{case['venue_id']}` · Published postcode {safe_text(listing['postcode'])}", evidence]
        if point.get('lat') is not None and point.get('lng') is not None:
            lat, lng = point['lat'], point['lng']
            lines += [f"Published point [{lat}, {lng}](https://www.google.com/maps/search/?api=1&query={lat},{lng}) "
                      f"({safe_text(point.get('precision') or 'see the release')})."]
        lines.extend(['[Find the named venue on Maps](https://www.google.com/maps/search/?api=1&query='
                      + quote(f"{listing['pub_name']} {listing['place_name']} {listing['postcode']}") + ')', ''])
        if case['kind'] == 'coordinate':
            lines.extend(_coordinate_instructions(case, token))
        else:
            from venue_postcode_review import postcode_instructions
            lines.extend(postcode_instructions(case, api.owner, token, api.repository))
        lines += ['', f"`{api.owner}` can record an inconclusive check here and keep the case open.",
                  f'`/review-venue {token} hold <reason or evidence still needed>`', '',
                  'Keep the published pin while the evidence is unresolved. Close this case after checking the outcome '
                  'against the published release and recording what was verified here.']
    body = '\n'.join(lines) + MANAGED_END + original
    if len(body) > 64000:
        raise ValueError('Venue case exceeds the GitHub issue body limit')
    return body


def sync_cases(api, cases, commit):
    """Adopt exact owner seeds, refresh changed evidence and preserve closed history."""
    index = api.index() if cases else {}
    routes = {}
    for identity, case in sorted(cases.items()):
        matches = index.get(identity, [])
        opened = [issue for issue in matches if issue['state'] == 'open']
        if len(opened) > 1:
            raise ValueError(f'Multiple open trusted venue tickets for {identity[0]} {identity[1]}')
        issue = opened[0] if opened else None
        if not issue:
            # A closed case with the same evidence is a historical disposition.
            # New evidence may create a successor without modifying that history.
            same = [prior for prior in matches if not (prior_bindings := BINDING.findall(prior.get('body') or ''))
                    or any(evidence == case['digest'] for _, evidence in prior_bindings)]
            if same:
                routes[case['item_key']] = api.url(max(prior['number'] for prior in same))
                continue
        current = (issue.get('body') or '') if issue else ''
        bindings = BINDING.findall(current)
        if len(bindings) > 1 or (bindings and MANAGED_END not in current):
            raise ValueError('Malformed managed venue ticket')
        if bindings and bindings[0][1] == case['digest']:
            routes[case['item_key']] = api.url(issue['number'])
            continue
        original = current.partition(MANAGED_END)[2] if bindings else ''
        if current and not bindings:
            seed = MARKER.sub('', current, count=1).strip()
            if seed:
                original = '\n\n<details>\n<summary>Original owner case (history)</summary>\n\n' + seed + '\n\n</details>'
        body = _case_body(case, commit, api, original)
        if issue:
            number = issue['number']
            saved = api.request('PATCH', f'/{number}', {'body': body})
        else:
            row = case['listing']
            label = {'coordinate': 'Check mapped venue', 'pdf-postcode': 'Verify held PDF postcode',
                     'pdf-identity': 'Verify held PDF observations',
                     'pdf-duplicate': 'Resolve conflicting PDF rows'}[case['kind']]
            saved = api.request('POST', '', {'title': f"{label}: {row['pub_name']} · {row['place_name']}", 'body': body})
            number = saved.get('number')
        if not trusted_issue(saved, api.owner, api.owner_id) or saved['number'] != number or saved.get('body') != body or saved.get('state') != 'open':
            raise RuntimeError('GitHub did not persist the expected venue case')
        routes[case['item_key']] = api.url(number)
    return routes


def bind_response(api, event, cases):
    """Authenticate the live issue and immutable owner comment before interpreting it."""
    issue, comment = event.get('issue', {}), event.get('comment', {})
    number, comment_id = issue.get('number'), comment.get('id')
    if (event.get('action') != 'created' or event.get('repository', {}).get('full_name') != api.repository
            or not trusted_issue(issue, api.owner, api.owner_id)
            or not owner_user(comment.get('user') or {}, api.owner, api.owner_id)
            or type(comment_id) is not int or comment_id < 1):
        raise ValueError('Only the repository owner can respond on a trusted dedicated venue case')
    live = api.request('GET', f'/{number}')
    body = live.get('body') or ''
    markers = MARKER.findall(body)
    if (not trusted_issue(live, api.owner, api.owner_id) or live['number'] != number or live.get('state') != 'open'
            or len(markers) != 1 or MARKER.findall(issue.get('body') or '') != markers or markers[0] not in cases):
        raise ValueError('This ticket is not an open case for a currently actionable venue')
    siblings = api.index().get(markers[0], [])
    if [item['number'] for item in siblings if item.get('state') == 'open'] != [number]:
        raise ValueError('This ticket is not the unique open case for this venue and review kind')
    live_comment = api.request('GET', f'/comments/{comment_id}')
    url = f'{api.url(number)}#issuecomment-{comment_id}'
    if (not owner_user(live_comment.get('user') or {}, api.owner, api.owner_id)
            or live_comment.get('id') != comment_id or live_comment.get('html_url') != url
            or comment.get('html_url') != url or live_comment.get('body') != comment.get('body')
            or not live_comment.get('created_at') or live_comment.get('created_at') != live_comment.get('updated_at')):
        raise ValueError('The original owner comment could not be verified on this ticket')
    case = cases[markers[0]]
    if case['kind'] not in WRITABLE_VENUE_KINDS:
        if case['kind'] == 'pdf-duplicate':
            raise ValueError('Record the evidence on the duplicate case and follow its checked input instructions')
        raise ValueError('This case asks for verification and a corrected source edition')
    bindings = BINDING.findall(body)
    event_body = issue.get('body') or ''
    if (len(bindings) != 1 or bindings != BINDING.findall(event_body)
            or MANAGED_END not in body or bindings[0][1] != case['digest']):
        raise ValueError('The venue evidence changed. Wait for the case refresh and submit a fresh decision')
    command = re.fullmatch(rf'(/verify-location|/review-venue) ({DIGEST}) ([^\r\n]+)', comment['body'].strip())
    if not command or command[2] != case_token(case, bindings[0][0]):
        raise ValueError('The decision must use the current evidence code from this ticket')
    return case, command[1], command[3]


def acknowledge(api, number, comment_id, message, result='recorded'):
    marker = f'<!-- bass-venue-response:{comment_id}:{result} -->'
    if any(marker in (comment.get('body') or '').splitlines() and
           all((comment.get('user') or {}).get(k) == v for k, v in BOT.items())
           for comment in api.pages(f'/{number}/comments')):
        return
    api.request('POST', f'/{number}/comments', {'body': f'{message}\n\n{marker}'})
