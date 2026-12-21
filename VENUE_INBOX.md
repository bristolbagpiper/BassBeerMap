# BassBeerMap venue issue inbox

The **Venue issue inbox** workflow refreshes the presentation of bot-owned trading and Maps cases after **Trading notice review**, **Bass Maps audit cases**, **Apply reviewed location**, and **Update CSV From PDF** complete on the production repository’s `main` branch. It reconciles successful, failed, and timed-out runs with durable GitHub evidence. It shares the `directory-data` queue and checks out the current trusted `main` after it enters that queue.

The inbox also runs after successful or failed first-attempt daily **Maps pin review** dispatches from the verified owner replies App. One technical check can fail the daily run after other venues have already recorded owner questions. The inbox reads those durable issue journals to refresh titles, opening text, and labels. The daily run keeps its failure result.

The first lines of the proposed issue body say who acts next, what to do, and why. The labels are **Action required** (red), **Investigating** (yellow), **Approved** (blue), and **Blocked** (orange). Maps reassessments can use the new presentation when the renderer recovers the exact historical title and body. Pending Maps notice retirement and trading replies awaiting intake can receive a label while retaining their current title and body. For closed bot-owned venue cases the workflow removes inbox labels only.

Ship the workflow with both presenters and the Maps reassessment reader that uses the presenter’s original-issue recovery for its historical fingerprint.

## Preview and apply on GitHub

1. In **Actions → Venue issue inbox → Run workflow**, choose branch `main` and mode `preview`.
2. Set `issue_number` to one case number, or leave it blank for the full inventory. Read the job’s case numbers, labels, planned edits, holds, and `Inventory SHA-256` in the log.
3. Run the workflow with mode `apply` and the same `issue_number`. For a guarded apply, paste the preview’s SHA-256 into `expected_inventory_digest`. A mismatch stops the run before label setup or issue edits. Start with a fresh preview if the inventory or current release changes.
4. Preview the same scope again to confirm zero issue changes and zero label setup. To replay after a partial failure, preview the current inventory and apply with its new digest. A replay of an unchanged inventory makes zero writes.

The workflow rechecks the current branch, issue, and full comment thread before edits and verifies each edit by reading the issue back. GitHub’s issue API provides separate read and write operations, so an edit can still race with the last read. If readback detects a concurrent change, the run stops and leaves completed edits in place for a fresh preview. The run reports held cases by number without printing issue bodies or comments.

## Offline rehearsal

From the checkout containing both presenters and the directory release, use the complete REST issue list and all pages of comments for each captured issue. The comment capture is a JSON object keyed by issue number. The rehearsal prints a proposed title, label, and edit summary per case, then projects the edits in memory and verifies that a second pass would make zero writes.

```powershell
python -B venue_inbox.py --issues .audit-fixture/issues.json --comments .audit-fixture/comments.json
```

Append `--issue NUMBER` for one case. Use the GitHub preview’s digest for a GitHub apply because it also incorporates the current repository label definitions.

## Direct Maps replies

An open, original named Maps issue can show optional reply formats even when no owner action is requested. A direct decision is recorded on the issue and any remaining field conflicts are named in its receipt. Pair consolidation choices are recorded in the original pair thread. See [Reply directly on a Maps investigation](BASS_MAPS_CASES.md#reply-directly-on-a-maps-investigation).
