# Directory imports and pin verification

`venue-registry.json` owns permanent venue IDs and reviewed physical locations.
The PDF owns the published listing fields, including names, places and postcodes.
Link a reviewed name or postcode change to the existing venue ID.

## Import gate

The daily WordPress poll starts at 06:17 London time through
[Windows Task Scheduler](WINDOWS_DIRECTORY_CLOCK.md). The daily source-check/upload
workflow downloads the current source PDF before
running the import pipeline; identical polled PDFs skip conversion and
tests, while upstream changes are picked up on the next daily check. The
fetcher follows the newest homepage edition, uses the WordPress post date to
order same-month corrections (including collision slugs such as `-1`), and
uses explicit numeric revisions to resolve same-date revisions. It fails
closed when competing current-month posts or attachment links cannot be
ordered safely. It checks the PDF bytes on every run, so a revised file at the
same URL is still detected. Uploads and deliberate
manual reindex requests still run the release gate. The workflow then runs
`ingest_directory.py` into `candidate-release/`. It never changes production
data until candidate validation and candidate browser tests pass. CSV, venue
registry, coordinates, evidence ledger, metadata and PDF are committed together.
The browser consumes `directory-release.json` alone, so cached versions of
separate CSV/coordinate files cannot be combined into an incorrect pin.

Each published PDF edition or revision generates one owner email after live
readback verifies the exact original PDF, `directory-release.json`, and `pubs.csv`
against the pinned release. It compares the two published directories by permanent venue ID and
includes open owner questions, even when the revised PDF has identical listings.
The notification workflow reserves the publication commit and changed questions
on issue #5 before sending. A retry uses the original commit pair.

The import workflow runs for a root-level PDF push, not ordinary code pushes.
It selects the single PDF changed by that exact push commit. A non-canonical
PDF is staged as an incoming source without replacing or deleting other PDFs;
multiple changed PDFs are rejected as ambiguous. A changed
`latest-bass-directory.pdf` is treated as an already-canonical release and
receives the same full PDF-to-CSV validation. The workflow bot does not retrigger
itself. Code and canonical PDF changes also pass through the read-only
`Validate coordinates` PR/main checks, including `--check-pdf`.

For unattended releases, `promote_checked_commit.py` places the single data
commit on a temporary branch and dispatches the existing validation workflow.
It verifies the GitHub run ID, commit and result and then fast-forwards
`main` from the expected parent. A failed check or advanced parent stops
promotion. The importer and owner approval workflow request a Pages build
and check its commit and the public HTML, PDF, CSV and bundle bytes.
The branch rule requires the GitHub Actions `validated-directory` commit
status and has no bypass actors. A separate job records the tested SHA and
links the run only after `coordinate-audit` succeeds. This lets the same
validation protect both manual and unattended releases.

The gate holds unresolved identity changes and rejects invalid
coordinates, missing coverage, evidence/coordinate mismatches and loss or
movement over 50 metres of previously verified pins. Existing reviewed locations
are preserved rather than replaced with a new automatic geocode. Unknown venues
require one unambiguous same-name, full-postcode CAMRA venue with a checked
named-page address and coordinate to get a reference pin. Discovery uses the
postcode search area, independently of FSA. Incomplete CAMRA coverage, different
postcodes, ambiguous venues and fuzzy names remain review candidates. FSA is an
additional address/coordinate comparison: missing records, outages and coordinate
disagreements do not veto a clear CAMRA match. A postcode search centre never
counts as venue-coordinate evidence. Unresolved venues retain an explicitly
approximate postcode pin and a review queue entry, with CAMRA candidate discovery
performed during the import. Additional research can be run manually.
Source outages preserve existing pins; failures to locate a new postcode reject
the release. Accepted physical-location evidence remains tied to its recorded
source, address and coordinate; age alone does not turn a known building into a
postcode-centre pin.

## Review an identity or duplicate conflict

Use the uploaded reconciliation report, source PDF, and independent named venue
address/map evidence. Add an explicit decision to `ingestion-decisions.json`
with source URL, check date and reason. Identity aliases must point to a known
previous key and record the reference postcode. Do not infer relocation from a
directory postcode change.

