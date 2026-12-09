"""Read-only runner acceptance against ordinary public Maps and the deployed directory."""
import os

from request_pages_release import LIVE_URL
from tests.test_venue_owner_maps import CARDIGAN, CROWNS
from venue_owner_maps import MapsHold, anonymous_browser, observe, open_panel, visitor_popup


def main():
    credentials = {'BASS_GOOGLE_PLACES_KEY', 'GOOGLE_PLACES_API_KEY', 'GOOGLE_MAPS_API_KEY',
                   'GOOGLE_APPLICATION_CREDENTIALS', 'GH_TOKEN', 'GITHUB_TOKEN', 'SMTP_PASSWORD'}
    if any(os.environ.get(name) for name in credentials):
        raise SystemExit('Run this acceptance with no provider, publication or mail credentials')
    errors = []
    for case in (CARDIGAN, CROWNS):
        for mode in ('anonymous direct source and reopen', 'deployed marker, popup and destination'):
            try:
                if mode.startswith('anonymous'):
                    link = {'maps_url': case.link}
                    place = observe(case.row, case.scope, link, link)
                else:
                    with anonymous_browser() as driver:
                        href = visitor_popup(driver, case.venue, case.point, case.link, LIVE_URL + '/')
                        place = open_panel(driver, href, case.row, case.address, case.postcode)
                if place.cid != case.cid or place.point != case.point:
                    raise MapsHold('observed-CID-or-marker-differs-from-acceptance-reference')
                print(f'{case.name} | {mode} | {place.title}, {place.address} | CID {place.cid}, {place.lat}, {place.lng}')
            except MapsHold as error:
                message = f'{case.name} | {mode} | held: {error}'
                errors.append(message)
                print(message)
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
