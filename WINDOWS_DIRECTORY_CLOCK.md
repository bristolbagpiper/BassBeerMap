# Windows directory clock

| Task suffix | London daily start | GitHub workflow | Required job |
| --- | --- | --- | --- |
| Update CSV From PDF | 06:17 | 255002727 | `update-csv` |
| Map validation | 06:47 | 373257574 | `integrity` |
| Trading notice review | 05:23 | 439779036 | `review` |

The tasks use the interactive user's Windows clock with `GMT Standard Time` and DST enabled. For PDF and validation, the calendar, missed start, current-user logon and initial arm can reach the same daily claim. Sign in after reboot. The tasks dispatch to `main` using the existing restricted App. The PDF dispatch sets `allow_reindex` to false. The Windows observer allows up to 160 minutes for the PDF run including reusable pin review and 35 minutes for validation. GitHub keeps the established workflow, permissions and concurrency.

## Trading notice review cutover

Stage just Trading notice review with the existing interactive user and private Directory Clock root. Use the setup variables and `ClockTask` helper below, replacing the staging command and the PDF/validation registration loop with these commands:

```powershell
$staged = & $python -I -S -B (Join-Path $repo 'windows_directory_clock.py') stage --repo $repo --git $git --source $source --destination $install --revision $revision --job trading
if ($LASTEXITCODE) { throw 'Trading clock staging failed' }
$seal = ($staged | ConvertFrom-Json).seal
$launcher = Join-Path $install 'windows_directory_clock_task.ps1'
$entry = Join-Path $install 'windows_directory_clock.py'
ClockTask Validate trading rehearsal
ClockTask Validate trading production
ClockTask Create trading rehearsal
ClockTask Create trading production
$jobs = @{ trading = 'Trading notice review' }
```

The versioned staging directory must be new. The sealed payload authorizes only `trading`. The stager rejects a commit that still contains the Trading notice review cron and records the candidate workflow, worker entry and inbox blob IDs. Run the rehearsal loop below with `foreach ($job in 'trading')`. It runs the real native attestation and checks the existing App grant and active workflow using GETs. Confirm `get_only_verified` in the rehearsal receipt and leave the rehearsal disabled. Do this before promotion so a staging, native definition or App failure can be fixed while the legacy cron is still available.

1. Confirm the last legacy occurrence succeeded and any queued, running or late legacy trading occurrence is accounted for. Promote the reviewed commit through protected main. Confirm workflow `439779036` still points to `.github/workflows/trading-notice-review.yml`, the cron is gone, and the inbox still follows normal trading completion.
2. After today's 05:53 London cutoff and before the next 05:23 London slot, run `ClockTask Arm trading production` and `ClockTask Inspect trading production`. Arm requires a matching rehearsal less than 24 hours old and a GET-only readback of protected main and the sealed deployment files. Confirm the task is enabled, idle, and shows the next 05:23 local calendar time. Leave it to start naturally. For the 22 December 2026 cutover, today's completed legacy occurrence is the daily execution. The first expected Windows start is 23 December at 05:23 GMT.
3. At the next slot, tie the native receipt to the returned Actions run ID. Verify the title `Trading notice review - daily YYYY-MM-DD`, first attempt, original App actor, protected main, and successful `review` job. The required steps admit the dispatch, recover missed replies and exact Pages readbacks, run the existing scheduled Maps batch with the existing mail setting, check out current main, verify the refreshed code and run the trading scan. Confirm the existing inbox follow-up for the same run. A quiet review can succeed with no messages or publication.

The scheduler accepts current-user logon catch-up after a three-minute delay, from 05:23 inclusive to 05:53 exclusive. An out-of-window logon exits before the Python worker. There is no registration trigger, missed-start replay or production demand start for trading. The local execution limit is 20 minutes and the initial Actions observation is 12 minutes so a queued review can outlive the local observer without occupying the PDF or validation slots. For an accepted run that is still queued or running, use `& $python -I -S -B $entry check trading '<London-date>' $seal` to read the same run without another dispatch. Retain the claim for any unknown POST. Windows and the Actions job both check for competing daily or legacy runs. Those checks depend on GitHub exposing the runs in time.

For trading rollback, disarm and drain only `BassBeerMap Directory Trading notice review`. Account for the recorded run or an ambiguous POST before restoring the prior trading cron through protected main. Keep the claims and receipts.

## Stage and validate the PDF and validation pair

Run as the intended interactive user in Windows PowerShell 5.1. Set the reviewed full commit SHA and use its clean LF checkout. The existing Maps install supplies the private configuration references. Keep the same sibling root across releases to retain both ledgers.

```powershell
$ErrorActionPreference = 'Stop'
$repo = 'C:\path\to\reviewed-checkout'
$revision = '<reviewed-full-commit-sha>'
$git = (Get-Command git.exe).Source
$python = 'C:\path\to\existing\python.exe'
$source = Join-Path $env:LOCALAPPDATA 'BassBeerMap-MapsScheduler-v1\private.json'
$base = Join-Path (Split-Path -Parent (Split-Path -Parent $source)) 'BassBeerMap-DirectoryClock'
$install = Join-Path $base $revision
$ps = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$staged = & $python -I -S -B (Join-Path $repo 'windows_directory_clock.py') stage --repo $repo --git $git --source $source --destination $install --revision $revision
if ($LASTEXITCODE) { throw 'Directory clock staging failed' }
$seal = ($staged | ConvertFrom-Json).seal
$launcher = Join-Path $install 'windows_directory_clock_task.ps1'
$entry = Join-Path $install 'windows_directory_clock.py'
function ClockTask([string]$Operation, [string]$Job, [string]$Phase) {
    & $ps -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File $launcher -Operation $Operation -Job $Job -Phase $Phase -Seal $seal
    if ($LASTEXITCODE) { throw "Directory clock operation failed ($Operation $Job $Phase)" }
}
$jobs = @{ pdf = 'Update CSV From PDF'; validation = 'Map validation' }
foreach ($job in 'pdf','validation') {
    ClockTask Validate $job rehearsal
    ClockTask Validate $job production
    ClockTask Create $job rehearsal
    ClockTask Create $job production
}
```