An unseen PDF runs through this review automatically. A label can follow an
existing published ID when the full postcode, country and area agree, the
locality differs only in spacing or case, and the name agrees or the new row
explicitly gives the old parenthetical name as an AKA. Both the previous venue
and the incoming observation must have a single unambiguous match. The saved
premises evidence and alternate names remain attached to the venue.

Potential renames, postcode discrepancies and competing identity matches hold
only the affected listings. Published candidates keep their last listing and
pin, and ambiguous unmatched rows wait in the owner review queue. The queue
shows the incoming rows, possible existing matches and the independent address
reference where available. The automated `pdf-identity` venue case shows the
incoming details and any reviewed address. Record the evidence there. Use the
checked repository maintenance route to add a verified `identity_aliases`
decision, or ask the directory editor for a corrected edition. The case has no
command that can change a postcode, pin or approval.

### Address and identity across editions

An accepted identity keeps its permanent ID. A matching row supplies current
listing details, and an absent row can leave the map. A historical alias helps
identify a returning venue, but changes to the last accepted name, locality or
postcode need current evidence. A new alias decision must point back to the
last accepted key when changing it. The directions address remains scoped to
the reviewed venue key and any policy conditions on the evidence. If a change
would displace that evidence, review the address for the new key independently.
The PDF has no separate street field, so a matching postcode cannot verify a
street address or extend a directions approval.

A `pdf_postcode_corrections` decision may change the printed postcode only for
the exact approved PDF. The registry retains previous applied corrections as
address evidence. If a later edition prints the accepted postcode, its current
fields flow through normally. If the disputed postcode returns, the hold keeps
the published record and its directions while the owner checks the new evidence.
A disputed return after removal stays off the map until resolved. Other validated
rows can publish in the same release.

Lookup-only postcode redirects require the matching named venue's recorded
postcode discrepancy. If a different venue uses the printed code, staging
looks up that code directly and disregards any saved centre that may have come
from the redirect. A recorded direct lookup can be reused on offline import.
A postcode centre is still an approximate area reference.

Run `python -B -m tests.rehearse_edition_identity` to reprint the current
release in a temporary directory. It checks the extracted rows, targeted
postcode holds, unchanged listings and locations, and an offline cached replay.

Repeated identical observations of one exact venue identity produce one listing.
When the rows disagree, a previously published venue keeps its last published
listing and pin. A venue with no published listing waits for review. Other
validated changes can publish. `source-observations.csv` in the candidate artifact
retains every row, including identical copies. The registry retains all rows
involved in a hold, duplicate or automatic equivalence. Published output is
checked against a fresh extraction of the PDF, the reconciled rows and the saved
evidence. Row-count, country, freshness and coordinate gates still apply.

The owner receives a separate email for each distinct set of conflicting values.
The email gives the numbered observations and the current recommendation. To
resolve the conflict, the repository owner adds an entry to `pdf_duplicate_reviews`
in `ingestion-decisions.json` under the venue key from the email. Copy the complete
`observations` array in the same order, including identical copies, and set
`publish_observation` to the chosen row's one-based number. Add `checked_at`
(YYYY-MM-DD), `reviewed_by`, `reason` and an HTTPS `source_url`. Optionally bind the
decision to the existing `venue_id`. The approved row must be present in the exact
observation set. A different source set is evaluated again against the current
published listing. The older `duplicate_resolutions` records remain historical.

After the reviewed input is on main through the owner's checked maintenance route, use **Update CSV From PDF** with
`allow_reindex` to apply the decision while the same PDF is current. A corrected
upstream PDF with a single row can resolve naturally through the next normal import.
Issue #5 tracks delivery reservations and acknowledgements.

### Later editions of an owner-confirmed duplicate

The duplicate approval preserves the permanent survivor ID, the original pair
and its review evidence. When the PDF lists one of the two confirmed identities,
the map uses that row's current name, locality, availability, last sighting, dispense
and notes. The survivor keeps its verified pin, saved Maps destination and link
from the retired ID. When both confirmed identities are absent, the map removes
the listing and its links until a confirmed row returns.

When both confirmed identities appear with consistent listing details, the map
uses the approved primary name and locality. It carries the most recent current sighting
when the observations have changed. Reprinting or reordering the original two
observations preserves the approved publication. The published PDF and the
candidate artifact retain both source rows.

