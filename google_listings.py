"""Look up selected directory identities on source changes using ordinary Maps business pages."""
import json
import hashlib
import os
import re
import sys
import time
from datetime import date, timedelta
from urllib.parse import urlencode, unquote, urlsplit

from directory_release import (checked_redirects, distance_metres, named_marker_approval, point_valid,
                               redirect_counterpart, reviewed_trading_name)
from hermes_google_browser import _DOM_READ, _point_from_url, _postcode_in_text, GOOGLE_CHALLENGE

IDENTITY = ('pub_name', 'place_name', 'postcode')
CID_URL = r'https://www\.google\.com/maps\?cid=[1-9]\d{0,19}'
MAX_PER_IMPORT = 20
MAX_SECONDS_PER_IMPORT = 12 * 60


def public_link(row, record):
    if not record or any(record.get(k) != row[k] for k in IDENTITY):
        return None
    if 'place_id' in record and re.fullmatch(r'[A-Za-z0-9_-]{10,256}', record['place_id']):
        return {'place_id': record['place_id']}
    if re.fullmatch(CID_URL, record.get('maps_url', '')):
        return {'maps_url': record['maps_url']}
    raise ValueError(f'{row["pub_name"]}: invalid Google business identifier')


def reviewed_destination(row, counterpart, record):
    """Use a saved link bound to either confirmed label."""
    try:
        return public_link(row, record) or public_link(counterpart, record)
    except (TypeError, ValueError):
        return None


def same_reviewed_destination(saved, link, observed):
    # A saved CID identifies even panels that omit the optional Place ID.
    cid = saved.get('maps_url')
    place_id = link.get('place_id')
    if isinstance(cid, str) and re.fullmatch(CID_URL, cid):
        return cid == observed.get('maps_url') and (not place_id or observed.get('place_id') in (None, place_id))
    return place_id == observed.get('place_id')


def norm(name):
    name = name.casefold().strip().removesuffix(' (pmc)')
    return re.sub(r'[\W_]+', '', re.sub(r'^the\s+', '', name).replace('&', 'and'))


def same_premises(left, right):
    """Allow separate PDF rows to share a listing only with corroborated premises identity."""
    first, second = (entry.get('listing', {}) for entry in (left, right))
    if not first.get('pub_name') or any(first.get(k) != second.get(k) for k in ('pub_name', 'postcode')):
        return False
    a, b = (entry.get('verified_pin') or {} for entry in (left, right))
    if not (point_valid(a) and point_valid(b) and distance_metres(a, b) <= 3):
        return False
    def camra_ids(pin):
        return {e['url'] for e in pin.get('evidence', []) if e.get('source') == 'camra' and
                re.fullmatch(r'https://camra\.org\.uk/pubs/(?:[\w-]*-)?\d+/?', e.get('url', ''))}
    return bool(camra_ids(a) & camra_ids(b))


def business_profile(page):
    category = (page.get('category') or '').strip().lower()
    return (category not in ('building', 'address', 'street', 'road', 'intersection', 'bus stop', 'postal code')
            and bool(category or page.get('businessControls')))


