"""Temporary read-only default-discovery probe for the isolated runner job."""

import sys

sys.dont_write_bytecode = True

import json
import re
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, unquote_plus, urlsplit


VENUE = 'v-7c55fdbf-b583-58e0-a3c9-c0c8f1c2661b'
REASONS = {
    'google-primary-technical-' + suffix for suffix in (
        'panel-unavailable', 'unsafe-navigation', 'provider-blocked', 'provider-unavailable',
        'consent-continuation-unconfirmed', 'consent-continuation-mismatch', 'consent-reject-unavailable',
        'invalid-browser-readback', 'browser-unavailable', 'browser-navigation-unavailable',
        'selenium-unavailable', 'chromedriver-unavailable', 'reader-unavailable',
    )
} | {
    'google-primary-ambiguous-' + suffix for suffix in (
        'address-only-feature', 'non-business-feature', 'building-panel', 'candidate-cid-mismatch',
        'conflicting-place-id', 'identity-bound-marker-missing-or-ambiguous', 'invalid-cid',
        'missing-or-multiple-business-panels', 'named-business-or-explicit-address-missing',
        'visible-address-or-full-postcode-unconfirmed', 'multiple-or-truncated-search-results',
        'no-unique-named-result', 'invalid-saved-listing', 'conflicting-saved-identities',
        'invalid-candidate-cid', 'invalid-venue-context', 'saved-place-id-mismatch', 'saved-place-id-unconfirmed',
        'independent-premises-readback-unmatched', 'venue-name-or-premises-unmatched',
        'direct-cid-reopen-mismatch', 'identity-already-bound-to-another-venue', 'invalid-panel-details',
        'outward-postcode-only', 'requested-cid-changed', 'outward-panel-binding-unconfirmed',
    )
}


def reason_code(reason):
    return reason if isinstance(reason, str) and reason in REASONS else 'unlisted-hold'


def split_country(value):
    for suffix, kind in ((', UK', 'uk'), (', United Kingdom', 'united-kingdom')):
        if value.casefold().endswith(suffix.casefold()):
            return value[:-len(suffix)].rstrip(), kind
    return value, 'none'


def locality_checks(pin, route_locality, verified, panel):
    first, *rest = [part.strip() for part in pin.split(',')]
    first_key = panel.street_text(first)
    words = panel.words(first)
    checks = {
        'pin_parts': min(4, 1 + len(rest)) if pin else 0,
        'route_locality_parts': min(4, 1 + route_locality.count(',')) if route_locality else 0,
        'pin_first_is_locality': panel.locality_name(first_key),
        'pin_first_verified_locality': words in verified,
        'pin_first_matches_route_locality': bool(first_key) and first_key == panel.street_text(route_locality),
        'pin_first_tokens_preserved': len(first_key.split()) == len(words.split()),
        'pin_remaining_parts_are_localities': all(panel.locality_name(panel.street_text(part)) for part in rest),
    }
    checks['locality_only_comparison_matches'] = (
        checks['pin_parts'] == 1 and checks['route_locality_parts'] == 1 and checks['pin_first_is_locality']
        and checks['pin_first_verified_locality'] and checks['pin_first_matches_route_locality']
        and checks['pin_first_tokens_preserved'])
    return checks


def geographic_shape(rendered, route, verified, panel):
    title = panel._clean(rendered['title'], 160)
    pin = panel._clean(rendered['address'], 300)
    segment = unquote_plus(route.path.split('/')[3])
    slug, _, route_locality = segment.partition(',')
    street = panel.street_parts(title)
    pin_base, pin_country = split_country(pin)
    route_base, route_country = split_country(segment)
    checks = locality_checks(pin, route_locality.strip(), verified, panel)
    without_country = locality_checks(pin_base, route_base.partition(',')[2].strip(), verified, panel)
    data = unquote(route.path.partition('/data=')[2])
    shape = 'numbered-street' if street and street[0] else 'street' if street else (
        'verified-locality' if panel.words(title) in verified else 'other')
    corroborated = street == panel.street_parts(slug) if street else (
        panel.words(title) in verified and panel.words(title) == panel.words(slug))
    return dict(
        heading_shape=shape, heading_present=bool(title), pin_present=bool(pin),
        rendered_pin_present=bool(rendered['address']),
        rendered_values_pass_cleaning=bool(title) and (not rendered['address'] or bool(pin))
        and not re.search(r'https?://|\bwww\.', title + ' ' + pin, re.I),
        heading_corroborated=corroborated, pin_country_suffix=pin_country, route_country_suffix=route_country,
        pin_first_matches_heading=(street == panel.street_parts(pin.partition(',')[0]) if street else
                                   bool(title) and panel.words(title) == panel.words(pin.partition(',')[0])),
        single_feature=len(panel.FEATURE_ID.findall(data)) == 1,
        single_marker=len(panel.MARKER.findall(data)) == 1,
        marker_point_valid=panel.point_valid(panel._point_from_url(data)),
        locality=checks, locality_after_exact_country_suffix_removal=without_country,
    )