A competing name or locality, repeated confirmed key, or disagreement about
listing details puts the affected rows on hold. The previous public listing
remains visible during the hold if it was already on the map. Other validated
changes can publish. The automated venue issue includes the incoming rows and
asks the owner to confirm the premises and disputed details. Record the answer
on that issue and ask the directory editor for a corrected edition. Check that
the next release clears the hold before closing the issue. The original approval
and its evidence stay in the registry throughout.

### Review a held PDF postcode

A `pdf_postcode_holds` decision records one exact PDF observation, the last
published venue key and the separately documented reference postcode. The map
keeps the published listing and pin while the owner review displays all three
values. A hold does not register the incoming postcode as an identity alias.

The repository owner (`bristolbagpiper`) owns both the decision and its manual
apply. In the dedicated postcode issue, use the displayed
`/review-venue <evidence-code> postcode <incoming|source-correction> <HTTPS evidence URL> <full confirmed address>`.
The acknowledgement names the next action and preserves the evidence on the
ticket. Check an official venue address or other named-premises record with the
street and full postcode. If the evidence is inconclusive, record a hold on the
same issue and keep the current listing and pin.

For an incoming postcode confirmed at the same premises:

1. Confirm the hold, source PDF bytes, current venue ID and saved pin still
   match the case on current main. Record the checked revision and link to the
   owner decision. Seek a refreshed decision if the material evidence changed.
2. In an isolated checkout, remove that exact entry under `pdf_postcode_holds`
   in `ingestion-decisions.json`. Add `identity_aliases` under the incoming venue
   key from the acknowledgement. Use its published key for `previous_key` and
   the verified incoming postcode for `reference_postcode`. Record
   `checked_at` (YYYY-MM-DD), `reviewed_by`, `source_url` and `reason` with the
   full address and case comment URL.
3. Extract the exact current PDF with `convert_pdf_to_csv.py`, stage with
   `ingest_directory.py <extracted-csv> --staging candidate-release --source-pdf latest-bass-directory.pdf --offline`,
   and validate with `validate_directory_release.py --root candidate-release --previous . --check-pdf`.
   Compare the listing ID, full postcode, saved and displayed point, and
   review dispositions with the baseline. Keep the saved coordinate and its
   existing evidence. If the new listing key needs a fresh premises assessment,
   record that on the venue case. Stop if the candidate moves the pin or changes
   another venue unexpectedly.
4. Apply only the checked decision-file change through the owner's authorized
   main-branch maintenance route, then run **Update CSV From PDF** with
   `allow_reindex` while the same PDF is still current. Before closing the case,
   record the verified public release, same venue ID, corrected listing and
   unchanged pin in the issue.

For `source-correction`, the owner requests a corrected source row from the
National Bass Directory, records the handoff on the case and keeps the current
hold. When the corrected PDF arrives, check that import and the public listing
and pin before closing the issue.

### Daily Hermes owner replies

The existing Trading notice review workflow acknowledges eligible replies and
recovers missed events and Pages readback. The Hermes daily job reads the open
dedicated cases and uses the installed `gpt-6.2-sol` native Codex Responses
route to interpret the latest original owner reply. Only the typed decision,
comment ID and hash, evidence digest and main revision pass to Actions.
GitHub checks the same original against the current case and independently
fetches the evidence. It stages one venue or notice through Validate
coordinates. Closure requires exact directory, CSV and PDF readback. Google
pin decisions also require the rendered public venue popup and live Google
destination checks described below. Prior operator decisions keep their
original closure path.

For a Google pin decision, put the full street address and postcode on one
line, followed by `Use the Google Maps pin`. When a named link is already
published, Actions checks that specific listing. A reply that says the
listing is already linked requires it to be present in the case's bound
release and still match the current public listing. When both releases lack a
link and the reply does not refer to an existing one, Actions searches for
the directory name and the owner's full address.

To approve a replacement for a stale link on that venue's coordinate case,
give the full address on one line, followed by
`Use the Google Maps pin and link for CID 123456789`, using the actual numeric
CID. GitHub reads the CID from the original owner reply and constructs the
Google URL itself. The same exact command is available when the owner wants
to specify an unlinked listing explicitly.

