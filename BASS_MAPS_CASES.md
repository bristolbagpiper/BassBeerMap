# BassBeerMap Maps audit follow-through

The installed, read-only Maps browser audit supplies a digest-verified observation and status pair. The existing no-agent case consumer rebuilds the full report and dispatches typed evidence through the same repository App. The issue-only workflow binds each operation to the App actor, live release, venue signature and immutable issue identity. The existing authenticated venue publisher handles original replies, public changes and verified closure. Charles Roe stays with its trading-notice review.

The case comment records separate decisions for the directory source postcode, the reviewed directions address, and the Maps name, link and point. A saved pin approval covers the point. A published directions address can settle a recorded directions discrepancy without changing the directory input or asserting postal delivery. A label in a Maps URL is a comparison clue. A marker comparison requires an identity-bound coordinate in the place data. A camera centre supplies no marker evidence.

## Lifecycle

- The first V4 assessment uses the current release, applicable recorded reviews, and the verified audit projection. Existing issue bodies, immutable IDs and replies are preserved.
- Open Maps questions become eligible for the targeted audit at 06:00 UTC on the following day. The existing 07:40 Europe/London browser job gives up to ten due venues priority within its normal 45-venue cap. It tries the published CID for a venue that has one and uses the verified venue search otherwise. Oldest eligible requests run first. Eligibility is an earliest time, subject to the scheduler and cap.
- The case job stores the next due time, attempt and request token in `maps-followups.json` and writes the queue to `maps-recheck-requests.json` in the audit state directory. The audit verifies its input and output, then saves one result file per selected token. That result identifies the exact venue binding and browser and audit execution. An attempted unavailable result and a selected venue the browser failed to reach are recorded separately. An audit that does not run leaves the request due.
- The case job reconciles a targeted result even when the ordinary audit receipt is complete or the current scan produced no usable snapshot. After the first unresolved result, the next targeted check becomes eligible at 06:00 UTC on the following day. After two results, the existing daily publisher takes over, including cases with legacy exhausted, postal or reply holds.
- Search-only repeats, unavailable results, camera movement and new audit IDs alone do not reset the budget. A materially different, identity-bound named comparison can reopen the same automation-closed issue for review. Human closures and a newer unprocessed owner reply hold automatic reopening. Issue identity or release mismatches hold the operation. Targeted outcomes older than fourteen days require review.

## Original owner replies and publication

The existing venue publisher reviews candidates on its 05:23 UTC GitHub schedule and processes owner replies on their original issue. It binds one outstanding question to the immutable issue, evidence generation, field and exact published state. GitHub REST and edit metadata must agree on the latest owner-authored original reply. Older, edited, superseded, non-owner and out-of-scope replies never authorize a change. The issue records an unrecognised reply once and retains the original response choices. An explicit decision to retain a field is recorded as owner disposition.

The publisher checks the named Food Standards Agency establishment and compares any available bound CAMRA source. A conflicting address cannot authorize publication. The directions question can accept a full address and numeric FSA establishment for a fresh check, or the explicit choice to retain the current directions setting. A verified directions change changes only the directions field. The PDF postcode remains the directory input and the website displays the directions address separately.

Maps audit distance and URL labels supply leads. The publisher checks exact business, address and identity-bound marker evidence in an anonymous Google panel, checks the published CID and competing candidate CIDs, and verifies the rendered BassBeerMap marker and visitor destination. A CID and a nearby point alone never settle the visitor question. If the evidence is insufficient to propose a change, the publisher asks about the current link setting or published point. A link-only approval retains the saved BassBeerMap point. A marker change requires a separate explicit reply for the current verified CID.

Every data change runs through the existing protected candidate, fresh evidence re-check and Pages readback. Directions publication also reads the rendered address. A Maps link or marker change must read back the exact rendered visitor destination. Three failed rendered readbacks return the field to publisher review for a fresh disposition, without repeating the publication. An unavailable exact public release is checked on each daily review with a bounded Pages retry. Evidence errors retry on the next two daily reviews for the same original. A fresh original can provide new evidence or explicitly retain the field. The publisher records the closure reason and retries a missed close against the same issue.

The issue question and reply path operate with email disabled. After acceptance, the existing scheduled publisher can send one email per issue field when `BASS_MAPS_OWNER_EMAIL=1`. The email points to the original issue. Delivery retries only confirmed failures before sending, at most three attempts. An uncertain delivery or a reply stops subsequent sends for that field. The case workflow has no SMTP credentials or publication permission.

Cases absent from the verified projection appear in `unmatched_cases`. A V2 or V3 receipt by itself cannot establish the original observations needed to migrate an unmatched case.

## Activate and verify Waveney directions

