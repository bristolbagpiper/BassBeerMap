# BassBeerMap Maps owner approval

The installed read-only Maps audit and its case consumer still pass verified observations to the App-authenticated, issue-only intake. Intake looks up the original issue by venue and discrepancy kind, checks the immutable issue ID and bot anchor, and keeps any existing body, replies and receipts. Repeated material evidence uses that issue. Duplicate or conflicting identities stop processing. Materially new named evidence can reopen a bot-closed issue, subject to the existing owner-reply and closure checks. Charles Roe and other trading cases stay with the existing trading workflow.

The scheduled venue publisher reviews up to four original Maps cases per run, rotating through the open set. Named cases can go straight to an owner question using the retained evidence. The existing targeted audit can still supply reader observations. One field is open for decision at a time. Its question shows the published directions, PDF postcode, pin and Maps link, the proposed value and evidence, and the recommended action.

The owner can use these replies on the GitHub issue.

- **Approve** accepts the exact visible recommendation on the latest scoped question.
- **Keep existing** or **Reject** closes that field as retained.
- **Keep existing postcode. Omit number.** retains the published postal directions when their street has no house number. The publisher records the owner’s choice on the issue without sending an email or publishing a change.
- **Change the directions postcode to WA3 2ED** uses the street identified in the question. **Use 248 Slag Lane, Lowton, WA3 2ED** supplies a full correction. An explicit directions instruction requires no additional proof from the owner. The candidate records the original owner comment and keeps the PDF row, saved pin and Maps link.
- **Use Maps CID 1221552436467286255** or a full Google Maps CID or named-place URL supplies a visitor-link correction on a Maps link question. The publisher verifies the named business and exact public visitor destination. A separate, explicit instruction on a pin question is required to move the pin to the exact marker for the currently published listing.

Ordinary replies use the existing GitHub owner event and scheduled recovery. The publisher checks the owner identity, immutable issue binding, original unedited comment, exact visible proposal, and current release again before promotion. A new material assessment or superseding reply invalidates the earlier authority. Ambiguous or cross-field answers receive one clarification on the issue. Old explicit choices remain readable by the publisher. The existing Hermes interpreter handles its original venue and trading markers. Maps replies use deterministic parsing in the protected publisher, so the installed owner adapter and the Maps V4 audit and intake contracts need no upgrade for this change.

An affirmative postal recommendation requires a checked address. A recorded CAMRA discrepancy and historical pin evidence can explain the open question. If checked evidence changes, the publisher posts a new question on the same issue. A reply must follow the question it authorizes.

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
git diff --check
~~~

## Activate after the reviewed code is on protected main

Use the repository owner’s existing GitHub session to replay the [original reply](https://github.com/bristolbagpiper/BassBeerMap/issues/56#issuecomment-7595014844) on #56. The job verifies the original question, comment and clarification before recording postal retention. It uses the existing single-case job with read-only contents access and issue write access.

~~~powershell
$repo = 'bristolbagpiper/BassBeerMap'
gh workflow run trading-notice-review.yml --repo $repo --ref main -f maps_issue=56 -f maps_reply_comment=7595014844
gh run list --repo $repo --workflow trading-notice-review.yml --branch main --event workflow_dispatch --limit 5 --json databaseId,createdAt,status,url
$runId = Read-Host 'Enter the databaseId for the #56 reply replay'
gh run watch $runId --repo $repo --exit-status
gh run view $runId --repo $repo --log
gh issue view 56 --repo $repo --json state,url,comments
~~~

The first successful replay reports `retained`. A repeat dispatch reports `already-retained` and adds no journal entry. Verify that the one retention entry links to the original reply, the clarification remains in the thread and #56 stays open for its remaining Maps fields. A held run reports its outcome in the replay step and leaves the case for review.
