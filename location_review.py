"""Persist unresolved locations and their lifecycle independently of notifications."""
import copy
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from build_place_review_queue import digest, signatures
from urllib.parse import urlsplit

from directory_release import active_evidence, premises_review_valid, premises_review_valid_for_listing
from owner_location_review import classify_review, current_confirmation, google_finding_assessment, pending_building_review


GOOGLE_COVERAGE_ISSUE = 'Google comparison coverage is incomplete; untested, stale or inconclusive pubs remain'
GOOGLE_STALE_STATUS_ISSUE = 'Google comparison status is missing or stale; rerun the daily map audit'
GOOGLE_CONFIGURATION_ISSUE = 'Google comparison is not configured; no live Google checks ran this time'
PDF_DUPLICATE_PREFIX = 'pdf-duplicate:'
PDF_POSTCODE_PREFIX = 'pdf-postcode:'
PDF_IDENTITY_PREFIX = 'pdf-identity:'


def pending_pdf_duplicates(registry):
    reviews = {}
    for key, item in registry.get('pdf_duplicates', {}).items():
        disposition = item['disposition']
        if disposition in ('retained', 'withheld'):
            review = {'observations': item['observations'], 'disposition': disposition}
            if disposition == 'retained':
                review['published'] = {field: registry['venues'][item['venue_id']]['listing'][field]
                                       for field in item['observations'][0]}
                if item.get('also_retained_venue_ids'):
                    review['also_retained'] = [registry['venues'][identifier]['listing']
                                               for identifier in item['also_retained_venue_ids']]
            reviews[key] = review
    return reviews


def pending_pdf_postcodes(registry):
    reviews = {}
    for key, hold in registry.get('pdf_postcode_holds', {}).items():
        approval = hold['approval']
        identifier = hold['venue_id']
        reviews[key] = {'venue_id': identifier, 'observation': approval['observation'],
                        'published_postcode': registry['venues'][identifier]['listing']['postcode'],
                        'reference_postcode': approval['reference_postcode'],
                        'reference_source_url': approval['reference_source_url'], 'source_url': approval['source_url']}
    return reviews


def pending_pdf_identities(registry):
    return registry.get('pdf_identity_holds', {})


def postcode_issue_reviewed(issue, pin, pub_name, row=None):
    """Recognise the owner's decision or documented addresses for the same premises."""
    if row and premises_review_valid(row, pin):
        premises = pin['premises_review']
        address = premises.get('postal_address') or {}
        sources = address.get('sources') or []
        if (premises['precision'] in ('building', 'site') and address.get('listed') == row.get('postcode') == issue.get('listed')
                and address.get('reference') == issue.get('reference') and address.get('source_url') == issue.get('source_url')
                and isinstance(sources, list) and len({urlsplit(u).hostname for u in sources if u in premises['sources']}) >= 2):
            return True
    review = issue.get('owner_review') or {}
    compact = lambda value: str(value or '').replace(' ', '').upper()
    return bool(review.get('checked_at') and review.get('reviewed_by') and review.get('owner_instruction')
                and review.get('pub_name') == pub_name
                and compact(review.get('listed')) == compact(issue.get('listed'))
                and compact(review.get('reference')) == compact(issue.get('reference'))
                and review.get('source_url') == issue.get('source_url')
                and review.get('approved_coordinate') == {key: pin.get(key) for key in ('lat', 'lng')})


