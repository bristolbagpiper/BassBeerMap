"""Bounded, no-Google-API Google Maps observations through Hermes native browser tools.

This records private comparison receipts only. It does not approve or change pins.
The caller must provide an isolated HERMES_HOME configured for the local/built-in
browser and with real-profile use disabled. No browser is started at import time.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse

from build_place_review_queue import build_queue, valid_google_result_url
from coordinate_sources import name_matches
from directory_release import active_evidence, distance_metres, point_valid, read_json
from owner_location_review import primary_title
from hermes_file_lock import acquire_file_lock as _acquire_file_lock, release_file_lock as _release_file_lock

MAX_BATCH = 45
MAX_CLOSURE_RECHECKS = 5
CLOSURE_RECHECK_INTERVAL = timedelta(days=3)
PAGE_DEADLINE = 20
TOTAL_DEADLINE = 20 * 60
TRANSIENT_NAVIGATION_ERROR = re.compile(
    r'\bERR_(?:TIMED_OUT|CONNECTION_TIMED_OUT|CONNECTION_RESET|NETWORK_CHANGED|INTERNET_DISCONNECTED)\b'
    r'|\bCommand timed out after \d+ seconds\b|\bTimeout \d+ms exceeded\b',
    re.IGNORECASE,
)
GOOGLE_CHALLENGE = re.compile(
    r'captcha|unusual traffic|automated quer|not a robot|sorry,? we can.t process', re.IGNORECASE
)
CATEGORIES = {'identity_and_pin_consistent', 'identity_conflict', 'pin_conflict',
              'trading_conflict', 'ambiguous', 'unavailable'}
VENUE_DIAGNOSTIC_CODES = {
    'discovery': {'no_named_place', 'stopped'},
    'saved_cid': {'no_bound_link', 'insufficient_budget', 'destination_unverified',
                  'identity_unverified', 'marker_missing', 'stopped', 'verified'},
}
SAVED_CID = re.compile(r'https://www\.google\.com/maps\?cid=([1-9][0-9]{0,19})')
_DOM_READ = r"""JSON.stringify((() => {
    const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
    const label = e => (e.getAttribute('aria-label') || '').trim();
    const text = e => (e.innerText || label(e)).trim();
    const normalize = value => value.replace(/\s+/g, ' ').trim();
    const pick = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
    const addresses = root => pick(root, 'button').filter(e => /^address\s*:/i.test(label(e)));
    const headings = pick(document, 'h1');
    const inView = e => {
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.top >= 0 && r.left >= 0 &&
            r.bottom <= innerHeight && r.right <= innerWidth;
    };
    // Pair the title and address in the same named Maps detail panel. Search
    // results and sponsored cards may show their own level-one headings.
    const panels = pick(document, '[role="main"]');
    const details = [];
    for (const panel of panels) {
        const title = normalize(label(panel));
        const matching = headings.filter(e => e.closest('[role="main"]') === panel &&
            title && normalize(text(e)) === title);
        const buttons = addresses(panel).filter(e => e.closest('[role="main"]') === panel);
        if (matching.length === 1 && buttons.length === 1) {
            details.push({heading: matching[0], button: buttons[0], panel});
        }
    }
    const detail = details.length === 1 ? details[0] : null;
    const allAddresses = addresses(document);
    // A limited Maps view can show a building, crossroads or street address.
    // Its copyable address can trigger another search, never a verification.
    const addressOnly = !details.length && headings.length === 1 && !allAddresses.length &&
        panels.some(panel => !label(panel) && headings[0].closest('[role="main"]') === panel &&
            pick(panel, '[role="button"]').some(e =>
                pick(e, '[role="img"][aria-label="Address"]').length === 1 &&
                pick(e, 'button[aria-label="Copy address"]').length === 1));
    return {
        url: location.href,
        title: document.title,
        h1: (detail ? [detail.heading] : headings).map(text),
        addressButtons: (detail ? [detail.button] : allAddresses).map(e => ({label: label(e), text: text(e)})),
        addressOnly,
        namedBusinessPanel: Boolean(detail),
        category: detail?.panel.querySelector('button[jsaction*="category"]')?.innerText?.trim() || '',
        businessControls: Boolean(detail && detail.panel.querySelector('[data-item-id="authority"], [role="tab"][aria-label*="Reviews"], button[jsaction*="pane.rating"]')),
        consentButtons: pick(document, 'button').filter(e => /reject\s+all/i.test(label(e) + ' ' + text(e)))
            .map(e => ({label: label(e), text: text(e), inViewport: inView(e)})),
        placeLinks: pick(document, 'a[href*="/maps/place/"]').slice(0, 30).map(e => ({href: e.href, text: text(e)})),
        body: ((detail ? detail.panel : document.body)?.innerText || '').slice(0, 12000),
    };
})())"""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _response(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {'success': False, 'error': 'invalid native browser response'}


class BrowserStepError(RuntimeError):
    """A failed browser step with a safe description for the local receipt."""


def _navigate(browser, url, task_id, deadline, sleeper, *, retry=True):
    for attempt in range(2 if retry else 1):
        reply = _response(browser.browser_navigate(url, task_id=task_id))
        error = str(reply.get('error') or '')
        if reply.get('bot_detection_warning') or GOOGLE_CHALLENGE.search(error):
            return 'Google presented an automated-traffic challenge'
        if reply.get('success'):
            return None
        if not retry or not TRANSIENT_NAVIGATION_ERROR.search(error):
            return 'Browser navigation failed'
        if attempt or time.monotonic() + 2 >= deadline:
            return 'Temporary browser navigation error persisted or the batch deadline prevented a retry'
        sleeper(2)


def _runtime_tools():
    home = os.environ.get('HERMES_HOME')
    if not home:
        raise RuntimeError('HERMES_HOME must point to a dedicated caller-configured Hermes profile')
    if os.environ.get('HERMES_BROWSER_REAL_PROFILE', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        raise RuntimeError('real-profile browser use is forbidden for this worker')
    runtime = Path(os.environ.get('HERMES_RUNTIME', Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local')) / 'hermes' / 'hermes-agent'))
    if str(runtime) not in sys.path:
        sys.path.insert(0, str(runtime))
    browser = importlib.import_module('tools.browser_tool')
    lifecycle = importlib.import_module('tools.browser_tool_lifecycle')
    cloud = getattr(browser, '_cloud', None)
    real_profile_check = getattr(cloud, '_use_real_profile', None)
    backend_name = getattr(cloud, 'browser_backend_name', None)
    local_mode_check = getattr(cloud, '_is_local_mode', None)
    if not all(callable(value) for value in (real_profile_check, backend_name, local_mode_check)):
        raise RuntimeError('installed Hermes browser runtime lacks the required backend/profile checks')
    if real_profile_check():
        raise RuntimeError('Hermes browser.use_real_profile must be false')
    if backend_name() not in ('local', 'lightpanda') or not local_mode_check():
        raise RuntimeError('Hermes browser must use its local built-in backend')
    if browser._is_camofox_mode() or browser._is_browser_use_cli_mode():
        raise RuntimeError('Camofox and Browser Use backends are outside this worker contract')
    if not callable(getattr(browser, 'browser_scroll', None)):
        raise RuntimeError('installed Hermes browser runtime lacks native browser_scroll')
    return browser, lifecycle.cleanup_browser


def _postcode(value):
    return re.sub(r'\s+', '', str(value or '')).upper()


def _postcode_in_text(compact_postcode, text):
    if not compact_postcode:
        return False
    pattern = r'(?<![A-Z0-9])' + r'\s*'.join(map(re.escape, compact_postcode)) + r'(?![A-Z0-9])'
    return bool(re.search(pattern, str(text or ''), re.I))


def _valid_place_url(value):
    return valid_google_result_url(str(value or ''), require_named_place=True)


def _point_from_url(value):
    matches = list(re.finditer(r'!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)', value))
    if len(matches) != 1:
        return None
    try:
        point = {'lat': float(matches[0].group(1)), 'lng': float(matches[0].group(2))}
        return point if point_valid(point) else None
    except ValueError:
        return None


def _bound_saved_cid(item, entry, released_url):
    saved = entry.get('google_listing')
    match = SAVED_CID.fullmatch(released_url) if isinstance(released_url, str) else None
    if (match and isinstance(saved, dict) and saved.get('maps_url') == released_url
            and all(item.get(key) and saved.get(key) == item[key]
                    for key in ('pub_name', 'place_name', 'postcode'))):
        cid = int(match[1])
        if cid < 2**64:
            return cid
    return None


def _place_cid(url):
    # Read the listing feature in Maps' place data. The @ coordinates are the camera.
    data = re.search(r'/data=([^/]+)$', urlparse(url).path)
    if data:
        features = re.findall(r'!1s0x[0-9a-fA-F]{1,16}:0x([0-9a-fA-F]{1,16})(?=!|$)', data[1])
        if len(features) == 1:
            return int(features[0], 16)
    return None


def _reference_expectations(item, registry_entry):
    pin = registry_entry.get('verified_pin') or {}
    evidence = active_evidence(pin)
    names = {primary_title(e['reference_name']) for e in evidence if e.get('reference_name')}
    postcodes = {item.get('postcode', '')}
    postcodes.update(str(e.get('reference_postcode') or '').strip() for e in evidence)
    issue = pin.get('metadata_issue') or {}
    postcodes.add(str(issue.get('reference') or '').strip())
    return names, {_postcode(x) for x in postcodes if _postcode(x)}


def _identity_ok(item, title, ref_names):
    names = {item.get('pub_name', ''), *ref_names}
    return any(name and name_matches(name, title, item.get('place_name', '')) for name in names)


def _google_consent_url(url):
    if not isinstance(url, str) or re.search(r'[\x00-\x20\x7f\\]', url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == 'https' and parsed.netloc.lower() in (
        'consent.google.com', 'consent.google.com:443')


def _consent_button_visible(dom):
    return any(button.get('inViewport') is True for button in dom.get('consentButtons', [])
               if isinstance(button, dict))


def _consent_ref(snapshot):
    """Return a native snapshot ref only for an ordinary visible consent rejection."""
    text = str(snapshot.get('snapshot') or snapshot.get('text') or '')
    if not any(word in text.lower() for word in ('before you continue', 'consent', 'cookies')):
        return None
    for line in text.splitlines():
        if re.search(r'\breject all\b', line, re.I):
            match = re.search(r'\[(?:ref=)?(e\d+)\]', line, re.I)
            if match:
                return match.group(1)
    return None


def _search_result_ref(snapshot_text, place_links, expected_name, place_name, ref_names):
    """Correlate one uniquely named visible place link with one native ref."""
    by_label = {}
    for link in place_links if isinstance(place_links, list) else []:
        if not isinstance(link, dict):
            continue
        label = re.sub(r'\s+', ' ', str(link.get('text') or '')).strip()
        href = str(link.get('href') or '')
        if label and _valid_place_url(href) and _identity_ok(
                {'pub_name': expected_name, 'place_name': place_name}, label, ref_names):
            by_label.setdefault(label.casefold(), {}).setdefault(href, label)
    candidates = {href: label for links in by_label.values() for href, label in links.items()}
    if len(candidates) != 1:
        return None
    href, label = next(iter(candidates.items()))
    # Snapshot refs do not expose hrefs. Only correlate by exact observable label
    # when that label itself identifies one visible DOM URL.
    labels_for_href = [key for key, links in by_label.items() if href in links]
    if len(labels_for_href) != 1:
        return None
    refs = []
    for line in str(snapshot_text or '').splitlines():
        match = re.search(r'\blink\s+["\u201c](.*?)["\u201d]\s+\[(?:ref=)?(e\d+)\]', line, re.I)
        if match and re.sub(r'\s+', ' ', match.group(1)).strip().casefold() == label.casefold():
            refs.append(match.group(2))
    return refs[0] if len(refs) == 1 else None


def _extract(browser, task_id):
    result = _response(browser.browser_console(expression=_DOM_READ, task_id=task_id))
    if not result.get('success'):
        raise BrowserStepError('Browser could not read the page')
    data = result.get('result')
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            raise BrowserStepError('Browser returned an invalid page response') from None
    if not isinstance(data, dict):
        raise BrowserStepError('Browser returned an invalid page response')
    return data


def _resolve_page(browser, task_id, expected_name, expected_postcodes, ref_names, original_url='', place_name='', *,
                  saved_cid=None, batch_deadline=None):
    deadline = time.monotonic() + PAGE_DEADLINE
    if batch_deadline is not None:
        deadline = min(deadline, batch_deadline)
    last = {}
    page_ready = False
    on_consent = False
    consent_attempted = False
    consent_scrolls = 0
    consent_wait_deadline = None
    followed_result = False
    while time.monotonic() < deadline:
        snap = _response(browser.browser_snapshot(full=False, task_id=task_id))
        if not snap.get('success'):
            raise BrowserStepError('Browser could not take a page snapshot')
        snap_text = str(snap.get('snapshot') or snap.get('text') or '')
        if GOOGLE_CHALLENGE.search(snap_text) or snap.get('bot_detection_warning'):
            return {'category': 'unavailable', 'stop': True,
                    'detail': 'Google presented an automated-traffic challenge'}
        dom = _extract(browser, task_id)
        on_consent = _google_consent_url(dom.get('url'))
        snapshot_consent = _google_consent_url(snap.get('url'))
        if (on_consent or snapshot_consent) and (
                not on_consent or ('url' in snap and not snapshot_consent)):
            return {'category': 'unavailable', 'stop': True,
                    'detail': 'Google consent origin could not be verified'}
        if on_consent and saved_cid is not None:
            return {'category': 'unavailable', 'stop': True, 'detail': 'Google consent screen stayed open'}
        if on_consent and consent_attempted:
            if consent_wait_deadline is None or time.monotonic() >= consent_wait_deadline:
                return {'category': 'unavailable', 'stop': True, 'detail': 'Google consent screen stayed open'}
            time.sleep(min(1, max(0, consent_wait_deadline - time.monotonic())))
            continue
        if on_consent:
            if not _consent_button_visible(dom):
                if consent_scrolls >= 3:
                    return {'category': 'unavailable', 'stop': True,
                            'detail': 'Google consent controls were not visible'}
                scroll = _response(browser.browser_scroll('down', task_id=task_id))
                if not scroll.get('success'):
                    raise BrowserStepError('Browser could not scroll the Google consent screen')
                consent_scrolls += 1
                time.sleep(min(.25, max(0, deadline - time.monotonic())))
                continue
            # Scroll may change ref IDs; take a fresh compact snapshot immediately
            # before the one native click.
            fresh = _response(browser.browser_snapshot(full=False, task_id=task_id))
            if not fresh.get('success'):
                raise BrowserStepError('Browser could not refresh the Google consent snapshot')
            if GOOGLE_CHALLENGE.search(str(fresh.get('snapshot') or fresh.get('text') or '')):
                return {'category': 'unavailable', 'stop': True,
                        'detail': 'Google presented an automated-traffic challenge'}
            fresh_ref = _consent_ref(fresh)
            if not fresh_ref:
                continue
            fresh_dom = _extract(browser, task_id)
            if (not _google_consent_url(fresh_dom.get('url'))
                    or ('url' in fresh and not _google_consent_url(fresh['url']))):
                return {'category': 'unavailable', 'stop': True,
                        'detail': 'Google consent origin could not be verified'}
            if not _consent_button_visible(fresh_dom):
                continue
            click = _response(browser.browser_click(fresh_ref, task_id=task_id))
            if not click.get('success'):
                raise BrowserStepError('Browser could not select the Google consent option')
            consent_attempted = True
            consent_wait_deadline = min(deadline, time.monotonic() + 8)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            continue
        last = dom
        url = str(last.get('url') or '')
        try:
            path = urlparse(url).path
        except ValueError:
            return {'category': 'unavailable', 'stop': False}
        if saved_cid is not None:
            if time.monotonic() >= deadline:
                break
            if path.rstrip('/') == '/sorry' or path.startswith('/sorry/'):
                return {'category': 'unavailable', 'stop': True,
                        'detail': 'Google presented an automated-traffic challenge'}
            is_place = _valid_place_url(url)
            if is_place and _place_cid(url) != saved_cid:
                break
            if is_place and last.get('namedBusinessPanel') is True:
                page_ready = True
                break
            # A CID can briefly show its own URL while Maps loads. Never follow
            # search results or interact with consent on the saved-link path.
            if url != original_url and not is_place:
                break
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            continue
        if last.get('addressOnly') is True and _valid_place_url(url):
            return {'category': 'ambiguous', 'result_url': url, 'stop': False, 'address_only': True}
        # Results is a normal Maps search heading, not a challenge. Follow a
        # single named visible candidate only through its correlated native ref;
        # the detail page must still pass the full identity/postcode checks below.
        is_search = '/maps/search' in path
        is_results_heading = (isinstance(last.get('h1'), list)
                              and len(last['h1']) == 1
                              and str(last['h1'][0]).strip().casefold() == 'results')
        if is_search and (not last.get('h1') or is_results_heading):
            if not last.get('h1') and not last.get('placeLinks'):
                # Maps can expose the search URL before its result panel loads.
                time.sleep(min(1, max(0, deadline - time.monotonic())))
                continue
            if not followed_result:
                ref = _search_result_ref(snap_text, last.get('placeLinks'),
                                         expected_name, place_name, ref_names)
                if ref:
                    click = _response(browser.browser_click(ref, task_id=task_id))
                    if not click.get('success'):
                        raise BrowserStepError('Browser could not open the matching Google result')
                    followed_result = True
                    continue
            return {'category': 'ambiguous', 'result_url': original_url or url, 'stop': False}
        if (isinstance(last.get('h1'), list) and len(last['h1']) == 1
                and isinstance(last.get('addressButtons'), list) and len(last['addressButtons']) == 1
                and _valid_place_url(url)):
            page_ready = True
            break
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    if on_consent and not page_ready:
        return {'category': 'unavailable', 'stop': True, 'detail': 'Google consent screen stayed open'}
    if not last:
        return {'category': 'unavailable', 'stop': False}
    url = str(last.get('url') or '')
    titles = last.get('h1') if isinstance(last.get('h1'), list) else []
    addresses = last.get('addressButtons') if isinstance(last.get('addressButtons'), list) else []
    if saved_cid is not None and (not page_ready or len(titles) != 1 or len(addresses) != 1):
        return {'category': 'unavailable', 'stop': False}
    if len(titles) != 1 or len(addresses) != 1 or not _valid_place_url(url):
        if _valid_place_url(url):
            return {'category': 'ambiguous', 'result_url': url, 'stop': False}
        visible_places = [str(x.get('href', '')) for x in last.get('placeLinks', [])
                          if isinstance(x, dict) and _valid_place_url(x.get('href'))]
        if visible_places:
            return {'category': 'ambiguous', 'result_url': visible_places[0], 'stop': False}
        if not titles and valid_google_result_url(url, require_named_place=False):
            return {'category': 'ambiguous', 'result_url': original_url or url, 'stop': False}
        return {'category': 'unavailable', 'stop': False}
    title, address = str(titles[0]), str(addresses[0].get('label') or addresses[0].get('text') or '')
    postcode_ok = any(_postcode_in_text(pc, address) if saved_cid is not None else pc in _postcode(address)
                      for pc in expected_postcodes)
    identity_ok = _identity_ok({'pub_name': expected_name, 'place_name': place_name}, title, ref_names)
    if not identity_ok or not postcode_ok:
        return {'category': 'identity_conflict', 'result_url': url, 'stop': False}
    point = _point_from_url(urlparse(url).path.rpartition('/data=')[2] if saved_cid is not None else url)
    if point is None:
        return {'category': 'ambiguous', 'result_url': url, 'stop': False}
    return {'category': 'identity_and_pin_consistent', 'result_url': url,
            'point': point, 'address': address, 'body': str(last.get('body') or ''), 'stop': False}


def _observe_venue(browser, task_id, item, entry, deadline, sleeper, *, accepted_link='', released_url=''):
    search_url = accepted_link or item['google_named_search_url']
    error = _navigate(browser, search_url, task_id, deadline, sleeper)
    if error:
        return {'category': 'unavailable', 'stop': True, 'detail': error}
    name, town = item['pub_name'], item.get('place_name', '')
    names, postcodes = _reference_expectations(item, entry)
    if accepted_link:
        alias = (entry.get('google_listing') or {}).get('matched_name')
        if alias:
            names.add(primary_title(alias))
    page = _resolve_page(browser, task_id, name, postcodes, names, search_url, place_name=town)
    if accepted_link:
        if page['category'] != 'unavailable' and not valid_google_result_url(
                page.get('result_url', ''), require_named_place=False):
            return {'category': 'unavailable', 'stop': False}
        return page
    if page['category'] == 'unavailable' and not page.get('stop'):
        cid = _bound_saved_cid(item, entry, released_url)
        if cid is None:
            return dict(page, diagnostic=('saved_cid', 'no_bound_link'))
        if time.monotonic() + PAGE_DEADLINE >= deadline:
            return dict(page, diagnostic=('saved_cid', 'insufficient_budget'))
        error = _navigate(browser, released_url, task_id, deadline, sleeper, retry=False)
        if error:
            return dict(page, stop=True, detail=error, diagnostic=('saved_cid', 'stopped'))
        alias = entry['google_listing'].get('matched_name')
        if isinstance(alias, str) and alias:
            names.add(primary_title(alias))
        saved = _resolve_page(browser, task_id, name, postcodes, names, released_url, place_name=town,
                              saved_cid=cid, batch_deadline=deadline)
        if saved.get('stop'):
            return dict(saved, diagnostic=('saved_cid', 'stopped'))
        if saved['category'] == 'identity_and_pin_consistent':
            return dict(saved, diagnostic=('saved_cid', 'verified'))
        code = {'identity_conflict': 'identity_unverified', 'ambiguous': 'marker_missing'}.get(
            saved['category'], 'destination_unverified')
        return dict(page, diagnostic=('saved_cid', code))
    if not page.get('address_only') or not town or time.monotonic() + PAGE_DEADLINE >= deadline:
        return page
    # An address-heavy query can resolve to a geographic feature. Try the
    # named business once, then check it against the same full postcode and pin.
    named_url = 'https://www.google.com/maps/search/?' + urlencode(
        {'api': 1, 'query': f'{name}, {town}, United Kingdom'})
    if named_url == search_url:
        return page
    error = _navigate(browser, named_url, task_id, deadline, sleeper)
    if error:
        return {'category': 'unavailable', 'stop': True, 'detail': error}
    retry = _resolve_page(browser, task_id, name, postcodes, names, named_url, place_name=town)
    return page if retry['category'] == 'ambiguous' else retry


def classify(item, registry_entry, page):
    """Classify a sanitized DOM observation against directory and retained references."""
    category = page['category']
    if category != 'identity_and_pin_consistent':
        return [(category, page.get('result_url', ''))]
    if item.get('precision') != 'venue' or item.get('current_pin_source') == 'postcode_fallback':
        return [('ambiguous', page['result_url'])]
    out = []
    if distance_metres(item['current_pin'], page['point']) > 50:
        out.append(('pin_conflict', page['result_url']))
    if closure_status(page):
        out.append(('trading_conflict', page['result_url']))
    if not out:
        out.append(('identity_and_pin_consistent', page['result_url']))
    return out


def closure_status(page):
    labels = {line.strip().casefold() for line in page.get('body', '').splitlines()}
    if labels & {'permanently closed', 'closed permanently'}:
        return 'CLOSED_PERMANENTLY'
    if 'temporarily closed' in labels:
        return 'CLOSED_TEMPORARILY'
    return None


def _record(item, category, attempted_at, checked_at, result_url, search_url, business_status=None):
    record = dict(schema_version=1, provider='hermes-browser', venue_id=item['venue_id'],
                identity_signature=item['identity_signature'], point_signature=item['point_signature'],
                binding_signature=item['binding_signature'], category=category,
                attempted_at=attempted_at, checked_at=checked_at,
                result_url=result_url if category != 'unavailable' else '',
                source_url='' if category != 'unavailable' else search_url)
    if category == 'trading_conflict':
        record['business_status'] = business_status
    return record


def _validate_prior(root, document):
    from hermes_google_review import build_status
    if (not isinstance(document, dict) or set(document) != {'schema_version', 'observations'}
            or type(document.get('schema_version')) is not int or document['schema_version'] != 1
            or not isinstance(document.get('observations'), list)):
        raise ValueError('existing receipt document has an invalid schema')
    build_status(root, document)
    return document


def _rotated(queue, prior, limit, now=None):
    """Recheck outstanding closures in a bounded share of the oldest-first batch."""
    now = now or datetime.now(timezone.utc)
    attempted = {}
    latest = {}
    current = {item['venue_id']: item for item in queue}
    for observation in prior['observations']:
        item = current.get(observation.get('venue_id'))
        if item and all(observation.get(field) == item[field] for field in
                        ('identity_signature', 'point_signature', 'binding_signature')):
            identifier = item['venue_id']
            value = datetime.fromisoformat(observation['attempted_at'].replace('Z', '+00:00')).astimezone(timezone.utc)
            attempted[identifier] = max(attempted.get(identifier, value), value)
            category = observation.get('category')
            if category in CATEGORIES and category not in ('ambiguous', 'unavailable'):
                closure = category == 'trading_conflict'
                # A single visit can record both a marker discrepancy and a closure.
                latest[identifier] = max(latest.get(identifier, (value, closure)), (value, closure))
    oldest = sorted(queue, key=lambda item: attempted.get(item['venue_id'], datetime.min.replace(tzinfo=timezone.utc)))
    due = [item for item in oldest if latest.get(item['venue_id'], (None, False))[1]
           and now.date() - attempted[item['venue_id']].date() >= CLOSURE_RECHECK_INTERVAL]
    followups = due[:min(MAX_CLOSURE_RECHECKS, limit // 2)]
    selected = {item['venue_id'] for item in followups}
    return (followups + [item for item in oldest if item['venue_id'] not in selected])[:limit]


def run(root, receipts_path, limit=45, venue_ids=(), debug=False, browser=None, cleanup=None,
        clock=utc_now, sleeper=time.sleep, *, priority_ids=()):
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError(f'limit must be between 1 and {MAX_BATCH}')
    root, receipts_path = Path(root), Path(receipts_path)
    lock_path = receipts_path.with_name(receipts_path.name + '.lock')
    receipts_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = _acquire_file_lock(lock_path)
    if lock_handle is None:
        raise RuntimeError('another browser receipt writer holds the local lock')
    task_id = 'hermes-google-' + uuid.uuid4().hex
    records = []
    diagnostics = []
    stop_detail = None
    temporary = None
    deadline = time.monotonic() + TOTAL_DEADLINE
    try:
        bundle = read_json(root / 'directory-release.json')
        registry = read_json(root / 'venue-registry.json')
        queue = build_queue(bundle, registry, read_json(root / 'audit/full-location-audit.json', {}))
        prior = _validate_prior(root, read_json(receipts_path, {'schema_version': 1, 'observations': []}))
        by_id = {x['venue_id']: x for x in queue}
        selected = [by_id[x] for x in venue_ids if x in by_id] if venue_ids else _rotated(queue, prior, limit)
        if venue_ids:
            if len(venue_ids) != len(set(venue_ids)) or len(selected) != len(venue_ids) or len(selected) > limit:
                raise ValueError('selected venue IDs must be unique, active, and within limit')
        priority = set(priority_ids)
        if priority:
            if venue_ids or len(priority) != len(priority_ids) or not priority <= by_id.keys() or len(priority) > limit:
                raise ValueError('invalid targeted priority selection')
            selected = ([by_id[venue] for venue in priority_ids]
                        + [item for item in selected if item['venue_id'] not in priority])[:limit]
        if len(selected) > MAX_BATCH:
            raise ValueError('batch exceeds hard maximum')
        if browser is None:
            browser, cleanup = _runtime_tools()
        for item in selected:
            if time.monotonic() >= deadline:
                break
            search_url = item['google_named_search_url']
            attempted = clock()
            try:
                accepted = (bundle['locations'][item['venue_id']].get('google_listing') or {}).get('maps_url', '')
                options = {'accepted_link': accepted} if item['venue_id'] in priority and re.fullmatch(
                    r'https://www\.google\.com/maps\?cid=[1-9]\d{0,19}', accepted) else {}
                if item['venue_id'] not in priority and not venue_ids:
                    options['released_url'] = accepted
                page = _observe_venue(browser, task_id, item, registry['venues'][item['venue_id']],
                                      deadline, sleeper, **options)
                if page['category'] == 'identity_and_pin_consistent':
                    cats = classify(item, registry['venues'][item['venue_id']], page)
                    checked = clock()
                    for category, result_url in cats:
                        records.append(_record(item, category, attempted, checked, result_url, search_url,
                                               closure_status(page) if category == 'trading_conflict' else None))
                    debug_categories = [category for category, _ in cats]
                else:
                    checked = None if page['category'] == 'unavailable' else clock()
                    records.append(_record(item, page['category'], attempted, checked,
                                           page.get('result_url', ''), search_url))
                    debug_categories = [page['category']]
                reason = page.get('diagnostic')
                if reason is None and page['category'] == 'unavailable':
                    reason = ('discovery', 'stopped' if page.get('stop') else 'no_named_place')
                if reason is not None:
                    diagnostics.append(dict(venue_id=item['venue_id'], stage=reason[0], code=reason[1]))
                if debug:
                    print(json.dumps({'venue_id': item['venue_id'], 'categories': debug_categories}))
                if page.get('stop'):
                    stop_detail = page['detail']
                    break
            except Exception as exc:
                records.append(_record(item, 'unavailable', attempted, None, '', search_url))
                diagnostics.append(dict(venue_id=item['venue_id'], stage='discovery', code='stopped'))
                if debug:
                    print(json.dumps({'venue_id': item['venue_id'], 'category': 'unavailable',
                                      'reason': type(exc).__name__}))
                stop_detail = str(exc) if isinstance(exc, BrowserStepError) else type(exc).__name__
                break
        attempted_count = len({record['venue_id'] for record in records})
        if stop_detail is None and attempted_count != len(selected):
            stop_detail = 'Browser batch deadline reached before all selected venues were attempted'
        payload = json.dumps({'schema_version': 1, 'observations': prior['observations'] + records},
                             ensure_ascii=False, indent=2) + '\n'
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='\n',
                                         dir=receipts_path.parent, prefix=receipts_path.name + '.',
                                         suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, receipts_path)
    finally:
        try:
            if cleanup:
                cleanup(task_id)
        finally:
            _release_file_lock(lock_handle)
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
    result = {'attempted': attempted_count, 'stopped': stop_detail is not None,
              'selected': len(selected),
              'checked': len({record['venue_id'] for record in records if record['checked_at']}),
              'ambiguous': sum(record['category'] == 'ambiguous' for record in records),
              'unavailable': sum(record['category'] == 'unavailable' for record in records)}
    if stop_detail is not None:
        result['detail'] = stop_detail
    if diagnostics:
        result['venue_diagnostics'] = diagnostics
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=45)
    parser.add_argument('--venue-id', action='append', default=[])
    parser.add_argument('--debug', action='store_true', help='print sanitized per-venue status only')
    args = parser.parse_args()
    print(json.dumps(run(args.root, args.receipts, args.limit, args.venue_id, args.debug)))


if __name__ == '__main__':
    main()