class Trace:
    def __init__(self, panel):
        self.panel = panel
        self.events = []
        self.seen = set()
        self.truncated = False
        self.phase = None
        self.attempts = 0
        self.route = 'pipeline'
        self.frame_traced = False
        self.consent_pending = False

    def record(self, event, **fields):
        item = dict(event=event, route=self.route, **fields)
        key = json.dumps(item, sort_keys=True, separators=(',', ':'))
        if key in self.seen:
            return
        if len(self.events) >= 48:
            self.truncated = True
            return
        self.seen.add(key)
        self.events.append(item)

    def dom(self, payload):
        panel = self.panel
        page = json.loads(payload)
        path = urlsplit(page['url']).path
        route_family = ('place' if path.startswith('/maps/place/') else 'search' if path.startswith('/maps/search')
                        else 'maps' if path.rstrip('/') == '/maps' else 'other')
        panes = page['panes']
        categories = [category for pane in panes for category in pane['categories']]
        reads = [address for pane in panes for address in pane['addresses']]
        self.record('dom', route_family=route_family, main_frame_traced=self.frame_traced,
                    consent_pending=self.consent_pending, consent=bool(page['consent']),
                    consent_text=bool(panel.BLOCKED.search(page['body'])),
                    challenge=bool(panel.GOOGLE_CHALLENGE.search(page['body'])),
                    provider_error=bool(panel.BROWSER_ERROR.search(page['body'])),
                    no_result=bool(panel.NO_RESULT.search(page['body'])),
                    panes=min(2, len(panes)), category_present=bool(categories),
                    business_category=any(panel.BUSINESS.search(category) for category in categories),
                    building=any(bool(pane.get('building')) for pane in panes),
                    hotel=any(bool(pane.get('hotel')) for pane in panes),
                    address_button=bool(reads), explicit_address_button=any(bool(read.get('explicit')) for read in reads),
                    address_country_suffixes=sorted({split_country(read['label'].strip())[1] for read in reads}),
                    result_feed=bool(page['resultFeed']), ambiguous_title=bool(page['ambiguousTitle']),
                    non_business_shape=bool(page.get('nonBusiness')))


class Readback:
    def __init__(self, driver, trace):
        self.driver = driver
        self.trace = trace

    def __getattr__(self, name):
        return getattr(self.driver, name)

    def execute_script(self, script, *args):
        result = self.driver.execute_script(script, *args)
        if script == self.trace.panel._DOM_READ:
            try:
                self.trace.dom(result)
            except Exception:
                self.trace.record('dom-summary-unavailable')
        return result


def run(trace, checked_panel, Evidence, row, location, entry, registry):
    panel = trace.panel
    original_read = panel._read_candidate
    original_open = panel._open
    original_navigation = panel._Navigation.check
    original_geographic = panel._non_business
    original_reference = panel._fallback_reference

    @contextmanager
    def browser():
        with panel.anonymous_browser() as driver:
            yield Readback(driver, trace)

    def read(*args, **kwargs):
        trace.attempts += 1
        trace.phase = 'default' if trace.attempts == 1 else 'fallback'
        try:
            return original_read(*args, **kwargs)
        finally:
            trace.phase = None

    def open_route(*args, **kwargs):
        previous = trace.route
        trace.route = 'direct-cid-reopen' if trace.phase is None else (
            trace.phase + ('-search' if kwargs.get('discover') else '-result'))
        trace.frame_traced = trace.consent_pending = False
        trace.record('open')
        try:
            result = original_open(*args, **kwargs)
        except panel.MapsHold as error:
            trace.record('open-outcome', outcome=reason_code(str(error)))
            raise
        else:
            trace.record('open-outcome', outcome='search-lead' if isinstance(result, str) else 'panel-read')
            return result
        finally:
            trace.route = previous

    def navigation(state, driver):
        original_navigation(state, driver)
        trace.frame_traced = bool(state.frame)
        trace.consent_pending = bool(state.screen)

    def geographic(rendered, route, verified):
        outcome = 'readback-error'
        try:
            result = original_geographic(rendered, route, verified)
            outcome = reason_code(result[0]) if result else 'shape-not-confirmed'
            return result
        except panel.MapsHold as error:
            outcome = reason_code(str(error))
            raise
        finally:
            try:
                trace.record('geographic-check', outcome=outcome, **geographic_shape(rendered, route, verified, panel))
            except Exception:
                trace.record('geographic-summary-unavailable', outcome=outcome)

    def reference(*args):
        result = original_reference(*args)
        trace.record('fallback-reference', outcome='confirmed' if result else 'held')
        return result

    def reader(row, location, entry, registry, cid):
        try:
            place = panel.observe_primary(row, location, entry, registry, cid, browser=browser)
        except panel.MapsHold as error:
            trace.record('observe-outcome', outcome=reason_code(str(error)))
            raise
        trace.record('observe-outcome', outcome='panel-read', address_country_suffix=split_country(place.address)[1])
        return place

    with patch.multiple(panel, _read_candidate=read, _open=open_route,
                        _non_business=geographic, _fallback_reference=reference), \
            patch.object(panel._Navigation, 'check', navigation):
        try:
            checked_panel(Evidence(primary=reader), row, location, entry, registry)
        except panel.MapsHold as error:
            return reason_code(str(error))
        return 'panel-checked'


def main():
    outcome = 'probe-error'
    trace = None
    try:
        if len(sys.argv) != 1:
            print('{"outcome":"unexpected-arguments"}')
            return 2
        import bass_maps_panel as panel
        from bass_maps_assessment import checked_panel
        from directory_release import read_json
        from venue_owner_evidence import Evidence

        root = Path(__file__).resolve().parent
        registry = read_json(root / 'venue-registry.json')
        entry = registry['venues'][VENUE]
        location = read_json(root / 'directory-release.json')['locations'][VENUE]
        row = dict(entry['listing'], venue_id=VENUE)
        if entry.get('google_listing') or location.get('google_listing'):
            outcome = 'default-discovery-precondition-failed'
        else:
            trace = Trace(panel)
            outcome = run(trace, checked_panel, Evidence, row, location, entry, registry)
    except Exception:
        pass
    print(json.dumps(dict(outcome=outcome, events=trace.events if trace else [],
                          truncated=bool(trace and trace.truncated)), separators=(',', ':')))
    return 0 if outcome == 'panel-checked' else 1


if __name__ == '__main__':
    sys.exit(main())
