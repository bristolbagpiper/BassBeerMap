"""Run the original nine evidence-only threads against injected panel observations."""

import argparse
import copy
from datetime import date
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from bass_maps_owner import CLOSED_REASSESSMENT, reassessment_context, review
from bass_maps_followthrough import read_journal
from directory_release import read_json
from hermes_google_runner import validate_inputs
from tests.bass_acceptance import OfflineGuard
from tests.rehearse_maps_inventory import OfflineInventoryApi, ROOT, load_fixture, public_snapshot
from tests.test_bass_maps_cases import OWNER
from venue_owner_evidence import Evidence
from venue_owner_maps import MapsHold, NamedPlace, listing_cid
from venue_owner_workflow import Workflow


HISTORICAL_REVISION = '59c5e36f782bdba6baaf37966c0d82abb1fe41e0'
HISTORICAL_FILES = ('directory-release.json', 'venue-registry.json', 'pub-coordinates.json',
                    'venue-coordinate-overrides.json', 'trading-notices.json')


def load_historical_release(destination):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1',
               GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='')
    for name in HISTORICAL_FILES:
        data = subprocess.check_output(['git', 'show', f'{HISTORICAL_REVISION}:{name}'], cwd=ROOT,
                                       env=env, timeout=25)
        (destination / name).write_bytes(data)


class ClosedInventoryApi(OfflineInventoryApi):
    stamp = "2026-12-13T12:00:00Z"
    fail_reopen = False

    def request(self, method, endpoint, payload=None):
        if method == 'PATCH' and payload == {'state': 'open'}:
            if endpoint != f'/{self.target}' or self.issues[self.target]['state'] != 'closed':
                raise AssertionError('Only the selected closed issue can be reopened')
            if self.fail_reopen:
                raise OSError('Simulated interruption before reopening')
            self.mutations.append((method, self.target, copy.deepcopy(payload)))
            self.issues[self.target].update(state='open', state_reason='reopened', closed_at=None, closed_by=None)
            return copy.deepcopy(self.issues[self.target])
        result = super().request(method, endpoint, payload)
        if method == 'PATCH' and payload == {'state': 'closed', 'state_reason': 'completed'}:
            self.issues[self.target]['closed_at'] = self.stamp
            result['closed_at'] = self.stamp
        return result

    def owner_reply(self, text):
        reply = self.request('POST', f'/{self.target}/comments', {'body': text})
        self.comments[self.target][-1]['user'] = OWNER
        return reply


def forbidden(*args, **kwargs):
    raise AssertionError('The rehearsal cannot fetch external evidence or publish')


def offline_workflow(api, release_root):
    registry = read_json(release_root / 'venue-registry.json')
    bundle = read_json(release_root / 'directory-release.json')
    validate_inputs(bundle, registry)
    sent = []
    workflow = SimpleNamespace(api=api, head=api.head(), root=release_root, public=lambda: True,
                               assert_main=lambda: None, registry=registry, bundle=bundle,
                               visitor=lambda *_: None, send=lambda email: sent.append(email) or 'accepted')

    workflow.record = lambda *args, **kwargs: Workflow.record(workflow, *args, **kwargs)
    return workflow, sent


