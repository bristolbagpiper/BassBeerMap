"""Rehearse fictional Maps replies in memory or opt into a no-dispatch interpreter smoke."""

import argparse
from copy import deepcopy
import json
from pathlib import Path

from hermes_owner_decisions import hermes_interpreter
from hermes_owner_interpreter import InterpreterFailure, check_maps_intent


PIN = {'action': 'maps-ai-retain', 'field': 'maps_point'}
ALL = {'action': 'maps-ai-retain', 'field': 'all'}
PIN_REPLY = 'I’ve checked Google and the pin is definitely in the right place'
ALL_REPLY = 'I checked the lot and the whole entry is spot on, nothing needs changing'
PAIR_REPLY = 'I checked both, they are the same pub.'
POSTCODE_ONLY = {'action': 'maps-ai-postcode'}
POSTCODE_REPLY = "I've checked Google. The pin is absolutely fine, but the postcode needs changing to DE1 2DG."
POSTCODE_BEFORE = 'DE1 2DH'
POSTCODE_AFTER = 'DE1 2DG'


def boot_postcode_case(case):
    from tests import test_direct_owner as fixture

    case.location['directions_address'] = {'street': fixture.NEW_STREET, 'postcode': POSTCODE_BEFORE}
    case.binding = case.case[1] = fixture.signatures(case.row, case.location)['binding_signature']
    return case.boot()


def postcode_rehearsal(model):
    from unittest.mock import patch
    from tests import test_direct_owner as fixture
    from tests.test_maps_interpretation import Channel

    case = fixture.DirectOwnerTests()
    case.setUp()
    original = boot_postcode_case(case)
    work, api = case.workflow, case.api
    before = deepcopy((work.bundle, work.registry))
    channel = Channel(work, api)
    event = channel.event(POSTCODE_REPLY)
    if channel.intake(event) != 'interpretation-pending':
        raise AssertionError('The fictional postcode reply was not queued')
    result = channel.collect(model, only=fixture.ISSUE)
    if result != [{'issue': fixture.ISSUE, 'state': 'submitted'}] or len(channel.sent) != 1:
        raise AssertionError('The fictional postcode reply did not produce one dispatch')
    checked = dict(street=fixture.NEW_STREET, postcode=POSTCODE_AFTER, cid='1132', named_place='b' * 64)
    with patch('bass_maps_owner.assess_address', return_value=(checked, None)) as assess:
        first = channel.deliver()
    if first != 'owner-question':
        raise AssertionError('The real interpreter output did not produce a checked postcode proposal')
    assess.assert_called_once()
    state = case.latest()
    proposal = state['question']['proposal']
    receipt = api.comments[fixture.ISSUE][-1]['body']
    expected = (f'{fixture.NEW_STREET}, {POSTCODE_BEFORE}', f'{fixture.NEW_STREET}, {POSTCODE_AFTER}',
                event['comment']['html_url'], 'The saved pin and directory postcode stay as published.',
                'No directory change made.')
    if (not state['question']['maps_ai'].get('postcode_only')
            or (proposal['street'], proposal['postcode']) != (fixture.NEW_STREET, POSTCODE_AFTER)
            or not all(value in receipt for value in expected) or original['fields'] != state['fields']
            or state.get('last_owner_disposition') or api.issues[fixture.ISSUE]['state'] != 'open'
            or before != (work.bundle, work.registry)):
        raise AssertionError('The proposal must show the original and proposed address and preserve the listing')
    writes = deepcopy(api.mutations)
    replay = channel.deliver()
    if replay != 'interpretation-recorded' or writes != api.mutations:
        raise AssertionError('Postcode proposal replay was not quiet')
    return {'scenario': 'postcode-proposal', 'consumer': first, 'replay': replay,
            'receipt_verified': True, 'directory_mutation': False}


