# Bass Maps audit cases

The ordinary Hermes browser audit remains read-only. Its current snapshot is a two-slot pair selected by `state/current.json`. The consumer checks both digests, rebuilds the complete report from the retained observations and the live directory, and checks that it matches the stored report. The five-item preview is used for audit output only. A verified partial audit can supply evidence. A stale, unavailable, adoption-only, corrupt or superseded release snapshot produces a hold.

The dedicated no-agent Hermes consumer uses the existing repository-scoped App with Actions write, issues read and contents read. The App dispatches `bass-maps-audit-cases.yml` on `main`. GitHub authenticates App actor `366681427` and binds each submitted venue and pin signature to the current public release. The workflow token has issues write and contents read. The audit launcher receives no credential.

The versioned dispatch carries the stable evidence digest, the observation date and either an allowlisted Maps place path or a search-only or unavailable indication. The relay drops observed query strings and fragments and caps each input at 48,000 bytes and each encoded dispatch request at 64,000 bytes. GitHub verifies that the release served by the public map matches the release on `main`. The issue names the disagreement or missing evidence first, then shows the published venue, the retained Maps URL label, any accepted Maps link, and the references and previous reviews recorded for the premises. Separate reference addresses and postcodes retain their source attribution.

The intake matches cases by venue and case type on authenticated bot issues. Each new case receives a bot comment with the immutable GitHub issue ID and venue binding, so an edited body can still be matched. Conflicting identities or multiple trusted matches produce a hold. Repeated evidence leaves the existing thread alone. Changed evidence is added to that thread while preserving any owner replies and the current open or closed state. A closure observation with a current, due-review trading notice stays with that trading workflow. This covers the Charles Roe notice with review date 10 December. A trading observation without a separate review route has its own triage case.

The workflow asks a concrete question on the case and sends the link through the existing owner SMTP path when the release-bound evidence merits a new decision. Ambiguity, stale comparisons and prior decisions stay in triage. The case records replies as review evidence. An approved public change follows the existing checked approval workflow. The audit intake does not run the publisher. Email attempts are reserved on the case before SMTP. A confirmed pre-send failure can be retried up to three total attempts. If SMTP may already have accepted the message, the receipt reports a hold and the workflow leaves the delivery alone. Check SMTP evidence and the issue thread before resolving that hold separately.

## Verify the implementation

From the exact implementation worktree, use the existing installed Python. Set `$auditState` to the installed audit's `state` directory and `$receiptOut` to a local path outside the checkout.

~~~powershell
& $python -B -m unittest discover -s tests -p test_bass_maps_cases.py -v
& $python -B -m tests.accept_bass_maps_cases --audit-state $auditState --release-root . --git $git |
    Set-Content -Encoding utf8 $receiptOut
& $python -B -m tests.accept_bass_maps_cases --audit-state $auditState --live
~~~

The offline replay reads the release and registry from the specified Git checkout's HEAD. Use a checkout with the matching release and the audit source in its history. The live replay verifies public main and Pages and, when the audit source differs from current main, uses the same GitHub compare endpoint as production by anonymous GET.

Both modes start with an empty mock issue inventory and run the production intake. The JSON includes the source and release commits, real audit and browser execution IDs, mock issues and immutable IDs, and the rendered case text. It checks creation, a same-audit repeat and a repeat with a distinct mock audit ID. Both repeats must reuse the same cases with zero additional issue writes or email attempts.

The existing Validate coordinates workflow runs those unit tests as part of its full suite. The owner verifies the workflow run's `head_sha` against the reviewed implementation before promotion.

## Refresh the current installed job after the owner resets the issue inventory

