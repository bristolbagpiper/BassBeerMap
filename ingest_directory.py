"""Stage and gate a PDF directory import; never write production files here."""
import argparse
import hashlib
import json
import shutil
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.request import Request, urlopen

from coordinate_sources import resolve_new_pin
from directory_release import (REDIRECTS, active_evidence, bootstrap_registry, direct_postcode_lookups,
                               evidence_valid, read_json, read_rows, reconcile,
                               validate_pdf_listings, validate_release, write_json, write_release, venue_key)
from build_change_report import build_report
from build_coordinate_review_queue import build_queue
import csv


class _MissingPublishedPostcodeCoordinates(ValueError):
    def __init__(self, postcodes):
        self.report_message = 'Published postcodes have no saved coordinates: ' + ', '.join(sorted(postcodes))
        super().__init__(self.report_message)


def postcode_coordinates(rows, existing, overrides=None, *, registry=None, cached_only=False, direct_postcodes=None):
    """Resolve centres, adding directly fetched redirect keys to the supplied provenance set."""
    overrides = overrides or {}
    if direct_postcodes is None:
        direct_postcodes = set()
    venues = (registry or {}).get('venues', {})
    lookups = {row['postcode']: row['postcode'] for row in rows}
    redirects = {code: item['postcode'] for code, item in overrides.items()
                 if item.get('postcode') and item['postcode'] != code}
    # A saved centre under the printed postcode may have come from its alias.
    # Use either only when every published user of that code has the same
    # venue-scoped discrepancy. Otherwise look up the printed code afresh.
    unsafe = set()
    for row in rows:
        code = row['postcode']
        if code not in redirects:
            continue
        entry = venues.get(row.get('venue_id'), {})
        pin = entry.get('verified_pin') or {}
        issue = pin.get('metadata_issue') or {}
        supporting = [item for item in active_evidence(pin) if item.get('reference_postcode') == redirects[code]]
        if (entry.get('current_key') != venue_key(row) or issue.get('field') != 'postcode'
                or issue.get('listed') != code or issue.get('reference') != redirects[code]
                or not issue.get('source_url') or not evidence_valid(dict(pin, evidence=supporting), allow_expired=True)):
            unsafe.add(code)
    for code in (lookups.keys() & redirects.keys()) - unsafe:
        if redirects[code] not in redirects:
            lookups[code] = redirects[code]
    coordinates = {code: point for code, point in existing.items() if code not in unsafe or code in direct_postcodes}
    if cached_only:
        missing = lookups.keys() - coordinates.keys()
        if missing:
            raise _MissingPublishedPostcodeCoordinates(missing)
        return {postcode: coordinates[postcode] for postcode in lookups}
    for code, item in overrides.items():
        if code not in redirects and item.get('lat') is not None and item.get('lng') is not None:
            coordinates.setdefault(code, {axis: item[axis] for axis in ('lat', 'lng')})
    missing = sorted({query for postcode, query in lookups.items() if postcode not in coordinates} - coordinates.keys())
    for offset in range(0, len(missing), 100):
        batch = missing[offset:offset + 100]
        request = Request('https://api.postcodes.io/postcodes',
                          data=json.dumps({'postcodes': batch}).encode(),
                          headers={'Content-Type': 'application/json', 'User-Agent': 'BassBeerMapBot/1.0'})
        with urlopen(request, timeout=30) as response:
            results = json.load(response)['result']
        for result in results:
            value = result.get('result') or {}
            query = result['query']
            if query in batch and value.get('latitude') is not None and value.get('longitude') is not None:
                coordinates[query] = {'lat': value['latitude'], 'lng': value['longitude']}
                if query in unsafe:
                    direct_postcodes.add(query)
    return {postcode: coordinates[postcode] if postcode in coordinates else coordinates[query]
            for postcode, query in lookups.items() if postcode in coordinates or query in coordinates}


