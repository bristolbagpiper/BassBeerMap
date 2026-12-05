"""Evidence handoff for an exact PDF postcode hold."""
import re
from datetime import date

from venue_review_cases import safe_text, source_link


def postcode_instructions(case, owner, token, repository):
    detail = case['detail']
    incoming = detail['observation']['postcode']
    return [
        'Verify the complete postal address for these same premises.',
        f"- Published postcode `{detail['published_postcode']}`",
        f"- Incoming PDF postcode `{incoming}` {source_link(detail['source_url'])}",
        f"- Competing postcode `{detail['reference_postcode']}` {source_link(detail['reference_source_url'])}",
        '', 'Use a named-premises postal-address source, such as the official operator or a postal address record. '
        'Compare the venue name, street and full postcode with all three values above. The map point alone '
        'cannot establish a postal address.', '',
        'If the source confirms the incoming postcode for the same premises, record the full address:',
        f'`/review-venue {token} postcode incoming <HTTPS evidence URL> <full confirmed address>`',
        'If the named-address evidence supports another postcode, record the verified address and request a source correction:',
        f'`/review-venue {token} postcode source-correction <HTTPS evidence URL> <full confirmed address>`',
        '', f'{owner} owns the manual follow-through. The workflow acknowledges the decision here. '
        'The published listing and pin stay in place through the evidence check and staged review. '
        f'See [the held postcode procedure](https://github.com/{repository}/blob/main/INGESTION.md#review-a-held-pdf-postcode).',
    ]


def postcode_decision(text, case, owner, repository):
    """Acknowledge an owner-recorded finding and identify the exact apply input."""
    parts = text.split(maxsplit=3)
    if len(parts) != 4 or parts[0] != 'postcode' or parts[1] not in {'incoming', 'source-correction'}:
        raise ValueError('Use the postcode incoming or source-correction command from this case')
    _, outcome, url, address = parts
    link = source_link(url)
    if not link or len(address) > 450:
        raise ValueError('Provide an HTTPS named-address evidence URL and the full address')
    detail = case['detail']
    incoming = detail['observation']['postcode']
    # A decision needs a street/venue address and an explicit UK postcode,
    # rather than an unsupported one-word instruction to release the hold.
    match = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})[. ]*$', address, re.I)
    if not match or len(re.findall(r'[\w-]+', address[:match.start()])) < 2:
        raise ValueError('Supply the complete named-premises address ending in its full postcode')
    confirmed = ' '.join(match.groups()).upper()
    if (confirmed.replace(' ', '') == incoming.replace(' ', '').upper()) != (outcome == 'incoming'):
        raise ValueError('The confirmed postcode and the selected decision disagree')

    finding = f'Owner finding recorded for this evidence. {safe_text(address)} {link}'
    if outcome == 'source-correction':
        return (f'{finding}\n\n{owner} owns the request to the National Bass Directory to correct the source row. '
                f"Keep the hold, published `{detail['published_postcode']}` listing and pin until a corrected PDF "
                'has passed import validation and live readback. Keep this case open during that check.')

    previous = case['entry']['current_key']
    instructions = f'https://github.com/{repository}/blob/main/INGESTION.md#review-a-held-pdf-postcode'
    return (f"{finding}\n\n{owner} owns the checked apply for `{case['venue_id']}`. "
            f"Use the exact incoming key `{detail['venue_key']}` and the currently published key `{previous}`. "
            f"Record `reference_postcode` as `{incoming}`, `reviewed_by` as `{owner}`, and the evidence date "
            f"and full address in the reviewed alias (decision recorded {date.today().isoformat()}). "
            f'Follow the [staged same-PDF apply]({instructions}) with the evidence and this comment as provenance. '
            'Keep the case open until the public release shows the confirmed postcode on the same venue ID and unchanged pin.')