def identify(row, pin, page):
    url = page.get('url', '')
    parsed = urlsplit(url)
    title = page.get('h1') or []
    addresses = page.get('addressButtons') or []
    if (parsed.netloc not in ('www.google.com', 'www.google.co.uk') or parsed.scheme != 'https'
            or not parsed.path.startswith('/maps/place/') or not page.get('namedBusinessPanel') or not business_profile(page)
            or len(title) != 1 or len(addresses) != 1):
        return 'ambiguous', None
    names = {norm(row['pub_name'])}
    if pin.get('alternate_name'):
        names.add(norm(pin['alternate_name']))
    if pin.get('confirmed_google_name'):
        names.add(norm(pin['confirmed_google_name']))
    postcodes = [row['postcode']]
    issue = pin.get('metadata_issue') or {}
    if issue.get('listed') == row['postcode'] and issue.get('source_url'):
        postcodes.append(issue.get('reference', ''))
    address = addresses[0].get('label', '')
    short_name, comma, locality = title[0].partition(',')
    name_ok = norm(title[0]) in names or (comma and norm(short_name) in names and
                                         norm(locality) in norm(row['place_name'] + ' ' + address))
    if not name_ok or not any(_postcode_in_text(pc.replace(' ', ''), address) for pc in postcodes):
        return 'identity_conflict', None
    point = _point_from_url(url)
    if point_valid(pin) and not point:
        return 'ambiguous', None
    if point_valid(pin) and point and distance_metres(pin, point) > 100:
        return 'pin_conflict', None
    tokens = set(re.findall(r'!1s0x[0-9a-fA-F]+:0x([0-9a-fA-F]{1,16})(?=!|/|$)', unquote(parsed.path)))
    if len(tokens) != 1 or not int(next(iter(tokens)), 16):
        return 'ambiguous', None
    cid = int(next(iter(tokens)), 16)
    listing = {**{k: row[k] for k in IDENTITY}, 'maps_url': f'https://www.google.com/maps?cid={cid}'}
    if norm(title[0]) != norm(row['pub_name']):
        listing['matched_name'] = title[0]
    explicit = set(re.findall(r'!(?:1|19)s(ChIJ[A-Za-z0-9_-]{10,250})(?=!|/|$)', unquote(parsed.path)))
    if len(explicit) == 1:
        listing['place_id'] = explicit.pop()
    return 'named_listing', listing


def observe(driver, row, pin, listing=None, observations=None):
    name = (pin.get('alternate_name') or row['pub_name']).removesuffix(' (PMC)')
    town = row['place_name'].split(':', 1)[0].strip()
    issue = pin.get('metadata_issue') or {}
    postcode = row['postcode']
    if issue.get('listed') == postcode and issue.get('use_reference_for_directions') and issue.get('source_url'):
        postcode = issue.get('reference') or postcode
    query = ', '.join([name, town, postcode, 'United Kingdom'])
    params = {'api': 1, 'query': query, 'hl': 'en'}
    if listing and listing.get('place_id'):
        params['query_place_id'] = listing['place_id']
    driver.get((listing or {}).get('maps_url') or 'https://www.google.com/maps/search/?' + urlencode(params))
    deadline = time.monotonic() + 16
    rejected = followed = False
    while time.monotonic() < deadline:
        page = json.loads(driver.execute_script('return ' + _DOM_READ))
        if '/sorry/' in page['url'] or GOOGLE_CHALLENGE.search(page.get('body', '')):
            return 'provider_limit', None
        if page['namedBusinessPanel'] and '/maps/place/' in urlsplit(page['url']).path and _point_from_url(page['url']):
            if observations is not None:
                snapshot = {k: page.get(k) for k in ('url', 'h1', 'addressButtons', 'category', 'businessControls', 'namedBusinessPanel')}
                snapshot['point'] = _point_from_url(page['url'])
                observations.append((listing, snapshot))
            return identify(row, pin, page)
        if not rejected and urlsplit(page['url']).hostname == 'consent.google.com':
            buttons = driver.find_elements('xpath', "//button[normalize-space(.)='Reject all' or @aria-label='Reject all']")
            button = next((b for b in buttons if b.is_displayed() and b.is_enabled()), None)
            if button:
                button.click()
                rejected = True
        if not listing and page.get('placeLinks') and not followed:
            matches = {link['href'] for link in page['placeLinks'] if norm(link['text']) == norm(name)
                       and urlsplit(link['href']).netloc == 'www.google.com' and '/maps/place/' in link['href']}
            if len(matches) == 1:
                driver.get(matches.pop())
                followed = True
        time.sleep(.5)
    complete = (page.get('placeLinks') or page.get('addressOnly') or page.get('namedBusinessPanel')
                or re.search(r"no results|couldn't find|can.t find|did not match", page.get('body',''), re.I))
    return ('ambiguous' if complete else 'unavailable'), None


def _effective_address(pin, postcode):
    issue = pin.get('metadata_issue') or {}
    if issue.get('listed') == postcode and issue.get('use_reference_for_directions') and issue.get('source_url'):
        return issue.get('reference') or postcode
    return postcode