Actions opens public Maps in a fresh Chrome profile and checks one named
business panel, the venue title, the exact street and full postcode, and a
single marker bound to the business identity in the named place URL. It
reopens the exact CID link and repeats these checks during protected
promotion. Only then can the link and marker be published together for that
venue. The stored provenance ties both results to the original approval.
The Actions browser uses no Google credential, billing account, saved
profile or private endpoint. Consent screens, traffic challenges, ambiguous
listings, duplicate IDs across venues, and incomplete marker evidence leave
the case on hold.

Once the change reaches main, Actions waits for the ordinary public directory
files and checks the exact marker and Maps button in the deployed venue
popup. It opens that button's URL and checks the same named listing and
marker. Scheduled recovery can repeat the readback while it is pending
without another pin move, Pages request or email for the decision.

Run **Validate coordinates** from `fix/keyless-named-maps-publication` to
exercise the read-only acceptance job on the same Linux runner image as the
publisher. The job fetches the branch anonymously and uses no write token or
configured secrets. It reconstructs the archived directory in temporary
storage, exercises missing and wrong link fixtures, and renders the staged
venue popups. The independent live checks open public Maps and the deployed
popups for Cardigan Bowls Club (CID `4439654293868520770`) and Three Crowns,
Willenhall (CID `16917013948016149685`). A blocked provider or incorrect
public destination fails the acceptance job. Use the offline replay to
isolate staging failures from a live browser or provider failure.

```powershell
$env:BASS_TEST_ARCHIVE = '139e632cd858c2f74341831c557dc7b2d114e0b8'
python -B -m unittest -v tests.test_venue_owner_maps tests.test_venue_owner_worker
```

Run the read-only census from the checkout before enabling the job.

```powershell
python -B hermes_owner_decisions.py --dry-run
```

Use the exact Python executable path configured for the scheduler. Keep the
venv's executable path if it is a symlink. The import check reads no sign-in
and makes no provider request. The smoke check uses one synthetic reply and
succeeds only for `{"action":"postcode","postcode":"DE1 2DG"}`. Both checks
skip GitHub and SMTP and require no dispatch credential.

```powershell
python -B hermes_owner_decisions.py --interpreter-preflight --hermes-home $hermesRoot --hermes-python $hermesPython
python -B hermes_owner_decisions.py --interpreter-smoke --hermes-home $hermesRoot --hermes-python $hermesPython
```

If the scheduler uses a standalone Python and preflight reports a missing
package such as `ruamel`, pass `--hermes-site-packages $hermesSitePackages` to
both checks and the installer. Use the selected Hermes installation's pinned
`Lib/site-packages` directory under `$hermesRoot` for the same Python ABI.
The interpreter reads the existing Hermes Codex sign-in through its read-only
resolver. A missing or expired sign-in produces a diagnostic without a login
attempt or token refresh. Failure output contains a stage and reason, with an
HTTP status or child exit code when available.

Use the dedicated `bassbeermap-owner-replies` GitHub App and installation
`190597798` for `bristolbagpiper/BassBeerMap`. The exact grant is Actions write,
Contents read, Issues read, and Metadata read. Set `$bassAppId` to the numeric
**App ID** from the approved App's settings. Use `$bassAppKeyFile` for the
absolute path to its existing PEM in a private local directory outside any
repository, the Hermes scripts directory and the worker state directory.
On Windows, confirm the NTFS ACL limits access to the scheduler account and
the system or administrators managing its credentials. Pass the key path and
keep the PEM itself out of command lines and environment variables. Old
`--dispatch-token-file` launchers fail closed during migration.

The scheduler Python must be able to import `cryptography` with its native RSA
support. Use the pinned version in `requirements-hermes-owner.txt`. On a
managed Windows installation, provision that dependency in the scheduler's
venv or its selected pinned `site-packages`. Use the same
`--hermes-site-packages` option for readback and installation if using the
standalone runtime. The installer verifies the import with the selected
interpreter before creating a launcher.

```powershell
# For a scheduler venv managed with pip
& $hermesPython -m pip install -r requirements-hermes-owner.txt

& $hermesPython -B hermes_owner_decisions.py --github-app-readback --hermes-home $hermesRoot --github-app-id $bassAppId --github-app-key-file $bassAppKeyFile
```

This diagnostic signs a short-lived App JWT and uses authenticated GETs to
check the installation and the named repository's association. It also
reports the public App bot user ID for `BASS_HERMES_ACTOR_ID`. It performs no
installation-token exchange or workflow dispatch. During daily runs, the
adapter requests a token bound to the one named repository and exact
permissions, then reads back its repository inventory before use. The token
stays in the adapter's memory. The model subprocess uses its own installed
Hermes sign-in and receives the reply, case type and current postcode.