def stage_import(candidate, root, staging, check_sources=True, source_pdf=None, google=False, *,
                 cached_postcodes_only=False):
    root, staging = Path(root), Path(staging)
    staging.mkdir(parents=True, exist_ok=True)
    report = {'valid': False, 'errors': [], 'source_warnings': []}
    try:
        raw = read_rows(candidate)
        source_csv = staging / 'source-observations.csv'
        if Path(candidate).resolve() != source_csv.resolve():
            shutil.copyfile(candidate, source_csv)
        previous = read_rows(root / 'pubs.csv')
        decisions = read_json(root / 'ingestion-decisions.json', {})
        previous_registry = bootstrap_registry(root)
        pdf = Path(source_pdf) if source_pdf else root / 'latest-bass-directory.pdf'
        pdf_sha256 = (hashlib.sha256(pdf.read_bytes()).hexdigest()
                      if pdf.exists() and (previous_registry.get(REDIRECTS)
                                           or decisions.get('pdf_postcode_corrections')) else None)
        rows, registry, reconciliation = reconcile(raw, previous_registry, decisions, previous, pdf_sha256=pdf_sha256)
        write_json(staging / 'reconciliation-report.json', reconciliation)
        if reconciliation['errors']:
            report['errors'].extend(reconciliation['errors'])
            return report
        metadata = read_json(root / 'candidate-directory-meta.json', read_json(root / 'directory-meta.json', {}))
        if pdf.exists():
            report['errors'].extend(validate_pdf_listings(pdf, raw, metadata))
            if report['errors']:
                return report
        # Validate listing content before spending time on external enrichment.
        from validate_csv import validate, validate_source
        _, errors, _ = validate_source(previous, raw)
        if errors:
            report['errors'].extend(errors)
            return report
        valid, errors, _ = validate(previous, rows)
        if not valid:
            report['errors'].extend(errors)
            return report
        saved_postcodes = read_json(root / 'pub-coordinates.json', {'coordinates': {}})
        direct_postcodes = direct_postcode_lookups(saved_postcodes)
        coordinates = postcode_coordinates(rows, saved_postcodes['coordinates'],
                                           read_json(root / 'postcode-overrides.json', {}), registry=registry,
                                           cached_only=cached_postcodes_only, direct_postcodes=direct_postcodes)
        held = {item['venue_id'] for item in reconciliation['pdf_duplicates'].values()
                if item['disposition'] == 'retained'}
        held.update(identifier for item in reconciliation['pdf_duplicates'].values()
                    for identifier in item.get('also_retained_venue_ids', []))
        held.update(item['venue_id'] for item in reconciliation['pdf_postcode_holds'].values())
        held.update(identifier for item in reconciliation['pdf_identity_holds'].values()
                    for identifier, record in item['candidates'].items() if record['published'])
        if check_sources:
            for row in rows:
                entry = registry['venues'][row['venue_id']]
                # Accepted and disputed pins are never replaced by discovery.
                if row['venue_id'] in held or entry.get('verified_pin'):
                    continue
                attempt = {}
                pin = None
                try:
                    centre = coordinates.get(row['postcode'])
                    pin = resolve_new_pin(row, attempt, centre=centre)
                except Exception as error:
                    attempt['error'] = type(error).__name__
                    report['source_warnings'].append(f'{venue_key(row)}: location lookup unavailable: {type(error).__name__}')
                if pin:
                    entry['verified_pin'] = pin
                elif coordinates.get(row['postcode']):
                    # Keep CAMRA discovery in the import run so unresolved
                    # venues do not wait for the weekly research rotation.
                    from research_locations import discover
                    try:
                        proposals, coverage = discover(row, coordinates[row['postcode']])
                        entry['location_research'] = dict(
                            checked_at=date.today().isoformat(),
                            status='candidates_found' if proposals else 'no_candidate',
                            proposals=proposals, coverage=coverage)
                    except Exception as error:
                        previous_research = entry.get('location_research', {})
                        entry['location_research'] = dict(
                            previous_research,
                            checked_at=date.today().isoformat(),
                            status='unavailable', error=type(error).__name__)
                        report['source_warnings'].append(
                            f'{venue_key(row)}: CAMRA discovery unavailable ({type(error).__name__})')
                for warning in attempt.get('source_warnings', []):
                    report['source_warnings'].append(f'{venue_key(row)}: {warning}')
                entry['verification_attempt'] = attempt
        if google and check_sources:
            from google_listings import check_google
            report['google_checks'] = check_google([row for row in rows if row['venue_id'] not in held],
                                                  registry, previous, previous_registry=previous_registry)
        try:
            ledger = write_release(staging, rows, registry, metadata, coordinates, source_root=root,
                                   direct_postcodes=direct_postcodes)
        except ValueError as error:
            if not any(error.args == (f'{venue_key(row)}: no usable postcode location',) for row in rows):
                raise
            report['errors'].append('A published venue has no usable postcode location')
            return report
        if pdf.exists():
            shutil.copyfile(pdf, staging / 'latest-bass-directory.pdf')
        change_report = build_report(previous, rows)
        write_json(staging / 'change-report.json', change_report)
        verified = {k: r for k, r in ledger['records'].items() if r['display_precision'] == 'venue'}
        queue = build_queue(rows, verified, {})
        with (staging / 'coordinate-review-queue.csv').open('w', encoding='utf-8', newline='') as handle:
            from build_coordinate_review_queue import FIELDS
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(queue)
        report['errors'].extend(validate_release(staging, root))
        report['summary'] = dict(change_report['summary'], accepted_reference_points=len(verified), postcode_fallbacks=len(queue), premises_counts=ledger['premises_counts'])
        report['summary']['pdf_duplicates'] = dict(Counter(item['disposition'] for item in reconciliation['pdf_duplicates'].values()))
        report['summary']['pdf_identity_holds'] = len(reconciliation['pdf_identity_holds'])
        report['summary']['pdf_equivalences'] = len(reconciliation['pdf_equivalences'])
        report['valid'] = not report['errors']
        return report
    except _MissingPublishedPostcodeCoordinates as error:
        report['errors'].append(error.report_message)
        return report
    except Exception:
        report['errors'].append('Directory import failed while staging the candidate')
        return report
    finally:
        write_json(staging / 'validation-report.json', report)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('candidate')
    parser.add_argument('--root', type=Path, default=Path('.'))
    parser.add_argument('--staging', type=Path, default=Path('candidate-release'))
    parser.add_argument('--source-pdf', type=Path, help='Exact selected PDF to validate and include in the candidate release.')
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--google', action='store_true', help='Check a bounded set of changed or unresolved business listings')
    args = parser.parse_args(argv)
    report = stage_import(args.candidate, args.root, args.staging, not args.offline, args.source_pdf, args.google)
    summary = report.get('summary', {})
    print(json.dumps({
        'valid': report['valid'] is True,
        'error_count': len(report['errors']),
        'source_warning_count': len(report['source_warnings']),
        **{key: summary[key] for key in ('candidate_listing_count', 'added_count', 'removed_count', 'updated_count')
           if type(summary.get(key)) is int},
    }, indent=2))
    return int(not report['valid'])


if __name__ == '__main__':
    raise SystemExit(main())