def build_review(rows, registry, ledger):
    today = date.today().isoformat()
    records = copy.deepcopy(registry.get('location_review', {}).get('records', {}))
    for record in records.values():
        record['active'] = False
        record['unverified'] = False
    for row in rows:
        identifier = row['venue_id']
        entry = registry['venues'][identifier]
        pin = entry.get('verified_pin') or {}
        attempt = entry.get('verification_attempt') or {}
        unverified = ledger['records'][entry['current_key']]['display_precision'] != 'venue'
        reasons = []
        requested = pending_building_review(row, pin)
        if requested:
            reasons.append('Building comparison needs verification: ' + requested['reason'])
        if unverified:
            reasons.append(pin.get('review_reason') or attempt.get('reason') or 'Location has not yet been independently verified')
        issue = pin.get('metadata_issue') or {}
        if (issue.get('listed', '').replace(' ', '').upper() != issue.get('reference', '').replace(' ', '').upper()
                and not postcode_issue_reviewed(issue, pin, row['pub_name'], row)):
            reasons.append(f"Directory postcode {issue.get('listed')} conflicts with reference address {issue.get('reference')}")
        if attempt.get('status') == 'unavailable':
            reasons.append(f"Verification source unavailable: {attempt.get('reason', 'unknown error')}")
        if attempt.get('status') == 'manual_review' and not premises_review_valid_for_listing(row, entry):
            confirmation = current_confirmation(row, pin)
            dates = [e.get('checked_at', '') for e in active_evidence(pin)]
            if confirmation:
                dates.append(confirmation['checked_at'])
            latest = max(dates, default='')
            if latest and (date.today() - date.fromisoformat(latest)).days >= 180:
                reasons.append('Manual location evidence needs a fresh address/map check')
        independent = entry.get('independent_location_check', {})
        independent_current = (independent.get('pin') == {key: pin.get(key) for key in ('lat', 'lng')}
                               and independent.get('listing') == {key: row.get(key) for key in ('pub_name', 'postcode')})
        if independent_current:
            # FSA coordinate differences alone cannot invalidate accepted evidence.
            if independent.get('status') == 'unavailable':
                reasons.append('Independent FSA comparison unavailable; last accepted pin retained')
        trading = entry.get('trading_status_review') or {}
        trading_snapshot = {key: trading.get(key) for key in ('status', 'reason', 'evidence')}
        acknowledged = entry.get('acknowledged_trading_review') or {}
        trading_acknowledged = acknowledged.get('snapshot') == trading_snapshot
        if trading.get('status') == 'needs_review' and not trading_acknowledged:
            reasons.append('Trading status needs review: ' + trading.get('reason', 'conflicting opening or closure information'))
        google = entry.get('google_conflict') or {}
        if google:
            from google_listings import material_identity
            if google.get('anchor') == material_identity(row, entry) and google != (entry.get('acknowledged_google_conflict') or {}).get('snapshot'):
                reasons.append(f"Google {google['kind']} conflict: {google['detail']}")
            else:
                google = {}
        active = bool(reasons)
        if not active and not trading_acknowledged and identifier not in records:
            continue
        previous = records.get(identifier, {})
        history = previous.get('history', [])
        status = 'unverified' if unverified else 'review_needed' if active else 'resolved'
        if not history or history[-1]['status'] != status or history[-1]['reasons'] != reasons:
            history.append({'date': today, 'status': status, 'reasons': reasons})
        records[identifier] = dict(venue_id=identifier, pub_name=row['pub_name'], place_name=row['place_name'],
                                  postcode=row['postcode'], active=active, unverified=unverified,
                                  first_seen=previous.get('first_seen', today), status=status, reasons=reasons,
                                  last_checked=max([attempt.get('checked_at') or '', independent.get('checked_at', '') if independent_current else '', *[e.get('checked_at', '') for e in pin.get('evidence', [])]]) or None,
                                  source_checks=dict(attempt.get('sources', {}), **({'fsa_independent': dict(status=independent['status'], url=independent.get('reference', {}).get('url', ''))} if independent_current else {})),
                                  source_error=attempt.get('error'), reference=issue, history=history)
        records[identifier]['research'] = entry.get('location_research', {})
        if requested:
            records[identifier]['manual_review_request'] = copy.deepcopy(requested)
        else:
            records[identifier].pop('manual_review_request', None)
        records[identifier].update(classify_review(records[identifier]))
        if google:
            records[identifier]['google_conflict'] = dict(google)
            if not records[identifier]['manual_action_required']:
                records[identifier].update(manual_action_required=True, review_category='location_check',
                                           next_action=google['detail'])
        if trading:
            records[identifier]['trading_status_review'] = copy.deepcopy(trading)
        if trading_acknowledged and acknowledged.get('google_finding'):
            records[identifier]['acknowledged_google_trading_finding'] = copy.deepcopy(acknowledged['google_finding'])
    active_ids = {row['venue_id'] for row in rows}
    for identifier, record in records.items():
        if identifier not in active_ids and record.get('status') != 'removed':
            record.update(status='removed', reasons=['Venue removed from the current directory'])
            record['history'].append({'date': today, 'status': 'removed', 'reasons': record['reasons']})
    report = {'schema_version': 1, 'records': records,
              'unverified_count': sum(r['unverified'] for r in records.values()),
              'actionable_count': sum(r.get('manual_action_required', r['active']) and r['active'] for r in records.values()),
              'source_warning_count': sum(r.get('review_category') == 'source_warning' and r['active'] for r in records.values()),
              'active_count': sum(r['active'] for r in records.values())}
    duplicate_reviews = pending_pdf_duplicates(registry)
    if duplicate_reviews:
        report['pdf_duplicate_reviews'] = duplicate_reviews
    postcode_reviews = pending_pdf_postcodes(registry)
    if postcode_reviews:
        report['pdf_postcode_reviews'] = postcode_reviews
    identity_reviews = pending_pdf_identities(registry)
    if identity_reviews:
        report['pdf_identity_reviews'] = identity_reviews
    return report


def load_health_status(path):
    path = Path(path)
    if not path.exists():
        return None
    status = json.loads(path.read_text(encoding='utf-8'))
    if status is None:
        raise ValueError('Invalid map health status: null snapshot')
    return status


def with_health(report, status):
    """Combine the current health snapshot without changing venue lifecycle data."""
    combined = copy.deepcopy(report)
    if status is None:  # Older checkouts have no health snapshot yet.
        return combined
    if (not isinstance(status, dict) or status.get('schema_version') != 1
            or not isinstance(status.get('issues'), list)
            or not all(isinstance(issue, str) and issue for issue in status['issues'])):
        raise ValueError('Invalid map health status; rerun the daily map audit')
    combined['health_issues'] = sorted(set(status['issues']))
    combined['health_count'] = len(combined['health_issues'])
    combined['health_run_id'] = status.get('run_id', '')
    combined['health_run_attempt'] = status.get('run_attempt', 1)
    combined['health_checked_at'] = status.get('checked_at', '')
    combined['health_run_url'] = status.get('run_url', '')
    return combined


def load_google_status(path):
    path = Path(path)
    browser = False
    provider_path = path.parent / 'google-review-provider.json'
    if provider_path.exists():
        provider = json.loads(provider_path.read_text(encoding='utf-8'))
        if (not isinstance(provider, dict) or set(provider) != {'provider'}
                or provider['provider'] not in ('places-api', 'hermes-browser', 'hermes-local')):
            raise ValueError('Invalid Google review provider configuration')
        if provider == {'provider': 'hermes-local'}:
            # Google review and private notification happen in the local
            # Hermes execution. Ignore retained public snapshots in this mode.
            return {'_google_handled_locally': True}
        if provider == {'provider': 'hermes-browser'}:
            # A newly published browser batch must reach the same review issue
            # immediately, without waiting for the next scheduled API/router run.
            browser = True
            path = path.parent / 'hermes-google-status.json'
    if not path.exists():
        return None  # Older checkouts have no Google snapshot yet.
    status = json.loads(path.read_text(encoding='utf-8'))
    if status is None:
        raise ValueError('Invalid Google comparison status: null snapshot')
    if browser and (not isinstance(status, dict) or status.get('provider') != 'hermes-browser'):
        raise ValueError('Invalid Google browser receipt; unexpected provider')
    return status