def rehearsal(inventory=None, model=None):
    from bass_maps_direct import identity_check_pending
    from bass_maps_followthrough import read_journal
    from bass_maps_owner import context
    from bass_pin_review import DUPLICATE
    from directory_release import read_json
    from tests.rehearse_direct_owner import ROOT, ReplyApi, fixture_workflow
    from tests.test_maps_interpretation import Channel

    if inventory:
        issues, comments, number = inventory
        api = ReplyApi(issues, comments, number)
        workflow = fixture_workflow(api, read_json(ROOT / 'directory-release.json'),
                                    read_json(ROOT / 'venue-registry.json'))
    else:
        from tests import test_direct_owner as fixture

        case = fixture.DirectOwnerTests()
        case.setUp()
        case.boot(scheduled=True)
        api, workflow, number = case.api, case.workflow, fixture.ISSUE
    before = deepcopy((workflow.bundle, workflow.registry))
    channel = Channel(workflow, api)
    issue = api.issues[number]
    pair = DUPLICATE.search(issue['body'])
    found = context(workflow, number) if not pair else None
    if not found and not pair:
        raise AssertionError('The selected snapshot is not a current open Maps investigation')
    scenario, text, typed = ('duplicate-options', PAIR_REPLY, {'action': 'maps-ai-pair'}) if pair else (
        'pin-retention', PIN_REPLY, PIN)
    event = channel.event(text)
    if channel.intake(event) != 'interpretation-pending':
        raise AssertionError('The fictional issue_comment was not queued')
    result = channel.collect(model or (lambda prompt: typed if prompt['owner_reply'] == text else None), only=number)
    if result != [{'issue': number, 'state': 'submitted'}] or len(channel.sent) != 1:
        raise AssertionError('The producer did not construct exactly one offline dispatch')
    first = channel.deliver()
    comments = api.comments[number]
    writes = deepcopy(api.mutations)
    replay = channel.deliver()
    if replay != 'interpretation-recorded' or writes != api.mutations:
        raise AssertionError('Replay did not preserve the original disposition')
    if before != (workflow.bundle, workflow.registry):
        raise AssertionError('The simulated directory changed')
    identity_open = False
    if pair:
        if (first != 'duplicate-options' or issue['state'] != 'open'
                or not all(venue in comments[-1]['body'] for venue in pair.groups())
                or event['comment']['html_url'] not in comments[-1]['body']):
            raise AssertionError('Both duplicate options and the original reply must be present')
        choice = channel.event(f'Keep listing {pair[1]} as the survivor')
        if (channel.intake(choice) != 'duplicate-confirmed' or issue['state'] != 'open'
                or before != (workflow.bundle, workflow.registry)):
            raise AssertionError('The recorded preference must preserve both listings and the open issue')
    else:
        old = found[1]
        state = read_journal(issue, comments, old['venue'])
        retained = [comment for comment in comments if 'Before and after are identical' in comment['body']
                    and event['comment']['html_url'] in comment['body']]
        expected_state = 'closed' if first == 'closed' else 'open'
        if (first not in ('closed', 'publisher_review', 'owner_question') or issue['state'] != expected_state
                or state['fields'] != dict(old['fields'], maps_point='owner_retained') or len(retained) != 1):
            raise AssertionError('Only the saved pin should be retained')
        identity_open = identity_check_pending(old, {'maps_point'})
        if identity_open and (expected_state != 'open' or 'maps_name' not in state['direct_decision']['remaining']
                              or state.get('investigation') != old.get('investigation')
                              or 'identity check incomplete' not in retained[0]['body']):
            raise AssertionError('The separate failed business identity check must stay open')
        if first == 'closed' and ('GitHub readback verified closure as completed' not in comments[-1]['body']
                                  or issue.get('state_reason') != 'completed'):
            raise AssertionError('The issue closure should be verified separately')
    result = {'scenario': scenario, 'consumer': first, 'replay': replay,
              'receipt_verified': True, 'directory_mutation': False}
    if identity_open:
        result['identity_check'] = 'open'
    return result


def smoke(home, python, packages):
    facts = {'published': ['Example Arms', 'Exampleton', 'AB1 1XY', '15 Sample Road, AB1 1XY',
                           '51.5, -0.1', 'Directory search'], 'conflicts': ['postal_directions'], 'proposal': None}
    examples = (
        ('pin', 'maps-named', PIN_REPLY, facts, PIN),
        ('full', 'maps-named', ALL_REPLY, facts, ALL),
        ('mixed', 'maps-named', 'Pin is fine but the postcode is wrong', facts, {'action': 'maps-ai-clarify'}),
        ('pair', 'maps-pair', PAIR_REPLY,
         {'options': [['Example Arms', 'Exampleton', 'AB1 1XY'], ['Sample Arms', 'Exampleton', 'AB1 1XY']]},
         {'action': 'maps-ai-pair'}),
    )
    results = []
    for name, kind, reply, case, expected in examples:
        prompt = dict(kind=kind, owner_reply=reply, case=case)
        try:
            actual = check_maps_intent(hermes_interpreter(home, python, prompt, site_packages=packages), model=True)
            results.append({'scenario': name, 'matched': actual == expected})
        except (InterpreterFailure, ValueError):
            results.append({'scenario': name, 'matched': False, 'state': 'interpreter-held'})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--real-interpreter', action='store_true')
    modes.add_argument('--real-end-to-end', action='store_true')
    modes.add_argument('--real-postcode-end-to-end', action='store_true')
    parser.add_argument('--hermes-home', type=Path)
    parser.add_argument('--hermes-python', type=Path)
    parser.add_argument('--hermes-site-packages', type=Path)
    parser.add_argument('--issues', type=Path)
    parser.add_argument('--comments', type=Path)
    parser.add_argument('--issue', type=int)
    args = parser.parse_args()
    snapshot = (args.issues, args.comments, args.issue)
    if args.real_interpreter or args.real_end_to_end or args.real_postcode_end_to_end:
        if any(item is not None for item in snapshot):
            parser.error('Real interpreter rehearsals use only the fixed fictional inventory')
        if not args.hermes_home or not args.hermes_python:
            parser.error('The opt-in smoke needs the existing Hermes home and Python paths')
        if args.real_end_to_end or args.real_postcode_end_to_end:
            fixed_reply = POSTCODE_REPLY if args.real_postcode_end_to_end else PIN_REPLY

            def interpret(prompt):
                if prompt['kind'] != 'maps-named' or prompt['owner_reply'] != fixed_reply:
                    raise AssertionError('The real end-to-end rehearsal only accepts its fixed fictional reply')
                return hermes_interpreter(args.hermes_home.absolute(), args.hermes_python, prompt,
                                          site_packages=args.hermes_site_packages)

            result = postcode_rehearsal(interpret) if args.real_postcode_end_to_end else rehearsal(model=interpret)
            print(json.dumps(result))
            return 0
        results = smoke(args.hermes_home.absolute(), args.hermes_python, args.hermes_site_packages)
        print(json.dumps(results))
        return int(not all(item['matched'] for item in results))
    if any((args.hermes_home, args.hermes_python, args.hermes_site_packages)):
        parser.error('Runtime paths are only used with the opt-in smoke')
    if any(item is not None for item in snapshot):
        if not all(snapshot):
            parser.error('Supply --issues, --comments and --issue together')
        from tests.rehearse_maps_inventory import load_fixture

        issues, comments = load_fixture(args.issues, args.comments)
        print(json.dumps(rehearsal((issues, comments, args.issue))))
    else:
        print(json.dumps(rehearsal()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
