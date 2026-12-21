# BassBeerMap Maps owner approval

The [production pin review](BASS_PIN_REVIEW.md) uses the same named-listing issues and protected owner reply path. Its exact-panel threshold is over 10 metres. The installed Windows audit retains its own threshold and receipt format.

The installed read-only Maps audit and its case consumer still pass verified observations to the App-authenticated, issue-only intake. Intake looks up the original issue by venue and discrepancy kind, checks the immutable issue ID and bot anchor, and keeps any existing body, replies and receipts. Repeated material evidence uses that issue. Duplicate or conflicting identities stop processing. Materially new named evidence can reopen a bot-closed issue, subject to the existing owner-reply and closure checks. Charles Roe and other trading cases stay with the existing trading workflow.

An isolated Maps temporary-closure observation can be covered by a published operator statement that the same venue stopped trading as a pub, provided the notice has no review date. Intake requires the accepted named Maps CID, the exact observation fingerprint and a marker consistent with the published pin. A competing finding or an uncertain audit-part boundary preserves ordinary intake. When no case exists, intake returns the existing V4 `separate_trading_review` disposition with null issue and review date and the reason `published_operator_cessation`.

After promotion, the repository owner can dispatch `trading-notice-review.yml` on protected `main` with `maps_issue` set to one original issue number and `maps_overlap=preview`. Check the resulting `inventory_sha256` in the job log and dispatch again with that fingerprint as `maps_overlap`. The workflow reconstructs the original audit body and anchored bot comment from the historical main revision, and checks the current public release, published notice and issue inventory. Its only writes are the settlement receipt and closure of the selected issue. The overlap run is excluded from the venue inbox completion trigger. Reuse the same approved fingerprint after an interrupted response while the approved main revision and issue inventory still match. A later main revision invalidates that fingerprint. GitHub exposes separate thread-read and closure calls, so the final readback also checks for activity racing the closure.

Run the offline projection, canonical intake fixture, settlement and receipt verification with `python -B -m unittest discover -s tests -p test_bass_maps_cases.py -v`. Run the inbox trigger checks with `python -B -m unittest discover -s tests -p test_venue_inbox.py -v`.

The scheduled venue publisher reviews up to four original Maps cases per run, rotating through the open set. An existing targeted recheck stays in the browser queue at its recorded time. A technical failure leaves the evidence budget available and issues a fresh token for the next eligible browser run. After the bounded checks the publisher reads the exact Google Maps business panel on GitHub Actions. The Windows audit category and URL identify candidates for this read. The issue journal records the panel name, displayed address and parsed postcode, CID, Place ID when present, direct link, marker coordinates, observation time and comparison with the published details. The Windows V4 receipt still carries the existing follow-up status and check fields.

The publisher asks about one field at a time when the evidence supports a distinct correction or multiple verified Maps listings need a choice. The issue and its email show the published values, the checked proposal or choices, and the supporting sources. The publisher records an evidence-only disposition when the present settings have no actionable correction. This requires no owner reply and creates no email reservation. The publisher progresses through remaining fields without asking again about settled directions or a settled pin.

The owner can use these replies on the GitHub issue.

- **Approve** accepts the exact visible recommendation on the latest scoped question.
- **Keep existing** or **Reject** closes that field as retained.
- When asked to choose among Maps listings, reply with the CID of the listing to use.
- **Keep existing postcode. Omit number.** retains the published postal directions when their street has no house number. The publisher records the owner’s choice on the issue without sending an email or publishing a change.
- **Change the directions postcode to WA3 2ED** uses the street identified in the question. **Use 248 Slag Lane, Lowton, WA3 2ED** supplies a full correction. An explicit directions instruction requires no additional proof from the owner. The candidate records the original owner comment and keeps the PDF row, saved pin and Maps link.
- **Use Maps CID 1221552436467286255** or a full Google Maps CID or named-place URL supplies a visitor-link correction on a Maps link question. The publisher verifies the named business and exact public visitor destination. A separate, explicit instruction on a pin question is required to move the pin to the exact marker for the currently published listing.

Ordinary replies use the existing GitHub owner event and scheduled recovery. The publisher checks the owner identity, immutable issue binding, original unedited comment, exact visible proposal, and current release again before promotion. A new material assessment or superseding reply invalidates the earlier authority. Ambiguous or cross-field answers receive one clarification on the issue. Old explicit choices remain readable by the publisher. The existing Hermes interpreter handles its original venue and trading markers. Maps replies use deterministic parsing in the protected publisher, so the installed owner adapter and the Maps V4 audit and intake contracts need no upgrade for this change.