def with_google(report, status, current_bundle=None, now=None):
    """Attach derived Google review flags, never provider names or coordinates."""
    combined = copy.deepcopy(report)
    if status == {'_google_handled_locally': True}:
        return combined
    if status is None:
        # Google is a required comparison source. Absence of a saved run is a
        # coverage gap, never an all-clear or a reason to recheck correct pins.
        combined.update(google_issues=[GOOGLE_COVERAGE_ISSUE, GOOGLE_STALE_STATUS_ISSUE],
                        google_findings=[], google_count=2, google_configured=False,
                        google_actionable_count=0, google_source_warning_count=2,
                        google_hard_failure=False)
        return combined
    fields = {'venue_id', 'pub_name', 'place_name', 'postcode', 'status', 'reason', 'binding_signature'}
    optional_fields = {'checked_at', 'current_pin', 'business_status'}
    if (not isinstance(status, dict) or type(status.get('schema_version')) is not int
            or status['schema_version'] != 1 or not isinstance(status.get('configured'), bool)
            or not isinstance(status.get('hard_failure', False), bool)
            or not isinstance(status.get('issues'), list)
            or not all(isinstance(issue, str) and issue for issue in status['issues'])
            or not isinstance(status.get('counts'), dict)
            or not all(isinstance(key, str) and type(value) is int and value >= 0
                       for key, value in status['counts'].items())
            or not isinstance(status.get('findings'), list)
            or not all(isinstance(finding, dict) and fields <= finding.keys() <= fields | optional_fields
                       and all(isinstance(finding[key], str) for key in fields)
                       and all(finding[key] for key in ('venue_id', 'pub_name', 'status', 'reason'))
                       and re.fullmatch(r'[0-9a-f]{64}', finding['binding_signature'])
                       for finding in status['findings'])):
        raise ValueError('Invalid Google comparison status; rerun the daily map audit')
    browser = status.get('provider') == 'hermes-browser'
    if browser:
        required_receipt = ('run_id', 'source_commit', 'source_release_id', 'validated_release_id',
                            'source_status_sha256', 'execution_state', 'source_execution_finished_at',
                            'checked_at', 'batch')
        if any(key not in status for key in required_receipt):
            raise ValueError('Invalid Google browser receipt; rerun the local comparison')
        if not isinstance(status['run_id'], str) or not status['run_id']:
            raise ValueError('Invalid Google browser receipt; missing run id')
        if status['execution_state'] not in ('complete', 'blocked', 'failed'):
            raise ValueError('Invalid Google browser receipt; invalid execution state')
        for key, pattern in (('source_commit', r'[0-9a-f]{40}'),
                             ('source_release_id', r'[0-9a-f]{64}'),
                             ('source_status_sha256', r'[0-9a-f]{64}')):
            value = status[key]
            if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
                raise ValueError('Invalid Google browser receipt; malformed source identity')
        if status['execution_state'] == 'complete' and any(status[key] is None for key in
                ('source_commit', 'source_release_id', 'source_status_sha256')):
            raise ValueError('Invalid Google browser receipt; complete result lacks source identity')
        if not isinstance(status['validated_release_id'], str) or not status['validated_release_id']:
            raise ValueError('Invalid Google browser receipt; missing validated release')
        if not re.fullmatch(r'[0-9a-f]{64}', status['validated_release_id']):
            raise ValueError('Invalid Google browser receipt; malformed validated release')
        if not isinstance(status['batch'], dict):
            raise ValueError('Invalid Google browser receipt; malformed batch')
    directory_signature = status.get('directory_binding_signature')
    if (not isinstance(directory_signature, str) or not re.fullmatch(r'[0-9a-f]{64}', directory_signature)):
        if browser or directory_signature is not None or not status.get('hard_failure'):
            raise ValueError('Invalid Google comparison status; missing directory binding')
    issues = set(status['issues'])
    if not status['configured']:
        issues.add(GOOGLE_CONFIGURATION_ISSUE)
        issues.add(GOOGLE_COVERAGE_ISSUE)
    current = {}
    if current_bundle is not None:
        try:
            rows, locations = current_bundle['rows'], current_bundle['locations']
            if not isinstance(rows, list) or not isinstance(locations, dict):
                raise ValueError('Invalid current release')
            for row in rows:
                identifier = row['venue_id']
                if not isinstance(identifier, str) or identifier in current or not isinstance(locations[identifier], dict):
                    raise ValueError('Invalid current release venue')
                current[identifier] = (row, signatures(row, locations[identifier])['binding_signature'])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError('Invalid current release for Google comparison status') from error
        current_signature = digest(sorted((identifier, value[1]) for identifier, value in current.items()))
        if current_signature != directory_signature:
            issues.add(GOOGLE_COVERAGE_ISSUE)
    elif status['findings']:
        raise ValueError('Current release is required to validate Google comparison findings')
    else:
        issues.add(GOOGLE_COVERAGE_ISSUE)
    findings = []
    diagnostic_only = browser and (status['execution_state'] != 'complete' or status.get('hard_failure', False))
    if diagnostic_only:
        issues.add(GOOGLE_COVERAGE_ISSUE)
        issues.add(GOOGLE_STALE_STATUS_ISSUE)
    for finding in ([] if diagnostic_only else status['findings']):
        row_and_signature = current.get(finding['venue_id'])
        if row_and_signature is None or finding['binding_signature'] != row_and_signature[1]:
            issues.add(GOOGLE_COVERAGE_ISSUE)
            continue
        acknowledged = report.get('records', {}).get(finding['venue_id'], {}).get('acknowledged_google_trading_finding')
        if (acknowledged and google_finding_assessment(finding)['review_category'] == 'trading_check'
                and acknowledged == {key: finding.get(key) for key in ('binding_signature', 'status', 'reason', 'business_status')}):
            continue
        row = row_and_signature[0]
        finding = {field: finding[field] for field in fields}
        findings.append(dict(finding, **{field: row.get(field, '') for field in ('pub_name', 'place_name', 'postcode')}))
    try:
        checked_at = datetime.fromisoformat(status.get('checked_at', '').replace('Z', '+00:00'))
        age = (now or datetime.now(timezone.utc)) - checked_at
        stale = checked_at.tzinfo is None or not timedelta(0) <= age <= timedelta(days=30)
    except (TypeError, ValueError, AttributeError):
        stale = True
    if browser:
        try:
            finished = datetime.fromisoformat(status['source_execution_finished_at'].replace('Z', '+00:00'))
            age = (now or datetime.now(timezone.utc)) - finished
            stale = (stale or finished.utcoffset() != timedelta(0) or checked_at.utcoffset() != timedelta(0)
                     or not timedelta(0) <= age <= timedelta(hours=48)
                     or checked_at > finished + timedelta(minutes=5))
        except (TypeError, ValueError, AttributeError):
            stale = True
    if stale:
        issues.update((GOOGLE_STALE_STATUS_ISSUE, GOOGLE_COVERAGE_ISSUE))
    if browser and current_bundle is not None:
        # The projection is tied to exact venue bindings. Bundle-only metadata
        # can change its release hash without invalidating those observations;
        # only an exact binding mismatch invalidates projected findings.
        if current_signature != directory_signature:
            issues.update((GOOGLE_COVERAGE_ISSUE, GOOGLE_STALE_STATUS_ISSUE))
            findings = []
    if stale:
        findings = []
    combined['google_issues'] = sorted(issues)
    # Only the directory's own listing and derived review flags are reportable.
    combined['google_findings'] = sorted(findings,
                                         key=lambda finding: json.dumps(finding, sort_keys=True))
    for finding in combined['google_findings']:
        finding.update(google_finding_assessment(finding))
    combined['google_actionable_count'] = sum(f['manual_action_required'] for f in combined['google_findings'])
    combined['google_source_warning_count'] = len(combined['google_issues']) + sum(not f['manual_action_required'] for f in combined['google_findings'])
    combined['google_count'] = len(combined['google_issues']) + len(combined['google_findings'])
    combined['google_configured'] = status['configured']
    combined['google_counts'] = copy.deepcopy(status['counts'])
    if current_bundle is not None and current_signature != directory_signature:
        combined['google_counts'].update(total=len(current), current=0, unchecked_or_stale=len(current))
        if 'attempted_venue_count' in combined['google_counts']:
            combined['google_counts']['attempted_venue_count'] = 0
    elif stale or diagnostic_only:
        total = combined['google_counts'].get('total', 0)
        combined['google_counts'].update(current=0, unchecked_or_stale=total)
        if 'attempted_venue_count' in combined['google_counts']:
            combined['google_counts']['attempted_venue_count'] = 0
    combined['google_provider'] = status.get('provider', 'places-api')
    combined['google_hard_failure'] = status.get('hard_failure', False)
    if browser:
        combined['google_execution_state'] = status['execution_state']
        combined['google_counts']['review_count'] = len(findings)
    for field in ('run_id', 'run_attempt', 'checked_at', 'run_url'):
        combined['google_' + field] = status.get(field, '')
    return combined