Validate uses native COM validate-only. Create registers disabled definitions. Rehearsals are triggerless. Production demand start is disabled.

## Rehearse, promote and arm

Run each rehearsal separately and allow its native completion. Arm requires a successful native result and matching receipt from the last 24 hours for that job and seal. Rehearsal checks the App installation, its exact grant and bot identity, and reads the active public workflow ID. It works before promotion.

```powershell
foreach ($job in 'pdf','validation') {
    $name = 'BassBeerMap Directory ' + $jobs[$job] + ' Rehearsal'
    $before = (Get-ScheduledTaskInfo -TaskName $name -TaskPath '\').LastRunTime
    Enable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
    try {
        Start-ScheduledTask -TaskName $name -TaskPath '\'
        $deadline = [datetime]::UtcNow.AddMinutes(6)
        do {
            Start-Sleep -Seconds 2
            $info = Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'
            $state = (Get-ScheduledTask -TaskName $name -TaskPath '\').State
            if ([datetime]::UtcNow -ge $deadline) { throw 'Directory clock rehearsal timed out' }
        } until ($info.LastRunTime -gt $before -and $state -eq 'Ready')
        if ($info.LastTaskResult -ne 0) { throw "Directory clock rehearsal failed ($($info.LastTaskResult))" }
    } finally {
        ClockTask Disarm $job rehearsal
    }
}
```

Inspect each job's `get_only_verified` receipt under the release's `runs` directory. Promote the reviewed changes through the protected main process. Verify the expected workflow identities, trigger removal and any live branch or deployment rules. Arm each task separately. Its GET-only preflight verifies the exact promoted workflow blob, so later data-only commits need no restaging.

```powershell
ClockTask Arm pdf production
ClockTask Inspect pdf production
# After confirming the registration trigger and the native instance as described below:
ClockTask Arm validation production
ClockTask Inspect validation production
```

Arm updates the enabled registration and gives Task Scheduler one initial trigger after a minute. When due, it uses the normal production path. The guard checks actual legacy history for that workflow. A legacy run still active or touching today's London or UTC date, or a same-day dispatch associated with the same App, consumes the job's slot without a new run. Prefer arming outside today's window for a job with a known but still invisible legacy occurrence. GitHub's API cannot prove the absence of a queued occurrence that GitHub has yet to expose.

## Verify and roll back

Inspect the native last result and the corresponding `<job>-<date>-<instance>.json` receipt under `runs`. A completed `actions_verified` receipt binds the returned Actions run ID to the expected first-attempt run, approved workflow blob, job and successful steps. Check that same run in Actions. After a new PDF edition, inspect the existing reusable pin review and any applicable downstream activity. A quiet WordPress poll still has a successful run. `outside_daily_window`, `legacy_schedule_present`, `remote_dispatch_present` and `another_instance_owns_claim` are successful local exits without a new dispatch.

For a known accepted run, the following takes an immediate GET-only readback. Use the date in the claim. Keep the claim and receipt if the observer timed out or GitHub did not return a usable acceptance. An unknown POST is never repeated.

```powershell
$day = '<yyyy-MM-dd>'
& $python -I -S -B $entry check pdf $day $seal
# For the other job, use "validation" in place of "pdf".
```

For rollback, disarm each production definition. Inspect until instances are zero and account for accepted or uncertain dispatches before restoring either cron. If the seal prevents disarm, use `Disable-ScheduledTask` with the exact production task and task path. Restore the two original workflow files through the protected process. The old UTC cron must not overlap a potentially active Windows dispatch. Remove only drained, disabled clock definitions and retain their claims and receipts.

```powershell
foreach ($job in 'pdf','validation') {
    ClockTask Disarm $job production
    ClockTask Inspect $job production
}
# After drain and protected rollback promotion:
foreach ($job in 'pdf','validation') {
    ClockTask Remove $job production
    ClockTask Remove $job rehearsal
}
```

## Offline checks and live acceptance

Run `tests\test_windows_directory_clock_task.ps1` in Windows PowerShell 5.1 from the checkout. From the same checkout, run:

```powershell
& $python -B -m unittest tests.test_windows_directory_clock tests.test_pdf_source_selector tests.test_import_notifications tests.test_google_job_integration tests.test_location_alerts_acceptance tests.test_map_health
& $python -B -m unittest tests.test_trading_review_clock tests.test_venue_reply_replay tests.test_venue_inbox tests.test_venue_inbox_trading tests.test_trading_notice_candidate
node --test tests/trading_notice_review.test.mjs tests/frontend_trading_notices.test.js
```

On the production host, confirm Windows preserves the task DACL and accepts the registration trigger. Exercise production native ownership for both tasks, including a start while the other job is observing. A shared Task Scheduler engine requires a uniquely identified native instance and verifies the sibling's sealed task definition if present. Verify GitHub's returned run-ID response and authenticated App inventory on the real installation. Status and run history reads depend on the public GitHub API being available.
