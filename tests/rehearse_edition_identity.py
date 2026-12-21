"""Rehearse a reprint with the current PDF's rows and different exact bytes."""
import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch

from convert_pdf_to_csv import PdfReader, parse_pdf_rows
from directory_release import RELEASE_FILES, read_json
from tests.rehearse_venue_survivor import ROOT, import_again
from venue_owner_survivor import PDF, copy_inputs, require, validate_candidate


def rehearse(work):
    baseline = work / 'baseline'
    copy_inputs(ROOT, baseline)
    registry = read_json(baseline / 'venue-registry.json')
    original = (baseline / PDF).read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    applied = registry.get('pdf_postcode_corrections', {})
    require(applied and all(record['pdf_sha256'] == digest for record in applied.values()),
            'The current release needs an applied correction bound to its PDF for this rehearsal')

    reprint = work / 'reprint.pdf'
    reprint.write_bytes(original + b'\n')
    require(hashlib.sha256(reprint.read_bytes()).hexdigest() != digest, 'The reprint digest must change')
    require(parse_pdf_rows(PdfReader(str(reprint))) == parse_pdf_rows(PdfReader(str(baseline / PDF))),
            'The reprint changed the extracted observations')
    staged = import_again(baseline, work / 'staged', reprint)
    validate_candidate(staged)
    updated = read_json(staged / 'venue-registry.json')
    holds = updated.get('pdf_identity_holds', {})
    require(not updated.get('pdf_postcode_corrections'), 'The old exact correction is still active')
    history = updated.get('pdf_postcode_correction_history', {})
    require(all(history.get(key) == record for key, record in applied.items()),
            'The reprint did not retain the applied correction as historical address evidence')
    expected = set(registry.get('pdf_identity_holds', {})) | set(applied)
    require(set(holds) == expected, 'The reprint raised an unexpected identity hold or missed an expected hold')
    for key, correction in applied.items():
        hold = holds[key]
        require(hold['observations'] == {key: [correction['observation']]}
                and set(hold['candidates']) == {correction['venue_id']}
                and hold['candidates'][correction['venue_id']]['published'],
                f'The reprint hold did not isolate the applied correction for {key}')
    for name in RELEASE_FILES:
        if name not in (PDF, 'venue-registry.json', 'location-review.json'):
            require((staged / name).read_bytes() == (baseline / name).read_bytes(), f'The reprint changed {name}')
    require((staged / PDF).read_bytes() == reprint.read_bytes(), 'Staging changed the exact reprint bytes')

    replay = import_again(staged, work / 'cached-replay')
    validate_candidate(replay)
    for name in RELEASE_FILES:
        require((replay / name).read_bytes() == (staged / name).read_bytes(), f'Cached reprint changed {name}')
    print(f'Reprint held {len(applied)} applied postcode correction(s). Published listings and locations matched, '
          'and every staged file replayed byte for byte offline.')


if __name__ == '__main__':
    with (tempfile.TemporaryDirectory(prefix='bass-edition-reprint-') as directory,
          patch('socket.getaddrinfo', side_effect=AssertionError('Offline rehearsal cannot resolve network names')),
          patch('socket.socket', side_effect=AssertionError('Offline rehearsal cannot open sockets'))):
        rehearse(Path(directory))