def fingerprint(report, pipeline_failure=False):
    """Fingerprint only current owner decisions, not audit/provider state.

    ``pipeline_failure`` remains accepted for old callers, but failures are
    surfaced by the import workflow's dedicated rejected-import issue.
    """
    del pipeline_failure
    return hashlib.sha256(json.dumps(notification_items(report), sort_keys=True).encode()).hexdigest()


def legacy_notification_fingerprint(report):
    """Rebuild the former aggregate email digest to migrate old acknowledgements."""
    active = {identifier: {key: record.get(key) for key in (
        'pub_name', 'place_name', 'postcode', 'status', 'reasons', 'review_category', 'manual_action_required')}
        for identifier, record in report.get('records', {}).items() if record.get('active')}
    for identifier, record in report.get('records', {}).items():
        if identifier not in active:
            continue
        research = record.get('research', {})
        if research.get('proposals'):
            active[identifier]['proposals'] = [{key: proposal.get(key) for key in (
                'name', 'postcode', 'address', 'url', 'lat', 'lng')}
                for proposal in research['proposals']]
        if research.get('status') == 'unavailable':
            active[identifier]['research_error'] = research.get('error')
    if report.get('health_issues'):
        active['map_health'] = sorted(set(report['health_issues']))
    if report.get('google_issues') or report.get('google_findings'):
        active['google_comparison'] = dict(
            issues=sorted(set(report.get('google_issues', []))),
            findings=sorted(report.get('google_findings', []), key=lambda finding: json.dumps(finding, sort_keys=True)))
    return hashlib.sha256(json.dumps(active, sort_keys=True).encode()).hexdigest()


