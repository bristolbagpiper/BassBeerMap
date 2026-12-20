"""One checked publication from an explicit owner dispatch and an original pair decision."""
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

from bass_maps_owner_pin import comment_proof, exact_bot
from bass_pin_review import (DUPLICATE_RECORD, bound_pair, comment_order, direct_intent, issue_comment,
                             issue_number, pair_labels, pair_receipts, verified_original)
from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import (ID, REDIRECTS, RELEASE_FILES, SHA, checked_redirects, evidence_valid,
                               fingerprint, listing_fields, premises_review_valid, read_json,
                               read_rows, references, validate_pdf_listings, validate_release,
                               venue_key, write_json, write_rows)
from ingest_directory import stage_import
from pdf_identity import identity_comparison
from promote_checked_commit import git, promote
from request_pages_release import (DIRECTORY_PATHS, LIVE_URL, VISITOR_CHECKS, _asset_bytes, _check_directory,
                                   publish_and_verify, require_directory)
from venue_owner_intent import OWNER_ID, REPOSITORY, bot, latest_owner, original, receipt_key
from venue_owner_maps import cid_url, listing_cid
from venue_owner_transport import BassGitHub, open_exact
from venue_review_cases import owner_user

OWNER = REPOSITORY.split('/')[0]
PDF = 'latest-bass-directory.pdf'
EXTRAS = ('ingestion-decisions.json', 'postcode-overrides.json', 'trading-notices.json',
          'venue-coordinate-overrides.json', 'audit/closed-review-decisions.json', 'audit/manual-place-checks.csv')
OUTPUTS = tuple(name for name in RELEASE_FILES if name != PDF)
RECEIPT = '<!-- bass-venue-survivor:v1:'
WORKFLOW = '.github/workflows/venue-survivor.yml'
RENDERED_VENUE = '''
    if (typeof pubData === 'undefined' || typeof directoryRelease === 'undefined' || !directoryRelease) return false;
    const [mobile, release, survivor, retired, name, lat, lng, link, street, postcode] = arguments;
    if (isMobileView() !== mobile || directoryRelease.release_id !== release
        || pubData.some(row => row.venue_id === retired)) return false;
    const venues = pubData.filter(row => row.venue_id === survivor);
    if (venues.length !== 1) return false;
    const item = venues[0];
    const marker = item.marker?.getElement();
    const panel = mobile ? document.querySelector('#mobileVenue[open]') : document.querySelector('.leaflet-popup .popup');
    if (!marker?.isConnected || !panel?.getClientRects().length
        || (mobile ? mobileVenueOrigin !== marker : !item.marker.isPopupOpen())) return false;
    const title = panel.querySelector(mobile ? '#mobileVenueTitle' : 'h3');
    const links = panel.querySelectorAll(mobile ? '#mobileVenueActions a' : 'a');
    return title?.textContent === name && panel.querySelector('.directory-postcode')?.textContent === postcode
        && item.marker.getLatLng().equals([lat, lng], 0) && item.premisesPrecision === 'building'
        && item.directionsStreet === street && item.directionsPostcode === postcode
        && Array.from(links).some(anchor => anchor.href === link);
'''


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def dispatch(env, event):
    inputs = event['inputs']
    require(env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and env.get('GITHUB_REPOSITORY') == event['repository']['full_name'] == REPOSITORY
            and env.get('GITHUB_REF') == event.get('ref') == 'refs/heads/main'
            and owner_user(event['sender'], OWNER, OWNER_ID)
            and env.get('GITHUB_ACTOR_ID') == str(OWNER_ID)
            and env.get('GITHUB_ACTOR') == env.get('GITHUB_TRIGGERING_ACTOR') == OWNER
            and env.get('GITHUB_RUN_ATTEMPT') == '1'
            and re.fullmatch(r'[1-9][0-9]*', env.get('GITHUB_RUN_ID', '')),
            'The original protected-main workflow dispatch must come from the repository owner')
    require(set(inputs) == {'expected_head', 'issue', 'comment', 'survivor', 'retired', 'consolidate'}
            and inputs['consolidate'] == 'true'
            and re.fullmatch(SHA, inputs['expected_head'])
            and inputs['expected_head'] == env.get('GITHUB_SHA')
            and all(re.fullmatch(r'[1-9][0-9]{0,18}', inputs[key]) for key in ('issue', 'comment'))
            and all(re.fullmatch(ID, inputs[key]) for key in ('survivor', 'retired'))
            and inputs['survivor'] != inputs['retired'],
            'Select one exact pair and explicitly authorize consolidation at the expected head')
    return inputs['expected_head'], int(inputs['issue']), int(inputs['comment']), inputs['survivor'], inputs['retired']