Set `BASS_HERMES_ACTOR_ID` to the diagnostic's `github_actor_id`. The public
evidence reads use keyless endpoints. Retain the existing SMTP settings and
recipient.

Install from the full reviewed commit SHA after it is available locally, then
create the script-only native job once. For a later revision rerun the
installer with the same state and credential paths. The revised interpreter
prompt recognizes source-neutral pin replies through the existing decision
payload.

```powershell
python -B install_hermes_owner_decisions.py --revision $reviewedSha --hermes-home $hermesRoot --state-dir $bassDecisionState --hermes-python $hermesPython --github-app-id $bassAppId --github-app-key-file $bassAppKeyFile
# Run only if the dedicated job does not exist yet
hermes cron create '20 6 * * *' --name 'BassBeerMap owner decisions' --no-agent --script bass_owner_decisions_daily.py --interpreter $hermesPython --deliver local
```

For a source-neutral pin decision on an unverified location, give the full
street address and postcode on one line and explicitly approve the latitude
and longitude on the next, for example `Use the map pin at 52.123456, -2.123456`.
The case must already identify a CAMRA premises page and an FSA establishment.
GitHub re-fetches both by ID and checks the name, street and postcode. The
approved point must equal CAMRA's premises coordinate, be within 25 metres of
the FSA establishment point, and be distinct from the postcode fallback. The
result carries premises reference precision. A reply specifying Google Maps
requires proof of that exact marker and is held by this publisher. Historical
Google publication receipts still resolve against the exact recorded effects.

Address and postcode decisions must preserve the displayed point and
precision. Sources come from the bound case or committed venue evidence.
Postcodes.io supplies a fallback coordinate when the approved postcode lacks
one in the release. The publisher uses that coordinate only as a fallback.

For simple closure notices, GitHub can corroborate an amend, retain or withdraw
decision from the venue's committed CAMRA identity and street address. It
requires a dated closure or explicit dated reopening and a CAMRA page update
within 60 days. A withdrawal needs a reopening later than the notice's
publication date. Opening hours and expected reopening dates do not establish
that a venue has reopened. Complex trading facts and relocations of already
verified pins use dedicated review. Missing owner authority can prompt a
question. Missing, conflicting or unavailable independent evidence holds that
case for review or a later retry. The protected promotion rechecks the
original reply and re-fetches the evidence before publishing.

These read-only probes exercise the public adapters. They need neither GitHub
access nor a provider credential.

```shell
python -B -c "from venue_owner_evidence import Evidence; e=Evidence(); print(e.premises('https://camra.org.uk/pubs/three-crowns-willenhall-119695','119695')[:2]); print(e.fsa('863929')['BusinessName'])"
python -B -c "from datetime import date; from venue_owner_evidence import Evidence, camra_status; _, _, page = Evidence().premises('https://camra.org.uk/pubs/boot-freston-183172','183172'); print(camra_status(page, date(2026,12,9)))"
```

The second probe uses the date of the December 2026 reopening check. A later
edit to the source can make that historical probe hold.
The GitHub API exposes App attribution and the original comment timestamps.
Legacy receipts posted through the owner account are recognized by their
receipt format. An unmarked automated comment posted through the same account
with exactly the same language as a genuine decision has no separate identity
in GitHub. Keep automated comments on the workflow or App identity.

When the owner explicitly approves publishing a verified postcode ahead of a
source correction, record a `pdf_postcode_corrections` decision under the
original PDF venue key. Include the exact PDF SHA-256, original observation,
permanent venue ID, confirmed postcode and address, checked date, reviewer,
address source and owner comment URL. The importer applies only the postcode
change to that PDF, preserves both identity keys, and records the applied
decision in the registry. A subsequent PDF follows the normal source review.

For a reviewed name or locality change at the same postcode, an identity alias
can explicitly preserve the previous premises review. `search_aliases` keeps
approved names searchable while the map displays the current PDF name.

For a confirmed physical relocation, review and update the existing registry
entry's pin, independent reference coordinates and dated evidence together.
The normal gate deliberately blocks movements over 50 metres compared with the
previous release. Publish such a reviewed correction as a dedicated reviewed
data/code commit, run release validation and browser tests, and preserve the old
evidence in Git history. Remove `review_required` only after that human review.
Do not automatically restore a pin that external checks disputed.

