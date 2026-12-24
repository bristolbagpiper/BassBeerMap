"""Validate every map asset against its permanent identity and pin evidence."""
import argparse
from pathlib import Path
from directory_release import (bootstrap_registry, read_json, read_rows, validate_pdf_listings,
                               validate_release, write_json)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path('.'))
    parser.add_argument('--previous', type=Path)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--allow-review-downgrades', action='store_true')
    parser.add_argument('--allow-expired-evidence', action='store_true')
    parser.add_argument('--check-pdf', action='store_true')
    args = parser.parse_args(argv)
    errors = []
    try:
        errors.extend(validate_release(args.root, args.previous, args.allow_review_downgrades, args.allow_expired_evidence))
        if args.check_pdf:
            previous = decisions = None
            if args.previous:
                previous = (read_rows(args.previous / 'pubs.csv'), bootstrap_registry(args.previous))
                decisions = read_json(args.previous / 'ingestion-decisions.json', {})
            errors.extend(validate_pdf_listings(args.root / 'latest-bass-directory.pdf',
                                                read_rows(args.root / 'pubs.csv'),
                                                read_json(args.root / 'directory-meta.json', {}),
                                                registry=bootstrap_registry(args.root),
                                                previous=previous, decisions=decisions))
    except Exception:
        errors.append('Directory release validation could not complete')
    if args.report:
        write_json(args.report, {'valid': not errors, 'errors': errors})
    if errors:
        print(f'Directory release validation failed ({len(errors)} errors)')
        return 1
    print('Complete directory release validation passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