def postcode_review_key(key, review):
    evidence = [review['venue_id'], review['published_postcode'], key, review['reference_postcode']]
    return PDF_POSTCODE_PREFIX + hashlib.sha256(json.dumps(evidence).encode()).hexdigest()


def identity_postcode_review(dispute):
    """Keep the same mail receipt when a detected postcode dispute gains an explicit hold."""
    if dispute.get('reviewed_pairs'):
        return None
    observations, candidates = dispute['observations'], dispute['candidates']
    if len(observations) != 1 or len(candidates) != 1:
        return None
    key, rows = next(iter(observations.items()))
    identifier, candidate = next(iter(candidates.items()))
    incoming, old = rows[0], candidate['listing']
    if (not candidate['published'] or candidate.get('reviewed_address')
            or not candidate['reference_postcode'] or not candidate['reference_source_url']
            or not all(row == incoming for row in rows)
            or any(incoming[field].casefold() != old[field].casefold() for field in ('pub_name', 'place_name'))
            or len({incoming['postcode'], old['postcode'], candidate['reference_postcode']}) != 3):
        return None
    review = {'venue_id': identifier, 'observation': incoming, 'published_postcode': old['postcode'],
              'reference_postcode': candidate['reference_postcode'], 'reference_source_url': candidate['reference_source_url'],
              'source_url': 'https://github.com/bristolbagpiper/BassBeerMap/blob/main/latest-bass-directory.pdf', 'venue_key': key}
    return postcode_review_key(key, review), review


def identity_review_item(review):
    candidates = [[identifier, item['listing']['pub_name'], item['listing']['place_name'],
                   item['listing']['postcode'], item['reference_postcode']]
                  for identifier, item in sorted(review['candidates'].items())]
    # Routine sighting changes keep the existing identity receipt.
    evidence = [sorted(review['observations']), candidates]
    if pairs := review.get('reviewed_pairs'):
        evidence += [pairs, {key: [{field: value for field, value in row.items() if field != 'last'}
                                   for row in rows] for key, rows in review['observations'].items()}]
        name = review['candidates'][min(pairs)]['listing']['pub_name']
    else:
        addresses = {identifier: item['reviewed_address'] for identifier, item in review['candidates'].items()
                     if 'reviewed_address' in item}
        if addresses:
            evidence.append(addresses)
        known_areas = {(item['listing']['country'], item['listing']['area']) for item in review['candidates'].values()}
        incoming_areas = {(row['country'], row['area']) for rows in review['observations'].values() for row in rows}
        if incoming_areas - known_areas:
            evidence.append(sorted(incoming_areas))
        if len(candidates) == 1:
            name = candidates[0][1]
        else:
            name = ' / '.join(sorted({f'{venue}, {place} {code}' for _, venue, place, code, _ in candidates}))
    conflict = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
    return PDF_IDENTITY_PREFIX + conflict, dict(review, pub_name=name)


def duplicate_review_item(key, review):
    # Only disagreeing fields define the question. Reprints, reordered rows
    # and updates to fields shared by all the observations keep the receipt.
    observations = review['observations']
    disputed = {field for field in observations[0] if len({row[field] for row in observations}) > 1}
    choices = sorted({json.dumps({field: row[field] for field in disputed}, sort_keys=True) for row in observations})
    conflict = hashlib.sha256(json.dumps([key, choices]).encode()).hexdigest()
    return PDF_DUPLICATE_PREFIX + conflict, dict(review, venue_key=key, pub_name=observations[0]['pub_name'])


def notification_items(report):
    """Return current actionable venue questions and due public notices only."""
    items = {}
    for identifier, record in report.get('records', {}).items():
        if not record.get('active') or not record.get('manual_action_required', False):
            continue
        category = record.get('review_category', 'location_check')
        if category == 'source_warning':
            continue
        if category == 'trading_check':
            question = f"Can you confirm the current trading/Bass status for {record.get('pub_name', 'this venue')}?"
        elif category == 'identity_check':
            question = f"Can you confirm this is still the correct pub listing for {record.get('pub_name', 'this venue')}?"
        elif category == 'address_metadata':
            question = f"Can you confirm the correct address and postcode for {record.get('pub_name', 'this venue')}?"
        else:
            question = f"Can you verify the mapped entrance or site for {record.get('pub_name', 'this venue')}?"
        item = {key: record.get(key, '') for key in ('pub_name', 'place_name', 'postcode', 'review_category')}
        item['question'] = question
        item['context'] = record.get('next_action') or 'Review the current listing evidence.'
        reference = record.get('reference') or {}
        if category == 'address_metadata' and reference.get('listed') and reference.get('reference'):
            item['context'] = f"The directory gives {reference['listed']}. The venue reference gives {reference['reference']}."
            if reference.get('source_url'):
                item['context'] += ' ' + reference['source_url']
        elif category == 'trading_check':
            reason = next((r.removeprefix('Trading status needs review: ') for r in record.get('reasons', [])
                           if r.startswith('Trading status needs review: ')), '')
            if reason:
                item['context'] = reason
        google = record.get('google_conflict')
        if google:
            item['context'] += f" {google['detail']} Google address: {google['address']}. Business: {google['maps_url']} Directory location: {google['pin_url']}"
        items['venue:' + identifier] = item
    for key, review in report.get('pdf_duplicate_reviews', {}).items():
        receipt, item = duplicate_review_item(key, review)
        items[receipt] = item
    for key, review in report.get('pdf_postcode_reviews', {}).items():
        items[postcode_review_key(key, review)] = dict(review, venue_key=key)
    for review in report.get('pdf_identity_reviews', {}).values():
        postcode = identity_postcode_review(review)
        if postcode:
            items.setdefault(*postcode)
            continue
        key, item = identity_review_item(review)
        items[key] = item
    return items