## Scheduled integrity and manual research

CAMRA and Google are the two main comparison sources; FSA supplies supporting
information only. Google disagreements flag a manual review and never move a
pin automatically. A CAMRA match is not a claim that Google has also checked it.

`Map validation` starts daily at 06:47 London time through
[Windows Task Scheduler](WINDOWS_DIRECTORY_CLOCK.md) and supports manual dispatch.
Its historical filename is `weekly-map-validation.yml`. It
validates committed release assets and reads the visitor-facing release bundle
back from the live map. It has read-only repository permission: it does not
recheck sources, create candidate data, write map/alert state, publish, or send
venue notifications. A live mismatch fails the integrity run visibly.

The FSA audit, CAMRA research, and Google comparisons remain manually usable.
Research creates a validated candidate artifact only. It does not approve its
proposed pins or publish them; physical-location corrections use the existing
owner-reviewed correction workflow. Changed directory editions publish
through the import workflow. Routine integrity checks do not move or refresh
accepted physical evidence.

Release integrity and live serving are checked separately. An unreachable or
invalid live release fails the integrity run, but it does not re-publish
coordinate data or trigger a venue email. A genuinely rejected import creates
its own durable `BassBeerMap update rejected` issue while retaining the
previously published release.

### Google business listings

Every new venue and every material change to a venue's identity, supported
address or coordinates takes priority. After those checks, a changed import
can check up to 20 further unresolved venues, oldest first, subject to a
90-day cooldown. Unchanged venues with a verified business link are skipped.
An approved location change checks only affected venues.

The registry retains unfinished priority checks. If Google limits access or
the browser runs out of time, the existing daily PDF workflow resumes those
checks, including on an unchanged PDF. An unchanged download with an empty
backlog skips Google and publication. The same check inspects trading notices
for owner review. Google never moves a pin.

A named business at the expected postcode can raise a location question when
it disagrees with an independently supported building pin by at least 250 m,
or another supported site or reference pin by at least 500 m. An established
business link pointing to a different identity at the premises, or two
distinct venues claiming the same confirmed business, can also require review.
The owner sees the conflicting address and both map links. An owner decision
can acknowledge the exact finding under `google_conflicts` in
`audit/closed-review-decisions.json` with venue ID, snapshot, reviewer and reason.

The durable record lives with the venue ID in `venue-registry.json`.
The release embeds a business link only for its bound name, place and postcode.
The visitor link opens the identified Google business or searches by name
and address. Before storing a new ID, the lookup opens the exact outgoing link
and checks the business profile. Two directory rows may share that link when
their pub name, postcode, physical point and CAMRA premises record agree.
The importer records conflicting and inconclusive results in its
existing validation artifact. The directory requires no Places API credential.

### Optional Google research

The legacy Hermes browser comparison and its local evidence remain available
for targeted investigation. Run `hermes_google_runner.py --local-only` with
a separate state directory for diagnostics. Compare the named venue, full
address and marker with independent premises evidence before changing a pin or
writing a dated trading notice. Google search results and coverage statistics
do not publish visitor information or generate owner emails.

The previous daily 07:40 Europe/London job is `1353548e1bb7` under the
standard Hermes `default` profile. The cutover pauses that job using its
per-job scheduler lock. Its previous observations, receipts and credentials
are retained under `%LOCALAPPDATA%\hermes\bass-map-google`. The scheduled
directory import and live map check run on GitHub independently of this machine.

## Acceptance evidence after changes

1. Run the affected tests and the existing browser, handoff and location
   notification tests. Compare venue IDs and displayed coordinates before and
   after any release or frontend change.
2. Any change to the native Hermes schedule is a separate operator action on
   the exact fenced job; the GitHub integrity workflow does not own that job.
3. Open the live map, search for a venue and open its pin. For trading notice
   changes, also check active, due and removed notice behaviour. Store the
   commit and Actions run links.

## Review a trading notice

The **Trading notice review** workflow runs daily at 05:23 UTC. It opens one
case when a visible notice reaches `review_by` in UTC, including that day.
The PDF import and its outcome email run separately. The map displays dated
notice wording through the review date, then prompts visitors to check before
travelling. On rollout, notices that are still due and were mailed through the
coordinate queue receive the same one-time case and reminder as other due notices.

