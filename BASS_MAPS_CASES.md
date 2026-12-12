# BassBeerMap Maps owner approval

The installed read-only Maps audit and its case consumer still pass verified observations to the App-authenticated, issue-only intake. Intake looks up the original issue by venue and discrepancy kind, checks the immutable issue ID and bot anchor, and keeps any existing body, replies and receipts. Repeated material evidence uses that issue. Duplicate or conflicting identities stop processing. Materially new named evidence can reopen a bot-closed issue, subject to the existing owner-reply and closure checks. Charles Roe and other trading cases stay with the existing trading workflow.

The scheduled venue publisher reviews up to four original Maps cases per run, rotating through the open set. An existing targeted recheck stays in the browser queue at its recorded time. A technical failure leaves the evidence budget available and issues a fresh token for the next eligible browser run. After two actual checks the publisher reviews what the evidence established and records any evidence-only retention on the original issue.

The publisher asks about one field at a time when the evidence supports a distinct correction or multiple verified Maps listings need a choice. The issue and its email show the published values, the checked proposal or choices, and the supporting sources. The publisher records an evidence-only disposition when the present settings have no actionable correction. This requires no owner reply and creates no email reservation. The publisher progresses through remaining fields without asking again about settled directions or a settled pin.

The owner can use these replies on the GitHub issue.

- **Approve** accepts the exact visible recommendation on the latest scoped question.
- **Keep existing** or **Reject** closes that field as retained.
- When asked to choose among Maps listings, reply with the CID of the listing to use.
- **Keep existing postcode. Omit number.** retains the published postal directions when their street has no house number. The publisher records the owner’s choice on the issue without sending an email or publishing a change.
- **Change the directions postcode to WA3 2ED** uses the street identified in the question. **Use 248 Slag Lane, Lowton, WA3 2ED** supplies a full correction. An explicit directions instruction requires no additional proof from the owner. The candidate records the original owner comment and keeps the PDF row, saved pin and Maps link.
- **Use Maps CID 1221552436467286255** or a full Google Maps CID or named-place URL supplies a visitor-link correction on a Maps link question. The publisher verifies the named business and exact public visitor destination. A separate, explicit instruction on a pin question is required to move the pin to the exact marker for the currently published listing.

Ordinary replies use the existing GitHub owner event and scheduled recovery. The publisher checks the owner identity, immutable issue binding, original unedited comment, exact visible proposal, and current release again before promotion. A new material assessment or superseding reply invalidates the earlier authority. Ambiguous or cross-field answers receive one clarification on the issue. Old explicit choices remain readable by the publisher. The existing Hermes interpreter handles its original venue and trading markers. Maps replies use deterministic parsing in the protected publisher, so the installed owner adapter and the Maps V4 audit and intake contracts need no upgrade for this change.

An affirmative postal recommendation requires a checked address. A changed proposal requires a reply after the replacement question. Provider outages hold the existing question for a retry. The original issue retains superseded questions and replies as history.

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
python -B -m tests.rehearse_maps_inventory --issues .audit-fixture/issues.json --comments .audit-fixture/comments.json
git diff --check
~~~

The inventory rehearsal accepts the saved GitHub API issues array and an object mapping issue numbers to complete comment arrays. It checks the nine obsolete notices, simulates the close and confirms a second pass makes no writes. It also verifies that the next normal audit intake receipt refreshes cached follow-ups even when the rotating audit omits the closed venues. Each successful rehearsal line gives an issue number and its inventory fingerprint.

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

Verify that the run reported `closed`, the issue is closed as completed, and one new evidence-only journal entry explains the retained settings. The same fingerprint reports `already-reconciled` on a repeat. Stop on a held or superseded result and review the current thread before dispatching anything else. After each successful verification, repeat the single-case procedure for one of #57–64 with its own fingerprint. #56 already has its owner disposition and is closed. #65–67 are trading cases and #68–76 retain their scheduled checks.

The receipt reader in the Maps case consumer must include this change for a scheduled audit to clear stale local follow-ups for venues absent from its projection. Use the existing case-consumer release process. The receipt format remains compatible with earlier readers, which continue to refresh venues included in the projection.