def format_pdf_duplicate_review(item):
    rows = item['observations']
    venue = rows[0]
    labels = {'pg': 'Bass availability', 'last': 'last sighting', 'dispense': 'dispense method'}
    differences = ', '.join(labels.get(field, field.replace('_', ' '))
                            for field in venue if any(row[field] != venue[field] for row in rows))
    lines = [f"{venue['pub_name']} | {venue['place_name']} | {venue['postcode']}", '',
             'Which observation should the map publish?',
             f'The PDF rows for the same venue key disagree on {differences}.', '']
    for number, row in enumerate(rows, start=1):
        lines.append(f"{number}. " + json.dumps(row, ensure_ascii=False, sort_keys=True))
    if item['disposition'] == 'retained':
        lines += ['', 'Recommendation: keep the last published listing and its pin until the evidence supports a choice.',
                  'Last published listing: ' + json.dumps(item['published'], ensure_ascii=False, sort_keys=True)]
        for listing in item.get('also_retained', []):
            lines.append('Separate published listing retained at the same verified pin: ' + json.dumps(listing, ensure_ascii=False, sort_keys=True))
    else:
        lines += ['', 'Recommendation: keep this venue off the map until the evidence supports a choice.']
    lines += ['', 'Record the checked evidence and proposed choice. If the evidence is inconclusive, keep the current hold.',
              'A corrected source edition with a single row can also resolve the conflict through the normal import.', '',
              'For a reviewed input decision, the repository owner copies the complete observations above, in order, under this key in',
              f"pdf_duplicate_reviews in ingestion-decisions.json: {item['venue_key']}",
              'Set publish_observation to the chosen row number and record checked_at (YYYY-MM-DD), reviewed_by, reason and an HTTPS source_url.',
              'After checked promotion of the reviewed input, run Update CSV From PDF with allow_reindex if the same PDF is still current.', '',
              'Decision instructions: https://github.com/bristolbagpiper/BassBeerMap/blob/main/INGESTION.md#review-an-identity-or-duplicate-conflict',
              'Decision file: https://github.com/bristolbagpiper/BassBeerMap/blob/main/ingestion-decisions.json',
              'Reindex workflow: https://github.com/bristolbagpiper/BassBeerMap/actions/workflows/update-csv-from-pdf.yml']
    if item.get('case_url'):
        lines += ['', 'Owner case: ' + item['case_url']]
    return '\n'.join(lines)


def format_pdf_postcode_review(item):
    row = item['observation']
    return '\n'.join([
        f"{row['pub_name']} | {row['place_name']}", '',
        'Can you verify the full postal address and postcode for the existing premises?', '',
        f"Published postcode: {item['published_postcode']}",
        f"Incoming PDF postcode: {row['postcode']} ({item['source_url']})",
        f"Competing reference: {item['reference_postcode']} ({item['reference_source_url']})", '',
        'Recommendation: keep the published listing and pin while the address is checked.',
        *([f"Owner case: {item['case_url']}"] if item.get('case_url') else []),
        'Follow the evidence and decision instructions in the venue case. Keep the hold if the evidence is inconclusive. '
        'If the confirmed postcode differs from the incoming PDF, request a source correction.', '',
        'Decision instructions: https://github.com/bristolbagpiper/BassBeerMap/blob/main/INGESTION.md#review-a-held-pdf-postcode',
    ])


def format_reviewed_pair_question(item):
    field_names = {'country': 'country', 'area': 'directory area', 'pub_name': 'venue name',
                   'postcode': 'postcode', 'pg': 'Bass availability', 'dispense': 'dispense method', 'notes': 'notes'}
    methods = {'H': 'Handpump', 'G': 'Gravity', 'E': 'Electric', 'J': 'Jug', 'B': 'Banked', 'P': 'Powered pump'}

    def name(row):
        return f"{row['pub_name']}, {row['place_name']} {row['postcode']}"

    def describe(row):
        availability = {'Perm': 'Permanent', 'Guest': 'Guest'}[row['pg']]
        dispense = ' / '.join(methods[code] for code in row['dispense'].split('/'))
        area = ', '.join(filter(None, (row['area'], row['country'])))
        return (f"{name(row)} · {area} · {availability} · {dispense} · "
                f"Last sighting {row['last']} · Notes: {row['notes'] or 'none recorded'}")

    lines = []
    for identifier, question in sorted(item['reviewed_pairs'].items()):
        candidate = item['candidates'][identifier]
        lines.append(name(candidate['listing']))
        if fields := question['differing_fields']:
            labels = ', '.join(field_names[field] for field in fields)
            lines.append(f"Can you confirm the correct listing details? The rows disagree on {labels}.")
        if question['repeated_key']:
            lines.append('Which of the repeated rows gives the current listing details?')
        if competing := question['competing_keys']:
            names = ', '.join(name(item['observations'][key][0]) for key in competing)
            lines.append(f"Do these rows describe the same premises or separate venues? Confirm the name and full address for {names}.")
        if candidate['published']:
            lines.append('Listing kept on the map while this is checked: ' + describe(candidate['listing']))
        lines.append('')
    lines += ['Incoming PDF rows', *[describe(row) for _, rows in sorted(item['observations'].items()) for row in rows],
              '', 'Record the verified details on the case and ask the directory editor for a corrected edition.',
              'Check the next release before closing the case.']
    if item.get('case_url'):
        lines += ['', 'Owner case: ' + item['case_url']]
    return '\n'.join(lines)