def check_run(api, env, head):
    run = api.actions_run(env['GITHUB_RUN_ID'])
    require(type(run['id']) is int and run['id'] == int(env['GITHUB_RUN_ID'])
            and type(run['run_attempt']) is int and run['run_attempt'] == 1
            and run['status'] == 'in_progress' and run['event'] == 'workflow_dispatch'
            and run['path'] in (WORKFLOW, WORKFLOW + '@refs/heads/main')
            and run['head_branch'] == 'main' and run['head_sha'] == head
            and run['repository']['full_name'] == run['head_repository']['full_name'] == REPOSITORY
            and all(owner_user(run[user], OWNER, OWNER_ID) for user in ('actor', 'triggering_actor')),
            'GitHub did not confirm this protected owner workflow attempt')


def original_thread(api, bundle, number, reply_id, survivor, retired, settled):
    workflow = SimpleNamespace(api=api, bundle=bundle)
    found = bound_pair(workflow, number, allow_closed=settled)
    require(found, 'No unique, current, bound duplicate case')
    issue, comments, pair, binding = found
    require(pair == tuple(sorted((survivor, retired))) and issue.get('comments') == len(comments)
            and issue.get('locked') is False and api.unedited_issue(issue), 'Duplicate case identity changed')
    managed_labels = {label['name'] for label in issue['labels']} & {
        'Action required', 'Investigating', 'Blocked', 'Approved'}
    require(managed_labels == ({'Blocked'} if issue['state'] == 'open' else set()),
            'The duplicate case is no longer in the expected review state')
    receipts = [item for item in comments if RECEIPT in item['body']]
    require(len(receipts) <= int(settled) and (issue['state'] == 'open' or receipts),
            'The case contains an unexpected publication receipt or closure')
    originals = sorted((item for item in comments if item not in receipts), key=comment_order)
    reply = latest_owner(issue, originals)
    require(reply and reply['id'] == reply_id and direct_intent(reply['body']) ==
            {'action': 'duplicate-survivor', 'venue': survivor}, 'The exact latest owner survivor reply is required')
    chain = pair_receipts(issue, originals)
    require(len(chain) == 2, 'A unique proposal and confirmation are required')
    proposal, proposal_binding, proposal_key, proposed, selected = chain[0]
    confirmation, confirmed_binding, confirm_key, confirmed, chosen = chain[1]
    first = [item for item in originals if latest_owner(issue, [item]) == item
             and receipt_key(issue, item) == proposal_key]
    require(proposal_binding == confirmed_binding == binding and proposed == 'proposed' and selected == 'none'
            and confirmed == 'confirmed' and chosen == survivor and confirm_key == receipt_key(issue, reply)
            and len(first) == 1 and direct_intent(first[0]['body']) == {'action': 'duplicates'}
            and all(item['user']['id'] != OWNER_ID or item in (first[0], reply) for item in originals)
            and comment_order(first[0]) < comment_order(proposal) < comment_order(reply) < comment_order(confirmation)
            and all(comment_order(item) < comment_order(first[0]) for item in originals
                    if bot(item.get('user')) and DUPLICATE_RECORD.search(item['body']))
            and originals[-1] == confirmation
            and all(comment_order(confirmation) < comment_order(item) and confirmation['id'] < item['id']
                    for item in receipts)
            and first[0]['html_url'] in proposal['body'] and reply['html_url'] in confirmation['body'],
            'The original proposal and confirmation no longer agree with the pair or owner replies')
    require(all(verified_original(workflow, issue, item) for item in (first[0], reply)),
            'An original owner reply is edited or inaccessible')
    for item in (*originals, *receipts):
        if item in (first[0], reply):
            continue
        require(original(item) and isinstance(item.get('node_id'), str) and item['node_id']
                and exact_bot(workflow, issue, item),
                'A case bot comment is edited, foreign or inaccessible')
    # Block other open owner decisions involving either ID, including another pair.
    require(not any(issue_number(item) and item['number'] != number and item.get('state') == 'open'
                    and any(identifier in (item.get('body') or '') for identifier in pair)
                    for item in api.pages(query='state=open&')), 'The pair is involved in another open case')
    fields = ('id', 'node_id', 'body', 'created_at', 'html_url')
    authority = dict(issue=number, issue_id=issue['id'], proposal=proposal['id'], reply=reply_id,
                     confirmation=confirmation['id'], binding=binding,
                     originals=fingerprint([[issue['id'], issue['node_id'], issue['body']],
                                            [[item[key] for key in fields] for item in originals]]))
    return issue, comments, pair, receipts, authority