def material_identity(row, entry):
    pin = entry.get('verified_pin') or {}
    from directory_release import directions_address, evidence_valid
    record = dict(pin, postcode=row.get('postcode'))
    address = directions_address(record) or {}
    return [*(row.get(k) for k in IDENTITY), _effective_address(pin, row.get('postcode')),
            address.get('street'), address.get('postcode'), reviewed_trading_name(row, entry) or pin.get('alternate_name'),
            pin.get('lat'), pin.get('lng'), evidence_valid(pin, allow_expired=True)]


def _previous_entry(previous_registry, key):
    if not previous_registry:
        return None
    venues = previous_registry.get('venues', previous_registry)
    return venues.get(key) if isinstance(venues, dict) else None


def targets(rows, registry, previous_rows, today, previous_registry=None, pending_only=False, priority_only=False):
    previous = {r['venue_id']: r for r in previous_rows}
    priority_queue = []
    ordinary_queue = []
    redirects = checked_redirects(registry)
    for row in rows:
        key = row['venue_id']
        entry = registry['venues'][key]
        pending = entry.get('google_priority_pending') is True
        if pending_only and not pending:
            continue
        counterpart = redirect_counterpart(row, redirects)
        saved = entry.get('google_listing')
        link = reviewed_destination(row, counterpart, saved) if counterpart else public_link(row, saved)
        pin = entry.get('verified_pin') or {}
        point = [pin.get('lat'), pin.get('lng')]
        check = entry.get('google_check') or {}
        binding = [row[k] for k in IDENTITY] + point
        prior = previous.get(key, {})
        equivalent_locality = bool(link and counterpart and all(prior.get(k) == counterpart[k] for k in IDENTITY))
        counterpart_binding = [counterpart[k] for k in IDENTITY] + point if link and counterpart else None
        legacy_changed = not equivalent_locality and any(prior.get(k) != row[k] for k in IDENTITY)
        if check.get('binding') is not None and check['binding'] not in (binding, counterpart_binding):
            # The pin reply already rechecked the same CID at the new point. Keep
            # independent identity changes and priority retries eligible as before.
            approval = named_marker_approval(row, entry) or {}
            previous_pin = approval.get('previous_pin') or {}
            checked_move = (check.get('outcome') == 'named_listing' and approval.get('owner_pin')
                            and link == approval.get('google_link')
                            and check['binding'] == binding[:len(IDENTITY)] + [previous_pin.get('lat'), previous_pin.get('lng')])
            legacy_changed |= not checked_move
        old_entry = _previous_entry(previous_registry, key)
        material_changed = False
        if old_entry is not None:
            before = material_identity(old_entry.get('listing') or row, old_entry)
            after = material_identity(row, entry)
            if equivalent_locality and before[:3] == [counterpart[k] for k in IDENTITY]:
                before[1] = after[1]
            material_changed = before != after
        lost_link = bool(counterpart and not link and old_entry
                         and reviewed_destination(row, counterpart, old_entry.get('google_listing')))
        priority = pending or legacy_changed or material_changed or lost_link
        unresolved = not link
        if not priority and (priority_only or not unresolved):
            continue
        last = check.get('date', '')
        if not priority and last and last > (today - timedelta(days=90)).isoformat():
            continue
        target = (0 if priority else 1, last, 0 if unresolved else 1, key, row, binding)
        (priority_queue if priority else ordinary_queue).append(target)
    if pending_only:
        # A consistently slow first page should not monopolise every retry.
        priority_queue.sort(key=lambda item: hashlib.sha256(f'{today}:{item[3]}'.encode()).digest())
    else:
        priority_queue.sort()
    return priority_queue + sorted(ordinary_queue)[:MAX_PER_IMPORT]