Google Maps is the primary evidence for the visitor address, link and marker. Operator, CAMRA and Food Standards Agency records are supplementary when the venue identity or details are unclear. An absent, conflicting or duplicate FSA record has no effect on a supported Google proposal. Agreement with Google keeps the published details and needs no mail. A material conflict stays visible for review. Technical, ambiguous and unavailable results are recorded separately and can be retried. Approval of a recommendation is tied to the checked panel. The protected publisher rechecks that evidence before promotion. A changed proposal requires a reply after its replacement question. The original issue retains earlier evidence and replies.

A strictly bound saved panel can show only an outward postcode. The journal copies the displayed address and records partial agreement when the outward postcode, numbered street and marker agree. A full postcode is required to authorise a Google-backed change or record full visitor readback. Locality-only text leaves the published street in place. Spelling changes such as Victoria Rd to Victoria Road and adding a street to otherwise unchanged postcode directions need no question. Where Google and the published directions give different house numbers, the question identifies both addresses and the relevant supplementary source.

An address feature labelled Building is recorded as a non-authoritative Google observation. After two completed targeted checks, an ambiguous case can finish as evidence-only when supplementary evidence and audit history support no material correction. The disposition records the unresolved identity. A technical failure keeps the case retryable, including when discovery also encountered a Building panel. A material conflict remains visible for review. Confirmed material holds and exhausted ambiguous leads wait for new audit evidence or a single-case notice dispatch.

Public changes run through the existing validation and protected promotion. The publisher reads back the exact public assets and the rendered directions address or Maps visitor flow before recording the effect. A case closes only after all its fields are settled. Pending readbacks recover through the existing receipts without restaging an already published change. After the email reservation, delivery retries are limited to confirmed failures before sending. An accepted or uncertain send blocks further sends for that issue field. The current decision stays visible on the original issue.

## Original cases