def issue_proof(issue):
    fields = ('id', 'node_id', 'number', 'html_url', 'title', 'body', 'locked',
              'state', 'state_reason', 'closed_at', 'comments')
    return ([issue.get(field) for field in fields], sorted(label['name'] for label in issue['labels']),
            [[(issue.get(role) or {}).get(field) for field in ('id', 'login', 'type')]
             for role in ('user', 'closed_by')])


def thread_proof(found):
    issue, comments, pair, _, authority = found
    return issue_proof(issue), [comment_proof(item) for item in sorted(comments, key=comment_order)], pair, authority


def pair_location(location):
    return {key: (value if key != 'directions_address' else
                  {field: item for field, item in value.items() if field != 'checked_at'})
            for key, value in location.items() if key != 'checked_at'}


def new_record(root, bundle, registry, base, survivor, retired, authority):
    pair = {survivor, retired}
    rows = {row['venue_id']: listing_fields(row) for row in bundle['rows'] if row['venue_id'] in pair}
    keys = {venue_key(row) for row in rows.values()}
    locations = {identifier: bundle['locations'][identifier] for identifier in pair}
    loc = locations[survivor]
    address = loc.get('directions_address', {})
    cid = listing_cid(loc.get('google_listing', {}).get('maps_url'))
    manifest = read_json(root / 'trading-notices.json', {})
    require(set(rows) == pair and len(keys) == 2
            and pair_location(loc) == pair_location(locations[retired])
            and loc['precision'] == 'venue' and loc.get('premises_precision') == 'building'
            and not loc.get('metadata_issue') and cid
            and address.get('street', '').strip() and address.get('postcode') == rows[survivor]['postcode']
            and not references(manifest, pair | keys), 'The two exact public premises or trading state disagree')
    venues = registry['venues']
    buildings = set()
    for identifier in pair:
        entry = venues[identifier]
        pin = entry['verified_pin']
        review = pin['premises_review']
        check = entry.get('independent_location_check', {})
        status = registry['location_review']['records'].get(identifier, {})
        entry_listing = entry['google_listing']
        require(entry_listing.get('maps_url') == cid_url(cid)
                and all(entry_listing.get(field) == rows[identifier][field]
                        for field in ('pub_name', 'place_name', 'postcode'))
                and evidence_valid(pin) and premises_review_valid(rows[identifier], pin)
                and review.get('precision') == 'building' and review.get('building_url')
                and all(pin[field] == loc[field] for field in ('lat', 'lng'))
                and not pin.get('metadata_issue') and not status.get('active') and not status.get('manual_action_required')
                and not check.get('actionable') and not check.get('manual_action_required')
                and not any(entry.get(key) for key in ('trading_status_review', 'acknowledged_trading_review',
                                                       'location_research', 'identity_reviews')),
                'The saved building, pin, business binding or outstanding review does not agree')
        buildings.add(review['building_url'])
    require(len(buildings) == 1, 'The building evidence identifies distinct premises')
    for identifier, entry in venues.items():
        if identifier in pair:
            continue
        pin = entry.get('verified_pin') or {}
        require(listing_cid((entry.get('google_listing') or {}).get('maps_url')) != cid
                and (pin.get('premises_review') or {}).get('building_url') not in buildings
                and (pin.get('lat'), pin.get('lng')) != (loc['lat'], loc['lng'])
                and not any(identity_comparison(row, entry['listing'])[0] for row in rows.values()),
                'A third registry venue collides with the selected premises')
    for name in ('pdf_duplicates', 'pdf_postcode_holds', 'pdf_postcode_corrections', 'pdf_identity_holds'):
        require(not references(registry.get(name, {}), pair | keys), 'An applied PDF decision involves the pair')
    for name in ('ingestion-decisions.json', 'audit/closed-review-decisions.json'):
        require(not references(read_json(root / name, {}), pair | keys), 'A separate decision involves the pair')
    return dict(survivor=survivor, observations=rows, locations=locations, base=base, authority=authority,
                source_sha256=hashlib.sha256((root / PDF).read_bytes()).hexdigest(),
                retired_review=registry['location_review']['records'].get(retired),
                retired_entry=venues[retired],
                retired_record_sha256=fingerprint(venues[retired]))


