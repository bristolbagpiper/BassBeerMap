# BassBeerMap business acceptance

Run from the repository root with Python 3.12 and the repository dependencies already installed. Use the Python executable from that environment in place of `python` when needed.

```powershell
python -IB tests/bass_acceptance.py
python -IB tests/bass_acceptance.py --json
python -IB tests/bass_acceptance.py --issues .audit-fixture/issues.json --comments .audit-fixture/comments.json
```

`--json` can be combined with the two inventory arguments. The report goes to stdout. Exit code `0` means every required offline scenario passed. Exit code `1` indicates an acceptance failure, including missing, invalid, skipped, errored or zero-case selections. Argument syntax errors use exit code `2`.

The optional inventory rehearsal accepts the captured issues array and a JSON object containing a comment array for each issue, keyed by issue number. Use a paired local **pre-reconciliation** capture. The suite reports `NOT REQUESTED` when both arguments are omitted, `UNAVAILABLE` for incomplete or unreadable inputs, and `FAIL` when a readable pair fails the rehearsal. A requested rehearsal must pass for exit code `0`. Keep captures out of Git. The report suppresses captured content, fingerprints, raw test output, assertion values and exception messages.

## What runs offline

The command runs a curated list of individual `unittest` methods. The console report groups them by business requirement, and the JSON report includes the test IDs. The runner checks that each selection executes successfully and exercises its own failure, skip, missing-test, zero-case and blocked-I/O handling with synthetic negative probes.

| Requirement | Evidence exercised |
| --- | --- |
| Directory import | The checked-in original PDF is parsed and staged with the production importer. The candidate keeps the original bytes and observations, published rows and venue IDs, reviewed locations and trading notices. Waveney keeps its PDF postcode and separately reviewed directions. A changed source observation fails the gate. A separate ambiguous-row scenario retains known data, holds a conflicting new venue and stages an unrelated good change. |
| Deliberate PDF upload | Two deliberate submissions of identical bytes each get a receipt, reruns and unchanged polls are quiet, and bad submitted bytes yield one rejected receipt with the attempted identity. Git reads, Pages responses and the final SMTP exchange are supplied by test doubles. |
| Maps and trading | Discrepancy projection creates or updates the original bot issue, preserves human replies and replays without duplicate writes. Trading conflicts follow their own route and the trading correction stages notice files. |
| Evidence and contact | Scheduled rechecks count completed visits and preserve the retry budget on technical failures. Evidence can settle a case without sending a question. An actionable proposal binds one field and reaches the SMTP stub once. Unauthorised, edited and stale replies are held. |
| Owner correction and closure | The original authenticated decision is retained with its provenance. A supported correction is staged and rechecked through the protected promotion callback. Mismatched public bytes and rendered readback failures keep the case open. Exact readback and the corresponding rendered check allow closure and quiet replay. |
| Scheduling and recovery | Tests exercise missed-start slot selection, duplicate claims, stale pending work, failure alert deduplication and recovery against bound GitHub run receipts. Windows event attestation and GitHub responses are simulated. |

The runner uses a disposable directory under `tests/` for working and temporary state. The selected tests read checked-in inputs, use a scrubbed environment, and supply in-memory service responses. A Python audit hook blocks socket operations, subprocess launches and writes outside the scratch directory. A blocked attempt fails the scenario even if production code catches the exception. The hook is designed for the trusted Python acceptance suite.

## Live signoff evidence

Live signoff remains outstanding after an offline pass. Use the following checklist during separately authorised live operation. Retain only approved evidence references and redact tokens, mail contents and other private inputs from the signoff record.

- **Natural Windows trigger and handoff.** Retain the scheduled task trigger time and native instance IDs for the browser and consumer. Match the fresh audit and browser execution IDs, source commit, release ID and observation timestamps to the consumer receipt and GitHub run/artifact. Check that the consumer processed that evidence and that repeating the same slot or receipt made no duplicate issue changes.
- **Reboot and logon.** After an authorised reboot or missed-start window, record the trigger, catch-up slot, native execution and corresponding consumer result. Check deduplication and the health monitor's observed state. Record the times with their time zones.
- **Post-upgrade.** Record the upgrade revision and verify a subsequent natural browser-to-consumer run. Check that the installed pins, existing receipts and pending work remain usable and that the consumer links to fresh post-upgrade evidence.
- **Actual inbox and authorised correction.** Use an approved real case. Verify one delivered single-field proposal in the owner's inbox. Link the original bot issue and original authenticated reply to the protected validation run, promoted commit and exact public assets. On mobile and desktop, check the affected field and rendered destination, then capture closure and quiet replay. Record delivery and closure separately.
- **Coverage.** Compare the latest public venue inventory with observed venue IDs over the scheduled rotations. Record dates, expected and checked counts, unavailable and unvisited venues, unresolved cases and the next review point. Evidence for one successful venue applies to that venue.