def format_pdf_identity_review(item):
    if item.get('reviewed_pairs'):
        return format_reviewed_pair_question(item)
    def describe(row):
        return (f"{row['pub_name']}, {row['place_name']}, {row['postcode']} ({row['area']}, {row['country']}). "
                f"Bass: {row['pg']}, dispense {row['dispense']}, last sighting {row['last']}. "
                f"Notes: {row['notes'] or 'none recorded'}.")

    candidates = item['candidates']
    if len(candidates) == 1:
        name = next(iter(candidates.values()))['listing']['pub_name']
        question = f'Do the incoming PDF details identify the same premises as {name}? Confirm the venue name, locality and full street address including postcode.'
    else:
        question = 'Which incoming rows refer to the same premises, and which are separate venues? Confirm the name, locality and full street address for each.'
    lines = [question, '', 'Incoming PDF rows',
             *[describe(row) for _, rows in sorted(item['observations'].items()) for row in rows], '', 'Possible matches']
    for _, candidate in sorted(candidates.items()):
        current = 'Published listing kept on the map' if candidate['published'] else 'Last known listing, currently off the map'
        lines.append(f"{current}: {describe(candidate['listing'])}")
        if address := candidate.get('reviewed_address'):
            lines.append(f"Reviewed address: {address['street']} (postcode {address['postcode']}).")
            if address.get('source_url'):
                lines.append('Address evidence: ' + address['source_url'])
        if candidate['reference_postcode']:
            lines.append(f"Reference postcode: {candidate['reference_postcode']} ({candidate['reference_source_url']})")
    lines += ['', 'Record the named premises evidence on this case. Ask the directory editor for a corrected edition if the PDF details are wrong.',
              'Check the published result before closing the case.']
    if item.get('case_url'):
        lines += ['', 'Owner case: ' + item['case_url']]
    return '\n'.join(lines)


def format_notification(items):
    """Render only newly changed owner questions; omit diagnostics and history."""
    lines = ['These changed items need an owner decision. Check the current evidence for each venue.', '']
    ordered = sorted(items.items(), key=lambda pair: (pair[1].get('pub_name', '').casefold(), pair[0]))
    for key, item in ordered:
        location = ' — '.join(part for part in (item.get('place_name'), item.get('postcode')) if part)
        title = item.get('pub_name') or key
        lines += [f"## {title}" + (f" — {location}" if location else ''), '',
                  'Question: ' + item['question'], '', item['context']]
        if item.get('case_url'):
            lines.append('Owner case: ' + item['case_url'])
        lines.append('')
    return '\n'.join(lines)


def format_case_index(report):
    """The legacy issue holds links and delivery receipts."""
    items = notification_items(report)
    routes = report['case_urls']
    lines = ['## Venue case index', '',
             'Owner decisions are recorded in the individual venue issues.', '']
    for key, url in sorted(routes.items(), key=lambda pair: pair[1]):
        item = items[key]
        name = item.get('pub_name') or item['observation']['pub_name']
        lines.append(f'- {name} {url}')
    if not routes:
        lines.append('No individual venue cases for this release.')
    lines += ['', 'Other PDF decisions and source diagnostics are recorded in the workflow artifacts.',
              'Review history https://github.com/bristolbagpiper/BassBeerMap/blob/main/location-review.json']
    return '\n'.join(lines)