def copy_inputs(root, destination, *, names=(*RELEASE_FILES, *EXTRAS, 'index.html')):
    for name in names:
        if (root / name).is_file():
            (destination / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, destination / name)


def validate_candidate(root, previous=None):
    registry = read_json(root / 'venue-registry.json')
    old = (read_rows(previous / 'pubs.csv'), read_json(previous / 'venue-registry.json')) if previous else None
    errors = validate_release(root, previous)
    errors += validate_pdf_listings(root / PDF, read_rows(root / 'pubs.csv'), read_json(root / 'directory-meta.json'),
                                    registry=registry, previous=old,
                                    decisions=read_json(previous / 'ingestion-decisions.json', {}) if previous else None)
    require(not errors, '\n'.join(errors))


def stage(root, work, retired, record):
    baseline, target = work / 'input', work / 'release'
    copy_inputs(root, baseline)
    registry = read_json(baseline / 'venue-registry.json')
    redirects = registry.setdefault(REDIRECTS, {})
    require(retired not in redirects and registry['venues'].get(retired) == record['retired_entry'],
            'The original retired venue record is missing or changed')
    redirects[retired] = record
    del registry['venues'][retired]
    checked_redirects(registry)
    write_json(baseline / 'venue-registry.json', registry)
    raw = parse_pdf_rows(PdfReader(str(root / PDF)))
    require(all(sum(listing_fields(row) == observed for row in raw) == 1
                for observed in record['observations'].values()), 'The two original PDF rows must each occur once')
    source = work / 'source.csv'
    write_rows(source, raw)
    report = stage_import(source, baseline, target, check_sources=False, cached_postcodes_only=True)
    require(report['valid'], '\n'.join(report['errors']))
    copy_inputs(baseline, target, names=(*EXTRAS, 'index.html'))
    validate_candidate(target, root)
    before, after = (read_json(path / 'directory-release.json') for path in (root, target))
    expected_locations = {key: value for key, value in before['locations'].items() if key != retired}
    require(after['rows'] == [row for row in before['rows'] if row['venue_id'] != retired]
            and after['locations'] == expected_locations
            and after['venue_id_aliases'] == {**before.get('venue_id_aliases', {}), retired: record['survivor']}
            and all(after.get(key) == before.get(key) for key in ('metadata', 'trading_notices', 'max_evidence_age_days'))
            and (target / PDF).read_bytes() == (root / PDF).read_bytes(),
            'The release changes more than the selected duplicate')
    updated_registry = read_json(target / 'venue-registry.json')
    require({key: value for key, value in updated_registry.items() if key != 'location_review'}
            == {key: value for key, value in registry.items() if key != 'location_review'},
            'Stored venues, PDF decisions or history changed during consolidation')
    before_codes, after_codes = (read_json(path / 'pub-coordinates.json')['coordinates'] for path in (root, target))
    require(after_codes == {code: before_codes[code] for code in {row['postcode'] for row in before['rows']}},
            'Published postcode coordinates changed during consolidation')
    for name in ('location-review.json', 'coordinate-verification.json', 'venue-coordinates.json'):
        before, after = (read_json(path / name) for path in (root, target))
        field = 'venues' if name == 'venue-coordinates.json' else 'records'
        key = retired if name == 'location-review.json' else venue_key(record['observations'][retired])
        require({item: value for item, value in before[field].items() if item != key}
                == {item: value for item, value in after[field].items() if item != key},
                f'Unrelated review or coordinate evidence changed in {name}')
    return target