The approved directions policy is scoped to original named-listing issue #55, GitHub issue ID `6906820619`, and venue `v-082c00f2-cff9-55ca-ac80-fb375cbc5f78`. It binds the saved building at `52.473285139999994,1.70988504` to the recorded owner confirmation. Only this policy's allowlisted Craft Union, FSA and CAMRA address reads accept a maximum effective HTTP age of 24 hours. With both headers present, the publisher uses the greater of `Age` and the elapsed time since `Date`. A single valid header is sufficient. Missing both, duplicate or malformed headers, and a future `Date` hold the check. The usual 300-second `Age` rule still applies to identity, pin, trading and other evidence reads.

If the Craft Union pub page exceeds the 24-hour limit, the publisher tries the official `/contact` page once with the same freshness, named-premises and address checks. The evidence records which page supplied the address. If both pages are stale, the publisher reports `operator-homepage-and-contact-stale-evidence-response`.

The publisher requires at least one independent address for the same named premises. It checks FSA establishment `1592613`, CAMRA pub `133832` and its recorded canonical Waveney route, and the explicit address, if available, on the named Google business panel. A stale FSA or CAMRA response is unavailable for corroboration. A matching Google panel counts as independent address evidence. An actual panel street or postcode disagreement holds the policy for investigation. Search results, URL labels and pins only identify which panels to visit. The checks use anonymous provider requests and the existing browser.

The candidate changes only the venue's directions decision in `venue-registry.json` and its public projection in `directory-release.json`. The original PDF and CSV retain `NR32 3LN`. The public venue details show `132-134 Bridge Road, NR33 9JT` as the directions address. The existing Google Maps button continues to use the same destination. The protected publisher rechecks the original issue and provider evidence before promotion. It evaluates freshness against the current clock and keeps the original decision date in the candidate. HTTP freshness headers stay out of the candidate and journal. The automatic journal marks the postcode settled after reading back the exact public data and both postcode fields on the desktop and mobile map. This journal entry records the source evidence and candidate. The issue remains open for its Maps name and link review.

After the implementation has passed review and is present on protected `main`, use the repository owner's existing `gh` session to run the single-case activation. Use the run ID returned or listed for that dispatch. This path skips the other case, trading notice and email steps.

~~~powershell
$repo = 'bristolbagpiper/BassBeerMap'
gh workflow run trading-notice-review.yml --repo $repo --ref main -f directions_issue=55
gh run list --repo $repo --workflow trading-notice-review.yml --branch main --event workflow_dispatch --limit 5 --json databaseId,createdAt,status,url
gh run watch $runId --repo $repo --exit-status
gh run view $runId --repo $repo --log
gh issue view 55 --repo $repo --json state,comments
~~~

Accept the first run when its scoped step reports `directions-verified-case-open`. Check the journal's candidate SHA, directions evidence and `Postal directions · directions readback`, plus the open issue and its independent Maps fields. Dispatch the same command again as a new run. Expect `directions-already-verified` with the same issue journal and no new candidate. If the first run stops at `awaiting-exact-release-assets` or `awaiting-rendered-directions`, the same dispatch on `main` can recover the existing candidate's readback. A `directions-evidence-held` result identifies the evidence problem in the run log. The ordinary 05:23 UTC publisher uses the same policy and can complete or recover the scoped case.

Offline regression and import replay use the current checkout, provider fixtures and a mock issue thread.

~~~powershell
python -B -m unittest -v tests.test_bass_maps_directions
~~~

The following public inventory cross-check used the branch base `1c1afa97e630ad5397d7a6675dc9b544dc690cab`. The case numbers and immutable bot anchors were checked against the live public issue threads. The expected steps below are provisional until the original local observations and the captured baseline pass inventory replay.

