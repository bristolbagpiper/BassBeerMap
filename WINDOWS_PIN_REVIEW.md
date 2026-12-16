# Windows daily pin review

**BassBeerMap Pin Review** dispatches workflow 453941745 on `main` at 08:31 London time. Its two triggers are a daily calendar and a one-minute delay after the current user's logon. The production task uses `IgnoreNew`, `StartWhenAvailable`, and a least-privilege interactive token. It requires Windows `GMT Standard Time` with DST enabled. The user must sign in after a reboot.

The worker can dispatch today's slot from 08:31 through 22:59 London time when the London and UTC dates match. It keeps a single private claims ledger across releases. It verifies the promoted workflow and provenance gates, checks for active legacy runs or a legacy run created, started or updated today in London or UTC, and checks for today's daily dispatch title. It writes an atomic claim under an OS lock before sending one POST. It never repeats an unknown POST. The date in the dispatch is checked again by Actions before review. A queued run that reaches the review outside its date or execution window fails closed. Existing review progress stays keyed to the UTC day.

Use the existing restricted App and its current Python venv. The new installation copies only Git objects and selected configuration fields from the existing Windows Maps configuration. It references the existing key and uses the existing installation, repository, actor, key-path and token-permission checks. A successful daily receipt requires readback of the exact first-attempt Actions run and the successful review job and comparison step.

## Stage and validate

Run in Windows PowerShell 5.1 as the intended task user. Fill in the placeholders. Use a clean checkout of the approved candidate revision with LF files. Keep the same private root for later revisions. Staging checks the root ACL and creates a fresh commit-named directory. It reads Git objects and configuration locally. Keep the generated seal for the subsequent commands.

```powershell
$ErrorActionPreference = 'Stop'
$repo = 'C:\path\to\candidate-checkout'
$revision = '<approved-full-commit-sha>'
$previous = '<pre-cutover-full-commit-sha>'
$source = 'C:\path\to\existing-maps-installation\private.json'
$base = 'C:\path\to\private-parent\BassBeerMap-PinReview'
$inst = Join-Path $base $revision
$git = (Get-Command git.exe).Source
$python = 'C:\path\to\python.exe'
$ps = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$stage = Join-Path $repo 'windows_pin_review.py'
$staged = & $python -I -S -B $stage stage --repo $repo --git $git --source $source --destination $inst --revision $revision
if ($LASTEXITCODE) { throw 'Pin review staging failed' }
$seal = ($staged | ConvertFrom-Json).seal
$script = Join-Path $inst 'windows_pin_review_task.ps1'
$entry = Join-Path $inst 'windows_pin_review.py'
function PinTask([string]$Operation, [string]$Phase) {
    & $ps -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File $script -Operation $Operation -Phase $Phase -Seal $seal
    if ($LASTEXITCODE) { throw "Pin review task operation failed ($Operation $Phase)" }
}
PinTask Validate rehearsal
PinTask Validate production
```

`Validate` uses Task Scheduler's validate-only flag. Both definitions have one Exec action and start disabled. Production disables demand start. The task action carries the sealed configuration hash, and the isolated worker verifies every installed code file before importing the payload.

## Rehearse the triggerless task

Rehearsal checks native task ownership, authenticates the App using GET-only installation and bot checks, and reads the active public workflow by ID. It has no triggers, token mint, dispatch, claim, review, or inbox action. It can run before promotion.

```powershell
$rehearsal = 'BassBeerMap Pin Review Rehearsal'
PinTask Create rehearsal
$before = (Get-ScheduledTaskInfo -TaskName $rehearsal -TaskPath '\').LastRunTime
Enable-ScheduledTask -TaskName $rehearsal -TaskPath '\' | Out-Null
try {
    Start-ScheduledTask -TaskName $rehearsal -TaskPath '\'
    $deadline = [datetime]::UtcNow.AddMinutes(6)
    do {
        Start-Sleep -Seconds 2
        $info = Get-ScheduledTaskInfo -TaskName $rehearsal -TaskPath '\'
        $task = Get-ScheduledTask -TaskName $rehearsal -TaskPath '\'
        if ([datetime]::UtcNow -ge $deadline) { throw 'Native pin rehearsal timed out' }
    } until ($info.LastRunTime -gt $before -and $task.State -eq 'Ready')
    if ($info.LastTaskResult -ne 0) { throw "Native pin rehearsal failed ($($info.LastTaskResult))" }
} finally {
    PinTask Disarm rehearsal
}
PinTask Inspect rehearsal
Get-ChildItem -LiteralPath (Join-Path $inst 'runs') -Filter '*.json' -File |
    Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1 |
    ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }
PinTask Create production
```