def receipt_body(number, survivor, retired, reply, commit, authority):
    case = f'https://github.com/{REPOSITORY}/issues/{number}'
    return (f'Published and verified the directory consolidation in [`{commit}`](https://github.com/'
            f'{REPOSITORY}/commit/{commit}). [{survivor}]({LIVE_URL}/?venue={survivor}) is the survivor. '
            f'[{retired}]({LIVE_URL}/?venue={retired}) opens the same venue. '
            f'The PDF and both original observations are retained. [Original owner reply]({case}#issuecomment-{reply}).'
            f'\n\n{RECEIPT}{authority["issue_id"]}:{reply}:{commit}:{authority["originals"]} -->')


def verify_public(root, opener):
    url = LIVE_URL + '/'
    expected = {name: (root / name).read_bytes() for name in DIRECTORY_PATHS}
    require_directory(_check_directory(expected, url, opener))
    home = _asset_bytes(url, opener=opener, exact_url=True)
    missing = [name for name, marker in VISITOR_CHECKS.items() if marker not in home]
    require(not missing, 'Missing homepage visitor markers: ' + ', '.join(missing))


def execute(env, event, runtime, scratch):
    head, number, reply, survivor, retired = dispatch(env, event)
    api = runtime.api
    check_run(api, env, head)
    root = scratch / 'baseline'
    runtime.check_head(head)
    copy_inputs(runtime.root, root)
    validate_candidate(root)
    bundle = read_json(root / 'directory-release.json')
    registry = read_json(root / 'venue-registry.json')
    redirects = checked_redirects(registry)
    record = redirects.get(retired)
    if record:
        require(record['survivor'] == survivor and record['authority']['issue'] == number
                and record['authority']['reply'] == reply, 'The retired ID is bound to a different publication')
        authority_bundle = {'rows': [dict(row, venue_id=identifier)
                                     for identifier, row in record['observations'].items()],
                            'locations': record['locations']}
    else:
        require(not {survivor, retired} & (redirects.keys() | {item['survivor'] for item in redirects.values()}),
                'A selected venue is already bound to another redirect')
        authority_bundle = bundle

    def authenticate(settled):
        return original_thread(api, authority_bundle, number, reply, survivor, retired, settled)

    current = authenticate(bool(record))
    if record:
        require(current[-1] == record['authority'], 'Original decision provenance changed after publication')
        commit = runtime.publication_commit(head, retired, record)
        live_root = root
        live_head = head
    else:
        verify_public(root, runtime.opener)
        record = new_record(root, bundle, registry, head, survivor, retired, current[-1])
        target = stage(root, scratch / 'candidate', retired, record)

        def before_publish():
            runtime.check_remote(head)
            check_run(api, env, head)
            require(thread_proof(authenticate(False)) == thread_proof(current), 'The case changed during validation')
            verify_public(root, runtime.opener)
            refreshed = new_record(root, bundle, registry, head, survivor, retired, current[-1])
            require(refreshed == record, 'The exact reviewed premises changed during validation')
            fresh = stage(root, scratch / 'restaged', retired, refreshed)
            require(all((fresh / name).read_bytes() == (target / name).read_bytes() for name in RELEASE_FILES),
                    'The directory restage was not deterministic')
            runtime.check_candidate(target)
            require(thread_proof(authenticate(False)) == thread_proof(current), 'The case changed during restaging')
            runtime.check_remote(head)

        commit = runtime.promote(head, target, before_publish, env['GITHUB_RUN_ID'] + '-1')
        live_root, live_head = target, commit
        runtime.deploy(commit)

    runtime.check_remote(live_head)
    verify_public(live_root, runtime.opener)
    live_bundle = read_json(live_root / 'directory-release.json')
    require(live_bundle.get('venue_id_aliases', {}).get(retired) == survivor
            and retired not in live_bundle['locations'] and survivor in live_bundle['locations']
            and [listing_fields(row) for row in live_bundle['rows'] if row['venue_id'] == survivor] ==
            [record['observations'][survivor]]
            and pair_location(live_bundle['locations'][survivor]) == pair_location(record['locations'][survivor]),
            'The active public redirect is missing')
    runtime.rendered(survivor, retired, live_bundle)
    verify_public(live_root, runtime.opener)
    runtime.check_remote(live_head)
    check_run(api, env, head)
    found = authenticate(True)
    issue, _, _, receipts, authority = found
    body = receipt_body(number, survivor, retired, reply, commit, record['authority'])
    require(authority == record['authority'] and (not receipts or receipts[0]['body'] == body),
            'The decision or public receipt changed')
    if issue['state'] == 'closed':
        return 'already-completed'
    if not receipts:
        posted = api.request('POST', f'/{number}/comments', {'body': body})
        require(issue_comment(posted) == number and bot(posted.get('user')) and posted['body'] == body,
                'Public receipt write is unconfirmed')
        found = authenticate(True)
        require(found[-1] == authority and len(found[3]) == 1
                and comment_proof(found[3][0]) == comment_proof(posted), 'Public receipt readback is unconfirmed')
    runtime.check_remote(live_head)
    require(thread_proof(authenticate(True)) == thread_proof(found), 'The case changed before completion')
    if found[0]['state'] == 'closed':
        return 'already-completed'
    labels = pair_labels(None, found, None, close=True)
    closed = api.request('PATCH', f'/{number}', {'state': 'closed', 'state_reason': 'completed', 'labels': labels})
    exact = api.request('GET', f'/{number}')
    require(issue_number(closed) == number
            and all(closed[field] == issue[field] for field in ('id', 'node_id', 'body'))
            and issue_proof(exact) == issue_proof(closed) and bot(closed.get('closed_by'))
            and (closed['state'], closed['state_reason']) == ('closed', 'completed')
            and {label['name'] for label in closed['labels']} == set(labels), 'Case completion readback is unconfirmed')
    return 'completed'