| Case | Scope already recorded | Expected first step |
| --- | --- | --- |
| [#55 Waveney](https://github.com/bristolbagpiper/BassBeerMap/issues/55) | Saved point approved. PDF uses NR32 3LN and CAMRA and FSA use NR33 9JT. | Target the named listing. Independent directions postcode and public link remain open. |
| [#56 Rams Head](https://github.com/bristolbagpiper/BassBeerMap/issues/56) | Saved point approved. PDF uses WA3 2EY and CAMRA uses WA3 2ED. | Recheck the published CID directly. Independent directions postcode remains open. |
| [#57 Lime Kiln](https://github.com/bristolbagpiper/BassBeerMap/issues/57) | PDF DE4 4RF and reviewed directions DE4 4FR serve distinct purposes. | Recheck the published CID, which differs from the audit candidate, and compare its marker. |
| [#58 Red Lion, Hollington](https://github.com/bristolbagpiper/BassBeerMap/issues/58) | Saved point approved. Pub menu and PDF use DE6 3HA, CAMRA uses DE6 3AG. | Recheck the published CID. Independent directions postcode remains open. |
| [#59 White Hart, Tean](https://github.com/bristolbagpiper/BassBeerMap/issues/59) | Saved point approved. PDF uses ST10 4DZ and CAMRA uses ST10 4DY. | Recheck the published CID. Independent directions postcode remains open. |
| [#60 Grey Horse](https://github.com/bristolbagpiper/BassBeerMap/issues/60) | Saved point approved. The earlier Maps marker decision covers its recorded comparison. PDF uses DH8 6NF and CAMRA and FSA use DH8 6NE. | Target the Maps candidate. Independent directions postcode and public link remain open. |
| [#61 Amber Hotel](https://github.com/bristolbagpiper/BassBeerMap/issues/61) | Directions use DE55 7LL. A public link identifies The Amber and the audit retained a search. | Recheck the published CID directly for the name, listing and point. |
| [#62 1852 Brewery Co](https://github.com/bristolbagpiper/BassBeerMap/issues/62) | Reviewed alias, published and observed CID match, directions use LE18 2DH, and the saved building point was reviewed. | Confirm the exact named panel and rendered visitor destination before settling the Maps fields. |
| [#63 Nelson Inn](https://github.com/bristolbagpiper/BassBeerMap/issues/63) | Directions use ST8 6PW, PDF uses ST8 6PH, and the earlier review expressly retained the discrepancy for follow-up. | Target the named listing. Independent postcode and public link remain open. |
| [#64 Arkwrights](https://github.com/bristolbagpiper/BassBeerMap/issues/64) | Published and observed CID agree. The reviewed DE56 1AP reference is separate from PDF DE56 1UP and the release has no directions address. | Target the published CID. The unresolved directions address stays open. |

## No-write acceptance

Run from this implementation worktree using the installed Python. An exact historical replay uses the matching production release checkout and an `--as-of` timestamp within 48 hours after the retained scheduled execution. Without `--as-of`, the command enforces freshness against the current clock.

~~~powershell
& $python -B -m unittest discover -s tests -v
& $python -B -m unittest -v tests.test_bass_maps_owner tests.test_bass_maps_cases tests.test_hermes_google_audit tests.test_venue_owner_worker tests.test_venue_owner_maps
& $python -B -m tests.accept_bass_maps_cases --audit-state $auditState --release-root $releaseCheckout --git $git --inventory $baselineIssues --expected-count 10 --as-of $replayUtc
& $git diff --check
~~~

Use the captured `cache/scratch/maps-followthrough-baseline.json` as `$baselineIssues`. Inventory mode checks current issue bodies and anchors by anonymous GitHub GET, rebuilds the real observation projection, and then uses a local mock for all issue operations. It prints the disposition and UTC due time for each case and requires a repeat with zero mock writes. Run the same command with `--live` in place of `--release-root` and `--git` to verify the release served by Pages against current main. The checkout must still serve the same release as the retained evidence for that replay to work.

The regression tests cover V2 replay and upgrades from both old pinned install inventories, due and overdue targeted results, an entirely unavailable batch, original reply authorization, retained and rejected changes, evidence retries, exact public readback, and recovery after a lost close write. The browser smoke suite exercises the public directions address alongside the unchanged PDF postcode and named Maps link.

## Installation and replay after review and promotion

Both existing pinned Maps jobs need the reviewed commit. Upgrade the browser audit job using `install_hermes_google_audit.py`, then upgrade the case consumer using `install_hermes_bass_maps_cases.py`. Keep their existing native job IDs, scripts, schedules and state paths. The installers verify the prior committed launcher and app inventory before replacing the launchers. The owner route runs from the promoted repository in the existing GitHub workflow. The native owner-reply job and its pinned launcher require no upgrade.

~~~powershell
$auditArgs = @(
    '--revision', $revision, '--git', $git, '--state-dir', $auditInstall,
    '--runtime', $auditRuntime, '--job-id', $auditJobId
)
$caseArgs = @(
    '--revision', $revision, '--git', $git, '--hermes-home', $hermesHome,
    '--hermes-python', $casePython, '--audit-state', $auditState,
    '--state-dir', $caseState, '--github-app-id', $appId,
    '--github-app-key-file', $appKeyPath, '--job-id', $caseJobId
)
if ($sitePackages) { $caseArgs += @('--hermes-site-packages', $sitePackages) }
& $auditPython -B install_hermes_google_audit.py @auditArgs
& $auditPython -B install_hermes_google_audit.py @auditArgs --check
& $casePython -B install_hermes_bass_maps_cases.py @caseArgs
& $casePython -B install_hermes_bass_maps_cases.py @caseArgs --check
~~~

Use the full promoted SHA and the existing launchers' configured interpreter, runtime, paths and job IDs. `$auditInstall` is the directory containing the browser launcher, and `$auditState` is its `state` child. Use the exact checkout path already bound to the installed consumer. Keep the old receipts and existing issue inventory in place. Wait for old intake workflows to finish before upgrading.

A fresh, release-matching audit with a completed V2 or V3 intake receives one separate content-addressed V4 receipt. Reconciliation reuses the authenticated issues, records the lifecycle once, and leaves the old receipt files intact. If the recorded snapshot is stale, let the ordinary audit run first. After the case job's first dispatch, inspect the corresponding GitHub Actions artifact and its local receipt. On the next scheduled passes, check the queue, the browser execution-bound result, and the matching issue journal revision. Compare the issue IDs and write counts across repeat runs. Keep any unmatched or held cases visible in the readback.
