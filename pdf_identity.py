"""Plan identity changes based on source observations and the published registry."""
import re
from collections import defaultdict

from build_coordinate_verification import venue_key


def normal(value):
    return ' '.join(str(value or '').casefold().split())


def compact(value):
    return ''.join(normal(value).split())


def stated_alias(source, previous):
    # A parenthesis alone can mark a separate branch or club. Require the new
    # PDF to give the same text as an explicit alternative name in its notes.
    match = re.fullmatch(r'(.+?)\s+\(([^()]+)\)', previous.get('pub_name', ''))
    if not match or normal(match[1]) != normal(source['pub_name']):
        return None
    notes = re.findall(r'(?:^|[.;])\s*(?:aka|also known as)\s+([^;.,]+)', source.get('notes', ''), re.I)
    return match[2] if any(normal(note) == normal(match[2]) for note in notes) else None


def identity_comparison(source, old):
    same_country = normal(old.get('country')) == normal(source['country'])
    same_area = normal(old.get('area')) == normal(source['area'])
    same_place = bool(source['place_name']) and compact(old.get('place_name')) == compact(source['place_name'])
    same_name = normal(old.get('pub_name')) == normal(source['pub_name'])
    alias = stated_alias(source, old)
    same_postcode = bool(source['postcode']) and compact(old.get('postcode')) == compact(source['postcode'])
    name_match = same_name or alias is not None
    # Outside a full postcode, name and locality must agree. Neither a name
    # alone nor two rows sharing an active postcode establish identity.
    plausible = ((same_country or not old.get('country'))
                 and (same_place and (name_match or same_postcode) or name_match and same_postcode))
    equivalent = bool(same_country and same_area and same_place and same_postcode and name_match)
    conflicting_postcode = bool(same_country and same_place and name_match and not same_postcode)
    return plausible, equivalent, conflicting_postcode, alias


def connected_disputes(edges):
    by_venue = defaultdict(set)
    for key, identifiers in edges.items():
        for identifier in identifiers:
            by_venue[identifier].add(key)
    remaining = set(edges)
    while remaining:
        start = min(remaining)
        keys, identifiers = set(), set()
        pending = {start}
        while pending:
            key = pending.pop()
            keys.add(key)
            for identifier in edges[key] - identifiers:
                identifiers.add(identifier)
                pending.update(by_venue[identifier] - keys)
        remaining.difference_update(keys)
        yield sorted(keys), sorted(identifiers)


def plan_identity_changes(groups, venues, previous, bound, *, projected=(), forced=None):
    """Only a one-to-one equivalent source and published identity can auto-link."""
    bound_keys = defaultdict(set)
    for key, identifier in bound.items():
        bound_keys[identifier].add(key)

    edges = {key: set(identifiers) for key, identifiers in (forced or {}).items()}
    for identifier, keys in bound_keys.items():
        if keys & (forced or {}).keys() or (identifier not in projected and len(keys) > 1):
            for key in keys:
                edges.setdefault(key, set()).add(identifier)
    equivalent = {}
    for key, group in groups.items():
        if key in bound:
            continue
        source = group[0]
        for identifier, entry in venues.items():
            if identifier in projected:
                continue
            old = previous.get(identifier, entry['listing'])
            plausible, same, conflicting_postcode, alias = identity_comparison(source, old)
            established = bound_keys.get(identifier, ())
            relevant = plausible and (not established or same or conflicting_postcode)
            if not relevant and not any(
                    possible and (not established or equal or conflict)
                    for possible, equal, conflict, _ in (identity_comparison(row, old) for row in group[1:])):
                continue
            edges.setdefault(key, set()).add(identifier)
            for established_key in established:
                edges.setdefault(established_key, set()).add(identifier)
            # A key-scoped postal address cannot follow an inferred alias.
            address = entry.get('reviewed_postal_address')
            if (same and identifier in previous and all(row == source for row in group)
                    and (not address or address['venue_key'] == key)):
                equivalent[key, identifier] = alias

    auto, holds = {}, []
    for keys, identifiers in connected_disputes(edges):
        key, identifier = keys[0], identifiers[0]
        if len(keys) == len(identifiers) == 1 and key not in (forced or {}) and (key, identifier) in equivalent:
            review = {'kind': 'pdf_equivalence', 'source_key': key, 'previous_key': venue_key(previous[identifier]),
                      'reference_postcode': groups[key][0]['postcode'], 'preserve_premises_review': True,
                      'observations': groups[key]}
            alias = equivalent[key, identifier]
            if alias:
                review['search_aliases'] = [alias]
            auto[key] = (identifier, review)
        else:
            holds.append((keys, identifiers))
    return auto, holds