class SurvivorGitHub(BassGitHub):
    def actions_run(self, run_id):
        return self.json(f'/actions/runs/{run_id}')

    def unedited_issue(self, issue):
        node = issue.get('node_id') or ''
        if not re.fullmatch(r'[a-zA-Z0-9_+=/-]{1,160}', node):
            return False
        response = self._json('https://api.github.com/graphql', 'POST', {'variables': {'id': node}, 'query':
            'query($id: ID!) { node(id: $id) { ... on Issue { id url body lastEditedAt } } }'})
        current = response.get('data', {}).get('node') or {}
        return (not response.get('errors') and current == {'id': node, 'url': issue['html_url'],
                                                           'body': issue['body'], 'lastEditedAt': None})


class Production:
    opener = staticmethod(open_exact)

    def __init__(self, root, token):
        self.root = root
        self.api = SurvivorGitHub(token)

    def check_remote(self, sha):
        require(self.api.head() == sha, 'Protected main moved')

    def check_head(self, sha):
        self.check_remote(sha)
        require(git('rev-parse', 'HEAD') == sha and not git('status', '--porcelain', '--untracked-files=no'),
                'The clean checkout must be the exact expected main revision')

    def check_candidate(self, target):
        from request_pages_release import _git_bytes

        candidate = git('rev-parse', 'HEAD')
        require(all(_git_bytes(candidate, name) == (target / name).read_bytes() for name in RELEASE_FILES),
                'The validated candidate commit differs from the staged release')

    def promote(self, head, target, before_publish, execution):
        self.check_head(head)
        changed = [name for name in OUTPUTS if (target / name).read_bytes() != (self.root / name).read_bytes()]
        require(changed, 'No scoped directory changes were staged')
        for name in changed:
            shutil.copyfile(target / name, self.root / name)
        git('add', '--', *changed)
        git('-c', 'user.name=github-actions[bot]', '-c',
            'user.email=41898282+github-actions[bot]@users.noreply.github.com',
            'commit', '-m', 'Consolidate the owner-reviewed duplicate directory listing', '--', *changed)
        return promote(REPOSITORY, self.api.token, execution, owner_venue=True, before_publish=before_publish)

    def publication_commit(self, head, retired, record):
        from request_pages_release import _git_bytes

        commits = git('rev-list', '--first-parent', '--reverse', f'{record["base"]}..{head}').splitlines()
        require(commits and git('rev-parse', commits[0] + '^') == record['base'],
                'The original publication is outside the expected main history')
        commit = commits[0]
        paths = set(git('diff', '--name-only', record['base'], commit).splitlines())
        published_registry = json.loads(_git_bytes(commit, 'venue-registry.json'))
        parent_registry = json.loads(_git_bytes(record['base'], 'venue-registry.json'))
        require(paths <= set(OUTPUTS) and {'pubs.csv', 'directory-release.json', 'venue-registry.json'} <= paths
                and checked_redirects(published_registry).get(retired) == record
                and retired not in checked_redirects(parent_registry)
                and parent_registry['venues'].get(retired) == record['retired_entry'],
                'The original checked publication could not be identified')
        return commit

    def deploy(self, commit):
        publish_and_verify(repository=REPOSITORY, expected_commit=commit, token=self.api.token, opener=self.opener)

    def rendered(self, survivor, retired, bundle):
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        from selenium.webdriver.support.ui import WebDriverWait

        chromedriver = shutil.which('chromedriver')
        if not chromedriver and os.environ.get('CHROMEWEBDRIVER'):
            chromedriver = shutil.which(str(Path(os.environ['CHROMEWEBDRIVER']) / 'chromedriver'))
        require(chromedriver, 'A runner-provided ChromeDriver is required for visitor readback')
        options = webdriver.ChromeOptions()
        for flag in ('--headless=new', '--window-size=1440,1000', '--disable-dev-shm-usage'):
            options.add_argument(flag)
        if os.environ.get('CHROME_BIN'):
            options.binary_location = os.environ['CHROME_BIN']
        location = bundle['locations'][survivor]
        link = location['google_listing']['maps_url']
        address = location['directions_address']
        row, = (row for row in bundle['rows'] if row['venue_id'] == survivor)
        with webdriver.Chrome(service=Service(chromedriver), options=options) as driver:
            driver.set_page_load_timeout(45)
            for mobile in (False, True):
                if mobile:
                    driver.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                           {'mobile': True, 'width': 390, 'height': 844, 'deviceScaleFactor': 1})
                for identifier in (survivor, retired):
                    url = f'{LIVE_URL}/?venue={identifier}'
                    driver.get(url)
                    WebDriverWait(driver, 45).until(
                        lambda browser: browser.current_url == url and browser.execute_script(
                            RENDERED_VENUE, mobile, bundle['release_id'], survivor, retired, row['pub_name'],
                            location['lat'], location['lng'], link, address['street'], address['postcode']),
                        message=f'Venue {identifier} did not render on {"mobile" if mobile else "desktop"}')


def main():
    env = os.environ
    event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    dispatch(env, event)
    root = Path(__file__).resolve().parent
    require(Path.cwd() == root and env.get('GH_TOKEN'), 'Run in the protected checkout with the repository token')
    with tempfile.TemporaryDirectory(prefix='venue-survivor-') as directory:
        print(execute(env, event, Production(root, env['GH_TOKEN']), Path(directory)))


if __name__ == '__main__':
    main()