def rehearse(issues, comments, release_root):
    baseline = public_snapshot(), (ROOT / 'trading-notices.json').read_bytes()
    historical = {name: (release_root / name).read_bytes() for name in HISTORICAL_FILES}
    api = ClosedInventoryApi(issues, comments)
    workflow, sent = offline_workflow(api, release_root)
    day = date(2026, 12, 13)
    results = []
    for offset, number in enumerate(sorted(CLOSED_REASSESSMENT)):
        api.target = number
        found = reassessment_context(workflow, number)
        if not found:
            raise AssertionError(f'Original case #{number} did not bind to the saved evidence and release')
        issue, _, thread, row, location, _ = found
        saved = listing_cid((location.get('google_listing') or {}).get('maps_url'))
        code = (location.get('directions_address') or {}).get('postcode') or row['postcode']
        cid = saved or str(66000 + offset)
        calls = []
        mode = ('agree', 'building', 'building', 'building', 'partial', 'agree',
                'house-number', 'unavailable', 'locality')[offset]
        temporarily_unavailable = False

        def primary(row, location, entry, registry, candidate):
            calls.append(candidate)
            if temporarily_unavailable:
                raise MapsHold('google-primary-technical-rehearsal')
            if mode == 'building':
                raise MapsHold('google-primary-ambiguous-building-panel', observation={
                    'kind': 'building', 'address': f'{row["place_name"]}, {code}',
                    'cid': cid, 'marker': {axis: location[axis] for axis in ('lat', 'lng')}})
            if mode == 'unavailable':
                raise MapsHold(f'google-primary-{mode}-rehearsal')
            if candidate and candidate != cid:
                raise MapsHold('google-primary-ambiguous-unmatched-rehearsal-candidate')
            street = (location.get('directions_address') or {}).get('street') or '1 Rehearsal Road'
            title, address = {
                68: ('Beach', 'Victoria Rd, Exmouth EX8 1DR'),
                72: ('Bench & Bar', 'Bench & Bar, 93 Christchurch St, Fenton, Stoke-on-Trent ST4'),
                74: ('Black Lion Barn Retreat (Best pub for Sports)', '61 Salop Rd, Oswestry SY11 2RJ'),
                76: ('Black Lion Inn', 'Black Lion Inn, Butterton, Leek ST13 7SP'),
            }.get(number, (row['pub_name'], f'{street}, {code}'))
            return NamedPlace(cid, title, address, location['lat'], location['lng'])

        evidence = Evidence(opener=forbidden, primary=primary)
        expected = {'house-number': 'notice-accepted', 'unavailable': 'google-primary-unavailable'}.get(
            mode, 'closed-reassessed')
        before_mail = len(sent)
        if number == 74:
            api.fail_reopen = True
            try:
                review(workflow, number, evidence, forbidden, day, allow_mail=True, notice_only=True)
            except OSError:
                assert api.issues[number]['state'] == 'closed'
                assert len(api.comments[number]) == len(thread) + 1 and len(sent) == before_mail
            else:
                raise AssertionError('The simulated interrupted reopen was not exercised')
            finally:
                api.fail_reopen = False
            temporarily_unavailable = True
            assert review(workflow, number, evidence, forbidden, day, allow_mail=True,
                          notice_only=True) == 'google-primary-technical'
            assert api.issues[number]['state'] == 'closed' and len(sent) == before_mail
            temporarily_unavailable = False
        actual = review(workflow, number, evidence, forbidden, day, allow_mail=True, notice_only=True)
        assert actual == expected, (number, actual, expected)
        assert calls and api.comments[number][:len(thread)] == thread
        assert api.issues[number]['id'] == issue['id']
        assert api.issues[number]['body'] == issue['body']
        opens = expected == 'notice-accepted'
        assert api.issues[number]['state'] == ('open' if opens else 'closed')
        assert len(sent) == before_mail + int(opens)
        writes = list(api.mutations)
        again = review(workflow, number, evidence, forbidden, day, allow_mail=True, notice_only=True)
        assert again == {'closed-reassessed': 'already-reassessed', 'notice-accepted': 'notice-already-accepted'}.get(
            expected, expected), (number, again)
        assert api.mutations == writes and len(sent) == before_mail + int(opens)
        state = read_journal(issue, api.comments[number], row['venue_id'])
        if mode == 'building':
            assert state['google_primary']['outcome'] == 'google_primary_inconclusive'
            assert state['google_primary']['problems'][0]['observation']['kind'] == 'building'
        if mode == 'partial':
            assert state['google_primary']['outcome'] == 'google_primary_partial_agreement'
            assert state['google_primary']['panels'][0]['postcode'] is None
        if mode == 'house-number':
            assert state['question']['field'] == 'postal_directions'
            assert '61 Salop Rd' in sent[-1]['body'] and '59 Salop Road' in sent[-1]['body']
            api.owner_reply('Keep existing')
            assert review(workflow, number, evidence, forbidden, day, allow_mail=True,
                          notice_only=True) == 'existing-disposition-or-reply-held'
            retained = review(workflow, number, evidence, forbidden, day)
            if retained == 'publisher_review':
                retained = review(workflow, number, evidence, forbidden, day)
            assert retained == 'closed', retained
            writes = list(api.mutations)
            assert review(workflow, number, evidence, forbidden, day, allow_mail=True,
                          notice_only=True) == 'already-reassessed'
            assert api.mutations == writes
        results.append((number, actual))
    assert (public_snapshot(), (ROOT / 'trading-notices.json').read_bytes()) == baseline
    assert {name: (release_root / name).read_bytes() for name in HISTORICAL_FILES} == historical
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issues', type=Path, required=True)
    parser.add_argument('--comments', type=Path, required=True)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix='bass-google-primary-rehearsal-', dir=ROOT) as scratch:
        # Load the release from before later decisions invalidate the historical case bindings.
        release_root = Path(scratch) / 'historical'
        release_root.mkdir()
        load_historical_release(release_root)
        guard = OfflineGuard(Path(scratch) / 'writes')
        sys.addaudithook(guard)
        try:
            results = rehearse(*load_fixture(args.issues, args.comments), release_root)
            if guard.blocked:
                raise AssertionError('The rehearsal attempted prohibited I/O')
        finally:
            guard.active = False
    for number, result in results:
        print(f'{number} mocked {result}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