def format_report(report, include_google_source_details=False):
    records = report.get('records', {})
    actions = [(identifier, record) for identifier, record in records.items()
               if record.get('active') and record.get('manual_action_required', classify_review(record)['manual_action_required'])]
    warnings = [(identifier, record) for identifier, record in records.items()
                if record.get('active') and record.get('review_category', classify_review(record)['review_category']) == 'source_warning']
    information = [(identifier, record) for identifier, record in records.items()
                   if not record.get('active')]
    routes = report.get('case_urls', {})
    action_count = report.get('actionable_count', len(actions))
    lines = [f"Unverified map locations: {report.get('unverified_count', 0)}",
             f"All active location reviews: {report.get('active_count', len(actions) + len(warnings))}",
             f"Action required: {action_count}",
             f"Source warnings — no pin check requested: {report.get('source_warning_count', len(warnings))}", '',
             'Brown pins remain approximate until independently verified.', '']
    if routes:
        items = notification_items(report)
        lines += ['## Dedicated venue cases', '']
        for key, url in sorted(routes.items(), key=lambda pair: pair[1]):
            item = items[key]
            name = item.get('pub_name') or item['observation']['pub_name']
            lines.append(f"- {name}: {url}")
        lines.append('')
    if 'health_issues' in report:
        lines += [f"Active map health checks: {len(report['health_issues'])}",
                  *[f'- {issue}' for issue in report['health_issues']]]
        if report.get('health_run_url'):
            lines.append('Latest map audit: ' + report['health_run_url'])
        lines.append('')
    if 'google_issues' in report:
        findings = report.get('google_findings', [])
        counts = report.get('google_counts', {})
        if 'attempted_venue_count' in counts and 'total' in counts:
            lines.append(f"Google listings with browser attempts recorded: {counts['attempted_venue_count']}/{counts['total']}")
        if 'current' in counts and 'total' in counts:
            lines.append(f"Google comparisons current for this listing and pin: {counts['current']}/{counts['total']}")
        google_actions = [f for f in findings if f.get('manual_action_required', google_finding_assessment(f)['manual_action_required'])]
        google_warnings = [f for f in findings if not f.get('manual_action_required', google_finding_assessment(f)['manual_action_required'])]
        lines += [f"Google pub actions: {report.get('google_actionable_count', len(google_actions))}",
                  f"Google source warnings — no pin check requested: {report.get('google_source_warning_count', len(google_warnings))}"]
        for issue in report['google_issues']:
            lines.append(f'- Google operational status: {issue}')
        if google_actions:
            lines += ['', '## Google actions', '']
        for finding in google_actions:
            lines += [f"- {finding['pub_name']} — {finding['place_name']} ({finding['postcode']})",
                      f"  ID: {finding['venue_id']} | {finding['status']}: {finding['reason']}",
                      f"  Category: {finding.get('review_category', google_finding_assessment(finding)['review_category'])}; {finding.get('next_action', google_finding_assessment(finding)['next_action'])}"]
        if google_warnings:
            lines += ['', '## Google source warnings — no pin check requested', '']
            if include_google_source_details:
                for finding in google_warnings:
                    lines.append(f"- {finding['pub_name']} — {finding['place_name']} ({finding['postcode']}): {finding['reason']}")
            else:
                filename = 'hermes-google-status.json' if report.get('google_provider') == 'hermes-browser' else 'google-places-status.json'
                lines.append(f"{len(google_warnings)} inconclusive pub results. Full source details: https://github.com/bristolbagpiper/BassBeerMap/blob/main/{filename}")
        lines.append('Google comparisons are diagnostic; they do not approve or move map pins.')
        if report.get('google_run_url'):
            lines.append('Latest Google comparison: ' + report['google_run_url'])
        lines.append('')
    if report.get('pdf_identity_reviews'):
        lines += ['## PDF identities requiring owner review', '']
        for review in report['pdf_identity_reviews'].values():
            postcode = identity_postcode_review(review)
            if postcode:
                key, item = postcode
                lines += [format_pdf_postcode_review(dict(item, case_url=routes.get(key))), '']
            else:
                key, item = identity_review_item(review)
                lines += [format_pdf_identity_review(dict(item, case_url=routes.get(key))), '']
    if report.get('pdf_postcode_reviews'):
        lines += ['## PDF postcodes requiring owner review', '']
        for key, review in report['pdf_postcode_reviews'].items():
            lines += [format_pdf_postcode_review(dict(review, case_url=routes.get(postcode_review_key(key, review)))), '']
    if report.get('pdf_duplicate_reviews'):
        lines += ['## PDF duplicate decisions', '']
        for key, review in sorted(report['pdf_duplicate_reviews'].items()):
            receipt, item = duplicate_review_item(key, review)
            lines += [format_pdf_duplicate_review(dict(item, case_url=routes.get(receipt))), '']
    def render_record(identifier, record):
        lines.extend([f"{record['pub_name']} — {record['place_name']} ({record['postcode']})",
                      f"ID: {identifier} | First seen: {record['first_seen']} | Last checked: {record.get('last_checked') or 'not checked'}",
                      *[f"- {reason}" for reason in record['reasons']]])
        lines.append(f"- Next action: {record.get('next_action', classify_review(record)['next_action'])}")
        if url := routes.get('venue:' + identifier):
            lines.append('- Owner case: ' + url)
        if record.get('manual_review_request'):
            lines.append('- Manual comparison source: ' + record['manual_review_request']['source_url'])
        if conflict := record.get('google_conflict'):
            lines.append(f"- Google business: {conflict['address']} {conflict['maps_url']} | Directory location: {conflict['pin_url']}")
        for source, check in record.get('source_checks', {}).items():
            lines.append(f"- Last recorded automatic verification {source.upper()}: {check.get('status', 'unknown')} {check.get('url', '')}".strip())
        trading = record.get('trading_status_review', {})
        if trading.get('status') == 'needs_review':
            for evidence in trading.get('evidence', []):
                lines.append(f"- Trading status evidence: {evidence.get('claim', '')} {evidence.get('url', '')}")
        if record.get('source_error'):
            lines.append(f"- Lookup error: {record['source_error']}")
        research = record.get('research', {})
        proposals = research.get('proposals', [])
        if research and record['unverified']:
            lines.append(f"- Independent CAMRA research: {research.get('status')}; checked {research.get('checked_at', 'unknown')}")
        if proposals and record['unverified']:
            lines.append('Candidates require a named address and map check. Use the decision commands in the venue case.')
            for proposal in proposals:
                lines.extend([f"- Candidate: {proposal['name']} — {proposal['address']}, {proposal.get('town', '')} ({proposal['postcode']})",
                              f"  Source: {proposal['url']}"])
        if research.get('coverage', {}).get('complete') is False:
            lines.append('- CAMRA discovery returned incomplete results; absence of a candidate is inconclusive.')
        if research.get('status') == 'unavailable':
            lines.append(f"- Candidate research source unavailable: {research.get('error', 'unknown error')}")
        lines.append('')
    lines += ['## Action required', '']
    for identifier, record in sorted(actions, key=lambda item: (not item[1].get('unverified'), item[1].get('pub_name', ''), item[0])):
        render_record(identifier, record)
    lines += ['## Source warnings — no pin check requested', '']
    for identifier, record in sorted(warnings, key=lambda item: (item[1].get('pub_name', ''), item[0])):
        render_record(identifier, record)
    lines += ['## Information', '']
    lines += [f'{len(information)} resolved or confirmed historical records: no pin check requested.',
              'Full source differences and history are available in the linked audit; they are not a manual task list.', '']
    lines += ['Full history: https://github.com/bristolbagpiper/BassBeerMap/blob/main/location-review.json',
              'Full independent audit: https://github.com/bristolbagpiper/BassBeerMap/blob/main/audit/full-location-audit.md']
    return '\n'.join(lines)

