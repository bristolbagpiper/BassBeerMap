"""Bounded investigation attempts. Scheduling state is never decision authority."""

from datetime import date, timedelta

from bass_maps_case_evidence import references
from bass_maps_cases import HEX, digest, matches, signatures


MAX_ATTEMPTS = 3
OUTCOMES = {'ambiguous', 'partial', 'conflict', 'technical', 'unavailable', 'duplicate'}


def evidence_scope(row, location, entry):
    """Only inputs that can change the comparison, independent of the PDF/run clock."""
    binding = signatures(row, location)['binding_signature']
    return digest([binding, location.get('directions_address'), location.get('google_listing'),
                   [location.get(key) for key in ('lat', 'lng', 'precision', 'premises_precision', 'visitor_hint')],
                   [item[:4] for item in references(entry, row)],
                   (entry.get('reviewed_postal_address') or {}).get('sources')])


def retry_record(history, scope):
    for record in reversed(history):
        if record.get('scope') == scope:
            if (set(record) != {'scope', 'day', 'attempts', 'outcome'}
                    or not matches(scope, HEX) or type(record['attempts']) is not int
                    or not 1 <= record['attempts'] <= MAX_ATTEMPTS or record['outcome'] not in OUTCOMES
                    or date.fromisoformat(record['day']).isoformat() != record['day']):
                raise ValueError('invalid_investigation_retry')
            return record
    return None


def next_day(record):
    return date.fromisoformat(record['day']) + timedelta(days=1)


def due(record, day):
    return not record or (record['attempts'] < MAX_ATTEMPTS and next_day(record) <= day)


def advance(record, scope, day, outcome):
    if outcome not in OUTCOMES or not due(record, day):
        return record
    return dict(scope=scope, day=day.isoformat(), attempts=(record['attempts'] if record else 0) + 1,
                outcome=outcome)


def journal_retry(states, scope):
    return retry_record([state['investigation'] for state in states if state.get('investigation')], scope)


def next_step(record):
    if record['attempts'] < MAX_ATTEMPTS:
        return f'The next publisher check is eligible from {next_day(record)} UTC.'
    if record['outcome'] == 'technical':
        return ('The technical retry limit was reached. The publisher can make a targeted check after the provider '
                'or browser fault is resolved. A material change in the recorded evidence also resumes review.')
    return ('Waiting for new evidence. The publisher can reassess when the recorded premises evidence changes '
            'or a targeted check supplies new evidence.')