1. The owner completes the planned deletion of the original Maps audit cases and checks that no earlier Maps case intake is queued or running. Run the read-only `--live` mock replay against the current retained snapshot and confirm that it contains the expected named cases. The intake still requires a scheduled snapshot no older than 48 hours, a matching live release, and an audit source on `main`. Use a fresh ordinary audit if the snapshot no longer meets those checks.
2. After protected validation and promotion, use the installer from the same checkout path that supplied the existing launcher. Keep its existing job ID, audit state, case state, Python, App configuration and scheduler context. Pass the full promoted implementation SHA with `--revision`. Run the installer and its `--check` command as described below, skipping the unbound stage and cron creation for this existing job. The installer verifies the old launcher against its pinned commit before replacing it.
3. Run the existing native Maps case job after the issue reset and installation. Keep the old receipts in the existing state directory. The new dispatch version gives this audit its own receipt and lets the installed consumer submit it once with the new evidence. The workflow creates the new cases from the empty inventory and records their immutable IDs.
4. After the Actions run finishes, run the same installed job again to reconcile its receipt. Verify the successful Actions run, each new issue title and body, and unchanged issue count and IDs across repeats. Use the installed job for dispatch and receipt reconciliation.

## Activate after promotion

1. Promote the reviewed implementation to `main` through the existing process. Check the ordinary audit install using the existing audit installer's `--check` with its existing pinned revision. Run the read-only live replay above. Keep the browser job and its schedule as they are.
2. On the scheduler host, set `$revision` to the full promoted implementation SHA. Use the existing Hermes scheduler executable and Python, the existing App ID and private key path, and a new case-consumer state directory separate from the audit installation. Use the existing Hermes site-packages path only if the scheduler Python relies on it for cryptography. Retain the current NTFS ACL for the key. No App secret belongs in the worktree or browser invocation.
3. Stage the inert launcher and reserve the native job. Skip this step if the case job already exists. The launcher cannot dispatch until it is bound to that job's ID. The example runs four times an hour after the existing 07:40 audit, giving late audits and retries another pass.

~~~powershell
$appReadbackArgs = @(
    '--github-app-readback', '--hermes-home', $hermesHome,
    '--github-app-id', $appId, '--github-app-key-file', $appKeyPath
)
if ($sitePackages) { $appReadbackArgs += @('--hermes-site-packages', $sitePackages) }
& $python -B hermes_owner_decisions.py @appReadbackArgs

$installArgs = @(
    '--revision', $revision,
    '--git', $git,
    '--hermes-home', $hermesHome,
    '--hermes-python', $python,
    '--audit-state', $auditState,
    '--state-dir', $caseState,
    '--github-app-id', $appId,
    '--github-app-key-file', $appKeyPath
)
if ($sitePackages) { $installArgs += @('--hermes-site-packages', $sitePackages) }
& $python -B install_hermes_bass_maps_cases.py @installArgs --job-id unbound
& $hermes cron create '12,27,42,57 8-11 * * *' --name 'BassBeerMap Maps audit cases' --no-agent --script bass_maps_cases_daily.py --interpreter $python --deliver local
~~~

4. Take the native job ID returned by Hermes, set `$caseJobId` to that exact ID and bind and verify the launcher. If the case job already exists, use its ID and skip registration. Keep the existing publisher and owner reply worker on their own existing jobs.

~~~powershell
& $python -B install_hermes_bass_maps_cases.py @installArgs --job-id $caseJobId
& $python -B install_hermes_bass_maps_cases.py @installArgs --job-id $caseJobId --check
~~~

5. Observe the next ordinary browser run and scheduled case intake. Compare the audit ID, scheduler execution ID, browser ID and release ID with the verified local snapshot. The consumer prints its per-part receipt filenames and GitHub Actions run IDs. Read `$caseState/receipt-*.json` for each attempt and per-venue issue number and disposition. Read the corresponding GitHub run metadata with the command below and confirm the actor, branch, workflow file and successful conclusion. Check the linked issue numbers and observe a later ordinary audit with unchanged material before calling the live proof complete.

~~~powershell
& curl.exe -fsS "https://api.github.com/repos/bristolbagpiper/BassBeerMap/actions/runs/$runId"
Get-Content -LiteralPath (Join-Path $caseState $receiptName) -Raw
~~~

GitHub attaches `bass-maps-receipt` to each intake run. The consumer validates the archive digest and keeps the complete and partial per-venue results locally. An ambiguous dispatched response is reconciled by correlation ID before retry. Queued runs have a bounded wait. Failed or incomplete receipts are retried for the current snapshot, up to five dispatch attempts per part. A replacement snapshot supersedes old outstanding work after its results are read back. Check `needs_attention` for case identity conflicts or delivery gaps. The `unmatched_cases` summary identifies existing bot cases outside this audit's projection.