| Issue | Existing review |
| --- | --- |
| [#55 Waveney](https://github.com/bristolbagpiper/BassBeerMap/issues/55) | Directions are already published as 132-134 Bridge Road, NR33 9JT. PDF postcode NR32 3LN and the saved building remain in place. The Maps name and link still have their own review. |
| [#56 Rams Head](https://github.com/bristolbagpiper/BassBeerMap/issues/56) | Published WA3 2EY with no directions street. The CAMRA postcode remains visible as a discrepancy. The original owner reply requests retention. |
| [#57 Lime Kiln](https://github.com/bristolbagpiper/BassBeerMap/issues/57) | PDF DE4 4RF and directions DE4 4FR serve distinct fields. Check the visitor link and marker comparison. |
| [#58 Red Lion, Hollington](https://github.com/bristolbagpiper/BassBeerMap/issues/58) | Approved saved point. Pub menu and PDF use DE6 3HA, CAMRA uses DE6 3AG. |
| [#59 White Hart, Tean](https://github.com/bristolbagpiper/BassBeerMap/issues/59) | Approved saved point. PDF ST10 4DZ and CAMRA ST10 4DY. |
| [#60 Grey Horse](https://github.com/bristolbagpiper/BassBeerMap/issues/60) | Approved saved point. PDF DH8 6NF and CAMRA and FSA DH8 6NE. |
| [#61 Amber Hotel](https://github.com/bristolbagpiper/BassBeerMap/issues/61) | Directions use DE55 7LL. Review the current visitor link against the original Maps observations. |
| [#62 1852 Brewery Co](https://github.com/bristolbagpiper/BassBeerMap/issues/62) | Reviewed alias and point, matching published and observed CID. Exact visitor readback can settle the reported comparison. |
| [#63 Nelson Inn](https://github.com/bristolbagpiper/BassBeerMap/issues/63) | Directions use ST8 6PW and PDF uses ST8 6PH. Earlier review retained the discrepancy for follow-up. |
| [#64 Arkwrights](https://github.com/bristolbagpiper/BassBeerMap/issues/64) | Reference DE56 1AP and PDF DE56 1UP. The published and observed CIDs agree. |

Waveney’s existing registry decision, protected commit and issue receipts remain in the reimport and recovery paths. Historical readback checks the existing effect. The automatic directions mutation and its workflow input have been retired.

## Offline verification

Run with the project’s installed Python dependencies. The replay uses checked-in release and provider fixtures, an in-memory GitHub transport, a mock sender and protected promotion and Pages boundaries. It sends no email or repository writes.

~~~powershell
python -B -m unittest -v tests.test_bass_maps_cases tests.test_bass_maps_owner tests.test_bass_maps_directions
python -B -m unittest discover -s tests
python -B -m tests.rehearse_google_primary --issues .audit-fixture/issues.json --comments .audit-fixture/comments.json
python -B -m tests.bass_acceptance
git diff --check
~~~

For the earlier obsolete-notice operation, run `python -B -m tests.rehearse_maps_inventory --issues <obsolete-issues.json> --comments <obsolete-comments.json>` with the historical snapshot that includes #55 and #57–64 before closure. That rehearsal simulates closure, confirms a second pass makes no writes, and verifies that the next intake receipt refreshes cached follow-ups. Each successful line gives an issue number and its inventory fingerprint.

The Google-primary rehearsal uses the original closed threads for #68–76 with injected panel responses and in-memory GitHub and mail boundaries. It verifies unchanged closed cases, a targeted reopen after interruption, material proposals and held outcomes. Its output gives the issue number and mock outcome only. Live Google panels require separate verification.

## Reassess a closed evidence-only case

On protected main, the repository owner can use the existing Trading notice review workflow with `maps_issue` set to one of #68–76 and the other Maps inputs blank. The notice job checks the original bot case, the five unchanged comments, the two visits, the evidence-only closure and the release binding. It appends a new assessment only to that issue. A supported correction can reopen the original case and send the scoped owner question. A material conflict can reopen it for investigation. Agreement, including the strictly bound partial result, leaves the case closed. An inconclusive evidence-only disposition also leaves it closed when the checks establish no material correction. A technical failure leaves a retryable hold. The job rechecks the proposed evidence before recovering an interrupted reopen. It reports completion after a disposition or confirmed question delivery and preserves the original issue through owner handling. The notice job performs no candidate staging or publication.

## Reconcile on protected main

Run the offline rehearsal against the saved inventory before dispatch. Once the reviewed code is on protected main, use the repository owner’s existing GitHub session to dispatch the Trading notice review workflow for **one** case, starting with #55. The `maps_reconcile` input selects the issue-only step, which has no mail configuration. The fingerprint binds the original issue, the full saved comment thread and the venue’s release and registry entries. The workflow checks this inventory, the question and its delivery receipt, and the current public release before recording its evidence-only disposition.

~~~powershell
$repo = 'bristolbagpiper/BassBeerMap'
$issue = 55
$fingerprint = Read-Host "Enter the successful rehearsal fingerprint for issue $issue"
gh workflow run trading-notice-review.yml --repo $repo --ref main -f "maps_issue=$issue" -f "maps_reconcile=$fingerprint"
gh run list --repo $repo --workflow trading-notice-review.yml --branch main --event workflow_dispatch --limit 5 --json databaseId,createdAt,status,url
$runId = Read-Host "Enter the databaseId for the dispatch for issue $issue"
gh run watch $runId --repo $repo --exit-status
gh run view $runId --repo $repo --log
gh issue view $issue --repo $repo --json state,stateReason,url,comments
~~~

Verify that the run reported `closed`, the issue is closed as completed, and one new evidence-only journal entry explains the retained settings. The same fingerprint reports `already-reconciled` on a repeat. Stop on a held or superseded result and review the current thread before dispatching anything else. After each successful verification, repeat the single-case procedure for one of #57–64 with its own fingerprint. #56 already has its owner disposition and is closed. #65–67 are trading cases. The separate Google-first notice route covers #68–76.

The receipt reader in the Maps case consumer must include this change for a scheduled audit to clear stale local follow-ups for venues absent from its projection. Use the existing case-consumer release process. The receipt format remains compatible with earlier readers, which continue to refresh venues included in the projection.

### Retire a directions notice caused by a repeated postcode

Use the same owner-only `maps_issue` and `maps_reconcile` inputs for a delivered, unanswered first pin-review question about a repeated postcode. The workflow checks the original bot history and accepted delivery, current directory and registry binding, fresh exact Maps panel, and the public venue marker and directions link. It appends a no-change disposition and closes the original issue as completed. If the panel, thread, or current release cannot be verified, leave the case open.

Rehearse with complete copied REST inventory and a recorded panel JSON object containing `cid`, `title`, `address`, `lat`, `lng`, and optionally `place_id`. The command prints the scoped token only after the simulated closure and a quiet repeat. GitHub edit history, Pages and visitor readback are simulated. The protected action performs those checks again using live evidence.

~~~powershell
python -B -m tests.rehearse_maps_decisions --issues <issues.json> --comments <comments.json> --issue <number> --formatting-panel <recorded-panel.json>
~~~

## Scheduled publisher investigation follow-up

The scheduled publisher classifies the open, anchored journal inventory before taking its four-case batch. Authenticated, due approvals and pending verification or closure take precedence, followed by due technical assessments and then other actionable work. Each priority group rotates by date. If the batch would leave a priority group out, one slot goes to an otherwise unrepresented group. The original approval and publication paths verify the reply, evidence, candidate and rendered result again before any effect.

Reserved Windows checks, pin-owned investigations, exhausted or premature retries, conflicted bindings, locked threads and stale or edited decisions are held outside the batch. An exact staged effect still receives publication readback after its release changes the original question binding. An approval with an independent evidence failure keeps its original reply. Material changes to the recorded evidence can resume its bounded check without a new vote. The structural V4 Windows receipt continues to carry the established fields, status and browser reservation. Investigation clocks stay in GitHub journals.

The publisher may close on verified evidence that settles the remaining fields, or post one supported field decision and use the existing reserved email path. Unresolved identity, conflicting evidence and provider failures never authorize a venue change. Three counted attempts per evidence scope, at most one per UTC day, lead to an explicit hold if evidence remains inadequate. Reevaluation can follow a material change in recorded evidence, or an existing targeted Maps review can supply a new observation. Approved publication and readback use their existing recovery rules.

### Offline acceptance

From the checkout root, run the focused suite with an available offline Python 3.12 environment.

```text
uv run --offline --no-project --python 3.12 --with-requirements requirements.txt --with tzdata --with cryptography python -B -m unittest tests.test_bass_pin_review tests.test_bass_maps_owner tests.test_venue_inbox_maps tests.test_bass_maps_cases tests.test_maps_journal_presentation tests.test_windows_pin_review
```

To rehearse selection with complete, separately exported issue pages and a comment array for every issue number, supply the exports from outside the checkout.

```text
uv run --offline --no-project --python 3.12 --with-requirements requirements.txt --with tzdata --with cryptography python -B -m tests.rehearse_investigation_lifecycle --issues <issues.json> --comments <comments.json> --day YYYY-MM-DD
```

The diagnostic reports publisher order, queue protections, pin and pair eligibility, and selection for an already-processed PDF and an empty cache. It assumes publisher email is enabled. Pass `--no-mail` to match a disabled email setting. The projected clocks assume each selected investigation is reached and its existing unresolved outcome persists. The diagnostic reads the exported arrays and checked-in release only. REST captures can identify apparent original replies. Production also requires GitHub edit metadata, and the diagnostic reports the batch supported by captured edit attestations separately.

The Windows pin clock pins `bass_pin_review_run.py` by blob. Restage that gate against the reviewed revision before relying on production daily dispatch. Follow the existing staging and release procedures.

## Reply directly on a Maps investigation

The repository owner can post a new comment on the original open GitHub Maps issue even when the issue has no question. Ordinary capitalization and spacing, plus a final period or exclamation mark, are accepted. Use one decision in the comment. Quoted replies, edited comments and ambiguous instructions are held. Existing proposal-specific reply formats still work.

| Reply | Effect |
| --- | --- |
| `Everything is correct` | Keeps the listing as published and closes the issue with an owner receipt. Any unverified business identity or link keeps its existing verification status. |
| `The pin is correct` | Keeps the saved pin. The issue closes if the remaining fields have no distinct recorded conflict. Otherwise the receipt names the fields still open. |
| `Use this address instead: <street>, <postcode>` | Checks the street and full UK postcode against the venue’s existing Maps evidence route. A matching address may be published for visitor directions after protected validation. The issue records a correction only after exact public and rendered readback. The PDF is preserved. The street and postcode can also appear on separate lines. A reply without the address gets one clarification on the issue. |
| `These are duplicates` | On a pair issue, lists both records and gives an exact reply for choosing either survivor. On a single-listing issue, asks for the second listing’s ID or link. |
| `Ignore this discrepancy` | Closes the recorded discrepancy on that issue while keeping the current public listing or pair. Materially changed evidence may be reviewed again. |

On a pair issue, reply `Keep listing <venue-id> as the survivor` using the ID from the posted options. The receipt records the survivor and proposed alias on the same issue. Both listings stay published pending directory review.

A consumed direct decision retires a queued browser recheck for that issue. For a partial decision, the issue can remain open after the browser request has ended.