def check_google(rows, registry, previous_rows, today=None, only=None, previous_registry=None, pending_only=False):
    from selenium import webdriver
    from selenium.common.exceptions import TimeoutException, WebDriverException
    today = today or date.today()
    selected_rows = [r for r in rows if only is None or r['venue_id'] in only]
    queue = targets(selected_rows, registry, previous_rows, today, previous_registry, pending_only,
                    priority_only=only is not None)
    results = {}
    if not queue:
        return results
    redirects = checked_redirects(registry)
    # Durable intent is recorded before browser startup so a crash or startup failure
    # leaves every selected priority available to the next pending-only invocation.
    for priority, _, _, key, _, _ in queue:
        if priority == 0:
            registry['venues'][key]['google_priority_pending'] = True
    deadline = time.monotonic() + MAX_SECONDS_PER_IMPORT
    options = webdriver.ChromeOptions()
    options.add_argument('--headless=new')
    options.add_argument('--lang=en-GB')
    options.add_argument('--window-size=1360,920')
    if sys.platform == "win32":
        options.add_argument('--disable-features=AutofillAiWalletPrivatePasses,AutofillAmbientAutofill')
    if os.environ.get('CHROME_BIN'):
        options.binary_location = os.environ['CHROME_BIN']
    try:
        with webdriver.Chrome(options=options) as driver:
            driver.set_page_load_timeout(18)
            unavailable = 0
            def inspect(*args, **kwargs):
                try:
                    return observe(driver, *args, **kwargs)
                except TimeoutException:
                    try:
                        driver.execute_script('window.stop()')
                    except WebDriverException:
                        pass
                    return 'unavailable', None

            for _, _, _, key, row, binding in queue:
                if time.monotonic() >= deadline:
                    break
                entry = registry['venues'][key]
                previous = entry.get('google_listing') or {}
                counterpart = redirect_counterpart(row, redirects)
                protected_link = reviewed_destination(row, counterpart, previous) if counterpart else None
                previous_link = protected_link if counterpart else public_link(row, previous)
                pin = dict(entry.get('verified_pin') or {})
                if alternate := reviewed_trading_name(row, entry):
                    pin['alternate_name'] = alternate
                bound_pin = dict(pin, confirmed_google_name=previous.get('matched_name')) if previous_link else pin
                observations = []
                lookup_row = (counterpart if protected_link and
                              all(previous.get(k) == counterpart[k] for k in IDENTITY) else row)
                outcome, listing = inspect(lookup_row, bound_pin, previous_link, observations=observations)
                direct_outcome = outcome if previous_link else None
                if protected_link and listing and not same_reviewed_destination(previous, protected_link, listing):
                    outcome, listing = 'destination_conflict', None
                if previous_link and not protected_link and outcome not in ('named_listing', 'unavailable', 'provider_limit'):
                    outcome, listing = inspect(row, pin, observations=observations)
                    previous_link = None
                    bound_pin = pin
                    if outcome == 'ambiguous' and direct_outcome == 'identity_conflict':
                        entry.pop('google_listing', None)
                if listing and not protected_link and not (previous_link or {}).get('place_id') and public_link(row, listing) != previous_link:
                    # Maps can identify a building and its tenant separately.
                    # Open the exact visitor URL before saving a newly found ID.
                    candidate = public_link(row, listing)
                    outcome, verified = inspect(row, bound_pin, candidate, observations=observations)
                    if not verified or verified['maps_url'] != listing['maps_url']:
                        listing = None
                        if outcome not in ('unavailable', 'provider_limit'):
                            outcome = 'destination_conflict'
                results[key] = outcome
                if outcome == 'provider_limit':
                    break
                if outcome == 'unavailable':
                    unavailable += 1
                    if unavailable >= 2:
                        break
                    continue
                unavailable = 0
                entry['google_check'] = {'binding': binding, 'date': today.isoformat(), 'outcome': outcome}
                if listing:
                    others = (other for vid, other in registry['venues'].items() if vid != key and
                              (other.get('google_listing') or {}).get('maps_url') == listing['maps_url'])
                    if any(not same_premises(entry, other) for other in others):
                        entry['google_check']['outcome'] = results[key] = 'shared_listing'
                    elif not protected_link and (not previous_link or not previous_link.get('place_id')):
                        entry['google_listing'] = listing
                elif not protected_link and outcome in ('identity_conflict', 'destination_conflict') and direct_outcome != 'pin_conflict':
                    entry.pop('google_listing', None)
                if outcome in ('named_listing', 'ambiguous', 'identity_conflict', 'pin_conflict',
                               'destination_conflict', 'shared_listing'):
                    entry.pop('google_priority_pending', None)
                    from google_conflicts import adjudicate_google_conflict
                    adjudicate_google_conflict(entry, row, results[key], observations, previous=previous)
    except (WebDriverException, TimeoutError, json.JSONDecodeError) as error:
        results['browser'] = 'unavailable: ' + type(error).__name__
    return results