Follow the issue link and post a new comment from the repository owner account.
For an editorial advisory, a reply of `keep` on the original due case retains
the wording, attribution and source dates and sets the next review 14 days after
the reply's UTC date. A reply of `withdraw` removes the advisory and retains
the venue and pin. Each reply authorizes a change to the notice only. Trading
status and reopening claims require their own evidence.

For a simple closure-status notice, the reply options require current evidence.
The existing plain-language review for retention or reopening checks independent
CAMRA evidence for the same premises. The structured commands under **Owner
response** remain available for findings and amendments, with a current source
and what it establishes.
The workflow stages renewals, amendments and withdrawals through
checked-candidate promotion. The candidate changes the notice manifest and the
notice data in the public bundle. Its validation must succeed on the exact
candidate before the normal protected update to `main`.

The case shows whether it is waiting for evidence, staged for validation or
Pages, or publicly verified. It closes after the exact approved result is in
the current source and verified public bundle. The daily scan also recovers
missed comments and incomplete publication. Promotion and Pages recovery each
try at most once per UTC day and three times per decision, through the seven-day
follow-up deadline. After that, the case names the blocker and the owner follow-up.

Other plain-English replies and `cannot-verify` leave a trading case open for a
fresh command with evidence. A newer owner reply holds an earlier pending command
until clarified. Marked coordinate and held-postcode cases keep their existing
evidence and approval procedure. The review workflow acknowledges plain-English
replies there and posts one overdue reminder per outstanding reply after seven
UTC days. Those cases stay open for the owner to check against the published
result. If a reminder shows held SMTP delivery, check its original outcome and
dispatch with the case number and `confirm_sent` or `confirm_not_sent`.

For a targeted recovery on `main`, the repository owner can dispatch the
protected review with the trading reply targets, a JSON array of
`[issue number, original comment ID]` pairs. It verifies each original comment
and runs the normal checked release and public readback for those cases.

## Location tracking and alerts

Every release includes `location-review.json`: permanent venue ID, name, place,
postcode, first-seen date, last-check date, FSA/CAMRA results, specific failure
reason, reference source and status history. Resolved and removed records remain
in the register. The candidate gate requires every approximate pin to appear in
the active register. Lookup failures never mean a source has no listing unless
that source was actually searched.

`Location review notifications` runs after a changed import reaches Pages,
after successful owner approvals, and on relevant source pushes. It can also
be dispatched manually. An unchanged PDF check dispatches it when PDF disputes
need review or a same-source publication changes the review queue.
Rejected imports keep their separate `BassBeerMap update
rejected` issue and do not enter the location-email loop. The notification run
updates issue #5 as an index and receipt ledger, preserving its issue state. PDF publication emails
include outstanding location and PDF decisions. Between publications the
location workflow emails newly changed owner questions. Source outages, map-health and
Google diagnostics, old history and cleared decisions do not create email
questions. A changed venue is sent by itself; unrelated venue changes do not
repeat already acknowledged questions. Clearing a decision prunes its email
acknowledgement so a future recurrence can be sent again.

Issue #5 holds the case links and the notification receipt marker. The
committed `location-alert-state.json` is only a bootstrap seed for historical
SMTP receipts; ongoing acknowledgements do not write to protected `main`. Each
changed question is reserved on issue #5 before SMTP is attempted. Known
pre-send failures release the reservation when the issue update succeeds. A
timeout, refusal, or other failure during SMTP is treated as ambiguous and held
from automatic resend. Failure to record a later receipt also leaves the
pre-send reservation in place, preventing a duplicate.

The workflow reports SMTP acceptance, not inbox delivery or human use. For a
held item, check the actual mailbox outcome and manually dispatch the workflow
with `confirm_sent` or `confirm_not_sent`; the former records the receipt and
the latter releases the reservation for a new attempt. There is no automatic
retry claim for ambiguous outcomes. A quiet run still prunes cleared questions
from active receipt state, so a genuinely reappearing question can be sent
again. Notification failures fail visibly and open a separate GitHub issue.