Expect a local dated receipt with `get_only_verified`, the seal and commit, a native instance GUID and exit code zero. An ambiguous scheduler process, a missing receipt or a nonzero task result blocks arming.

## Arm after promotion and inspect

Promote the reviewed changes through the existing protected main process. Confirm that the App installation and active workflow ID are unchanged, that `BASS_PIN_REVIEW_ENABLED` is `1`, and that any in-flight old standalone schedule has finished. Leave the other job definitions and schedules alone. The arm operation needs a successful native rehearsal from the last 24 hours for these exact sealed files, a GET-only promotion check against main and a check for active legacy runs.

```powershell
PinTask Arm production
PinTask Inspect production
$day = (Get-Date).ToString('yyyy-MM-dd')
Get-ChildItem -LiteralPath (Join-Path $inst 'runs') -Filter "$day-*.json" -File |
    ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }
Get-ChildItem -LiteralPath (Join-Path $base 'claims') -Filter "$day.*.json" -File |
    ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }
```

Use the next calendar trigger for routine cutover. For a same-day catch-up after promotion, allow a genuine current-user logon within the dispatch window. The task independently checks that the old schedule has no run for the date and that there is no prior daily dispatch or claim. If timing or overlap is uncertain, wait for the next eligible day's trigger. A production demand start is disabled.

After a real trigger, inspect the native last result, the receipt, and the exact GitHub run. Confirm the follow-on inbox run was triggered by that successful review. To recheck a known accepted run through public GETs, use its receipt date.

```powershell
$day = '<yyyy-MM-dd-from-the-accepted-receipt>'
& $python -I -S -B $entry check $day $seal
if ($LASTEXITCODE) { throw 'Confirmed successful review readback is still outstanding' }
```

`outside_daily_window` and `legacy_schedule_present` are intentional exits without dispatch. For a slow or failed run, keep the receipt and inspect the recorded ID. A claim with no accepted ID is an uncertain POST. Check the workflow's dispatch history for the dated title and exact App provenance. Preserve the claim even if the API initially shows no match. If the run failed, was skipped, or could not be identified, retain the evidence and let the next eligible day proceed normally.

After GitHub accepts the dispatch, the observer reads that exact run ID. A temporary GET failure, an initial 404 or provisional run metadata can use up to three extra reads within the observation deadline. Pauses are one, two and four seconds, extended by a supported `Retry-After` of up to five seconds. A conflicting identity fails immediately. `daily_run_readback_mismatch` includes `mismatch_fields` in the receipt or check output, with field names only. The manual `check` takes one immediate inspection without waiting. A verified receipt still requires a completed successful run with the successful comparison step in the first-attempt review job.

## Roll back

Disable production and inspect until it has no instances. If it already posted, account for that exact Actions run before reverting the workflow. If its result is unknown, resolve the run or wait for a later day whose 08:31 UTC tick cannot overlap the last Windows dispatch. Keep the ledger and receipts. In the separately authorized rollback checkout, restore the four previous gate files and promote the rollback using the existing protected process. This restores the original UTC schedule for a future tick. Remove the disabled task definitions only after they have drained.

```powershell
PinTask Disarm production
PinTask Inspect production
# After Instances is 0 and any Actions run or uncertainty has been accounted for:
& $git -C $repo restore --source=$previous --worktree -- .github/workflows/bass-pin-review.yml .github/workflows/venue-inbox.yml bass_pin_review_run.py venue_inbox.py
if ($LASTEXITCODE) { throw 'Rollback checkout preparation failed' }
# After protected rollback promotion:
PinTask Remove production
PinTask Remove rehearsal
```

## Offline checks and live evidence

```powershell
& $ps -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File (Join-Path $repo 'tests\test_windows_pin_review_task.ps1')
& $ps -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File (Join-Path $repo 'tests\test_windows_maps_identity.ps1')
Push-Location $repo
try {
    & $python -B -m unittest tests.test_windows_pin_review tests.test_bass_pin_review tests.test_venue_inbox tests.test_github_owner_app tests.test_windows_maps tests.test_pdf_ingestion_guard
    if ($LASTEXITCODE) { throw 'Python contract suite failed' }
} finally { Pop-Location }
```

Live evidence still requires validate-only acceptance of both definitions, a native App rehearsal, promotion readback, an actual trigger with a successful review-job receipt, and the matching downstream inbox trigger. Validate-only and rehearsal leave the daily review undispatched.
