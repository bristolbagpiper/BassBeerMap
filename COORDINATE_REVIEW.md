# Reviewing difficult venue pins

`venue-registry.json` owns stable venue IDs, accepted physical locations and
review history. The browser reads the generated `directory-release.json`.
Follow [Directory imports and pin verification](INGESTION.md) for the current
staged import and approval process; [Location audit and confidence](LOCATION_AUDIT.md)
explains what source agreement can establish.

## Current review path

Use the dedicated venue issue linked in the notification or the legacy index
on issue #5. Check the named venue, address and map against the evidence on the
case. The human repository owner can submit one `/verify-location` command from
that case. Its evidence code binds the decision to the venue, saved point and
material review evidence on a verified release. An edited comment or a command
from another issue cannot authorize a change. Use `/review-venue … hold …`
when the evidence is inconclusive.

CAMRA approvals require a fresh named-place check. Google approvals require the
named place URL, its exact marker coordinates and the full address, including
postcode. To confirm a saved coordinate, use the case's retain command and a
recorded CAMRA source that corroborates that point. The workflow stages a
complete release, records the approval comment against the existing venue ID,
and runs validation and browser checks before publication.

Check the result on the live map and record the published point and release link
in the venue issue before closing it. Keep an address or trading question open
if the pin decision leaves it unresolved. Source warnings appear in the audit.
They do not create venue cases.

A rename, locality label or postcode change must retain its reviewed identity.
When an incoming row could replace a prior venue, add a fact-scoped reviewed
alias in `ingestion-decisions.json`; do not mint a new identity to evade a
disputed pin. A relocation of an already precise pin requires a dedicated
review. Later source disagreements quarantine pins until reviewed again.

## Historical maintenance tools

`venue-coordinate-overrides.json` and `audit/manual-place-checks.csv` retain
reviewed inputs and compatibility history. They are not a substitute for the
current registry and complete release validation. Evidence source, date and
reference coordinate are required for an accepted pin.

The old OSM resolvers, `audit/apply_*` scripts, bare batch converter and
`build_coordinate_review_queue.py` are maintenance tools. Run historical
reproduction commands only in an isolated copy. They can write individual files
without the current stage gate, and editing an override alone does not update
the live browser bundle. Preserve their history; use the staged workflow for
normal operation.