The homepage must return successfully at `/`, match the pinned `index.html`
byte for byte, and contain the directory JSON, original PDF and problem-report
markers. If the homepage fails, the owner receives a separate email with the
observed reason, likely visitor impact, workflow run and a link to the homepage
health ticket. The venue and PDF channels use the verified directory files and
describe degraded homepage health when it affects the release they checked.
Corrupt or unavailable directory files prevent case synchronization and any
mail claiming the directory was verified.

Repeated observations of the same homepage fault stay quiet. The first healthy
readback closes the homepage ticket once any held mail attempt is resolved. A
recurring fault reuses the ticket. Resolve an ambiguous homepage send using
`homepage_resolution` in **Location review notifications** after checking the
mailbox. Use `uncertain_resolution` for delivery receipts on issue #5.

On a GitHub runner with a checkout of the feature branch and commit `139e632`
available, run the read-only acceptance from the repository root.

```sh
python -m tests.accept_live_readback
```

It uses real public GETs for the four visitor resources at that pinned
deployment. The command exercises venue routing, a PDF outcome and quiet reruns
with in-memory GitHub issues and SMTP. It requires no secrets and fails if the
directory files served by the site no longer match the pinned deployment.

The daily map check keeps its read-only integrity schedule, while
Google comparisons and the full independent FSA audit remain manually usable;
weekly research is manual-only.

Owner decisions also rebuild the independent report from saved comparisons,
including when an acknowledgment was already applied. This updates derived
classification only: source check dates, coordinates and approval facts are not
refreshed. Informational FSA differences do not become active health incidents.

## Fixing brown pins without AI

The PDF governs inclusion and all source listing fields. Import validation
compares the complete candidate against the PDF and checks the printed total
when present. If multiple source rows have the same identity and cannot yet be
represented by the release format, the import stops for review with all input
rows intact.

Reviewed `identity_aliases` link source spellings and postcodes to the same
permanent venue and pin. Alternative names and evidence-backed navigation
addresses are separate from the PDF fields. `postcode-overrides.json` supplies
lookup references for postcodes that the normal lookup cannot use. Previous
listing corrections, exclusions and duplicate decisions are kept as historical
evidence in `ingestion-decisions.json` and the registry. Trading notices use
`trading-notices.json`. Investigate discrepancies when they affect the identity
of the mapped building or the accuracy of its pin.

`Research unverified locations` runs on request. Supply a venue ID to investigate
one location, or leave it blank to check up to 30 postcode, reference and site
pins. The workflow saves candidates and source warnings as a review artifact.
Existing pins stay in place. A newly discovered named CAMRA point is a reference
location until the premises are identified.

For an exception, the repository owner checks the candidate's named address and
map, then posts the evidence-coded command from the venue's dedicated issue.
`Apply reviewed location` accepts one decision from the verified human repository owner.
It fetches fresh structured source evidence, rejects unrelated/distant/changed
candidates and verified relocations, stages the correction, validates all assets,
runs browser tests and publishes the reviewed location. It records the approval
comment, actor, source, date and previous pin against the same permanent venue ID.
Later source disagreements quarantine the location again and trigger an alert.

The first sync adopts open issues with an exact venue marker from the repository
owner or GitHub Actions, retaining their original text and comments. Evidence
refreshes update the case in place. The SMTP ledger continues to use the
existing question and upload receipts. Closed cases and their comments remain
available in GitHub history.
An owner can reopen a retained closed case if its evidence still needs a
decision. Changed evidence can open a successor while preserving the old case.

This is a human address/map review, not a colour-change button. A pub more than
6 km from the listed area or a relocation of an already precise pin requires a
dedicated review rather than bypassing the normal safeguards.

## Local checks

```
python -m unittest discover -s tests -v
python validate_directory_release.py --check-pdf
python validate_coordinate_verification.py --max-evidence-age-days 400
```

Set `RUN_BROWSER_TESTS=1` for headless Chrome tests. Set
`DIRECTORY_TEST_ROOT=candidate-release` to test staged assets with the current
HTML. `python ingest_directory.py candidate-pubs.csv --offline` skips external
venue enrichment; postcode lookups still run for previously unseen postcodes.

The GJ Muckers exception records the PDF's SK11 7NE versus CAMRA's Sunderland
Street SK11 6JL and preserves the independently checked location. Its directions
open the reviewed coordinates. Where a separate navigation address is verified,
the map can use that address while continuing to display the PDF postcode.
