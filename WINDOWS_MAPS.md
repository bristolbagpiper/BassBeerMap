# BassBeerMap Windows scheduling

Run these commands in **Windows PowerShell 5.1 as the intended signed-in user**. Use the Windows `GMT Standard Time` time zone, which implements London summer and winter time. The tasks use that user's interactive token at least privilege. Following a reboot, the user's logon makes the tasks eligible to catch up.

| Task | Existing job ID | London schedule and catch-up |
| --- | --- | --- |
| BassBeerMap Maps Browser | `8f91e5f9b53b` | Daily at 07:40. The existing audit's daily claim and 45-venue ceiling apply. |
| BassBeerMap Maps Consumer | `b3a04a05f37d` | Daily at 08:12, every 15 minutes through 11:57 inclusive. After a missed start or logon it reconciles the latest due slot for today. The final slot remains eligible until midnight. |

Both production definitions use `IgnoreNew`, `StartWhenAvailable` and a current-user logon trigger. Each task uses one Exec action. The action is bound to a private installation and configuration seal. A Windows-only attestation checks the registered action, live COM instance, process owner and OS process ancestry. When the engine PID identifies the parent process, attestation also requires a single visible running instance for that engine. A host that cannot establish that ownership fails the rehearsal. Existing audit state and consumer receipts stay at their original paths. Every actual task outcome has a UTC receipt under the installation's `runs` directory, named with the Task Scheduler instance GUID. The receipts also report the original application's browser execution and GitHub Actions run IDs where available.

## Stage a standalone copy

From the scheduler worktree root, select one venue that's still in the current directory and one retained completed V4 receipt. The commands default to Wellington Arms, Bedford if the local public CSV still contains it. Review the displayed venue before continuing. The selection below reads the consumer's retained receipts locally and emits only a digest. The real task independently checks the selected receipt.

```powershell
$ErrorActionPreference = 'Stop'
$repo = (Get-Location).Path
$hermesHome = Join-Path $env:LOCALAPPDATA 'hermes'
$inst = Join-Path $env:LOCALAPPDATA 'BassBeerMap-MapsScheduler-v1'
$git = (Get-Command git.exe).Source
$stagePython = (Get-Command python.exe).Source
$ps = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$taskNames = @('BassBeerMap Maps Browser','BassBeerMap Maps Consumer')
$roles = @('browser','consumer')
$auditState = Join-Path $hermesHome 'scripts\bass-december-google-audit\state'
$consumerState = Join-Path $hermesHome 'bass-maps-audit-cases'
$consumerRevision = Read-Host 'Full validated consumer commit from the parent after the protected fast-forward and fetch'
if ([TimeZoneInfo]::Local.Id -ne 'GMT Standard Time') { throw 'Use Windows London time' }
$venue = Import-Csv -LiteralPath (Join-Path $repo 'pubs.csv') |
    Where-Object venue_id -eq 'v-e35fcbdb-afcc-5ba3-ad05-cec8a8eced3f' |
    Select-Object -First 1
if (!$venue) { throw 'Select a current venue_id before staging' }
$venue | Select-Object venue_id,pub_name,place_name
$receipt = Get-ChildItem -LiteralPath $consumerState -Filter 'receipt-*.json' -File |
    Where-Object BaseName -CMatch '^receipt-[0-9a-f]{64}$' |
    Sort-Object LastWriteTimeUtc -Descending | ForEach-Object {
        $null = $_.BaseName -cmatch '^receipt-([0-9a-f]{64})$'
        $digest = $Matches[1]
        $record = Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json
        if ($record.state -eq 'complete' -and $record.payload.v -eq 4 -and
            $record.attempts.Count -gt 0 -and $record.attempts[-1].receipt.state -eq 'complete' -and
            $record.attempts[-1].receipt.v -eq 4) { $digest }
    } | Select-Object -First 1
if (!$receipt) { throw 'A completed V4 receipt is required for rehearsal' }
& $stagePython -I -S -B (Join-Path $repo 'windows_maps.py') stage --repo $repo --git $git `
    --hermes-home $hermesHome --destination $inst --venue $venue.venue_id --receipt $receipt `
    --consumer-revision $consumerRevision
if ($LASTEXITCODE) { throw 'Staging failed' }
$script = Join-Path $inst 'windows_maps_task.ps1'
$worker = Join-Path $inst 'windows_maps.py'
$seal = (Get-FileHash -LiteralPath (Join-Path $inst 'private.json')).Hash.ToLowerInvariant()
function MapsTask($Operation, $Role, $Phase) {
    & $ps -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File $script `
        -Operation $Operation -Role $Role -Phase $Phase -Seal $seal
    if ($LASTEXITCODE) { throw "Maps task operation failed ($Operation $Role $Phase)" }
}
foreach ($role in $roles) { MapsTask Xml $role production }
foreach ($role in $roles) { MapsTask Create $role rehearsal }
foreach ($role in $roles) { MapsTask Inspect $role rehearsal }
```

Staging first reads top-level literals from the two canonical installed launchers and verifies every application file against their manifests and historical Git objects `4820abe65766a7dc6186fb49fccfb87f0f211294` and `eadbe2953957df37a4a7a2fc26a989df5aee5d0e`. The explicit consumer SHA must be a descendant of its historical pin and exactly equal `refs/remotes/origin/main` in `--repo`. Staging reads local Git objects only. The selected commits and file hashes are sealed in the private configuration and appear in the task receipts. Omit `--consumer-revision` for historical staging in disposable tests.

For the saved-CID browser update, run `windows_maps.py` from the protected browser checkout. Keep `--repo` on the original consumer checkout with `refs/remotes/origin/main` at `9a089fc0d7592553b0105e6a1448f68a5975ac52` and pass that SHA to `--consumer-revision`. Add both `--browser-repo PATH` and `--browser-revision FULL_SHA`. Use a separate clean browser checkout whose `refs/remotes/origin/main` equals the supplied protected SHA. It must descend from the historical browser pin and contain the complete browser payload. Omitting both browser flags selects the historical browser pin.

The standalone directory uses a current-user ACL. The private configuration contains the existing GitHub App key path and the existing app ID. Staging leaves the PEM and its ACL untouched. Keep the installation at the registered path. A second staging attempt requires a fresh destination.

The browser defaults to `hermes-agent\.venv\Scripts\python.exe` and the `bass-audit-runtime-bf0203a794` runtime. To use an existing dedicated copy, add `--browser-python C:\path\to\venv\Scripts\python.exe --browser-runtime C:\path\to\pinned-browser-runtime` at staging. Use an intact venv with that browser runtime's dependencies. The consumer uses its existing `bass-owner-decisions\runtime\Scripts\python.exe` and issue-only GitHub App path.

Both browser modes use the same process boundary. The attested task process keeps the daily claim, stages the inputs and verifies the evidence. A fresh isolated Python child verifies the sealed browser payload and the staged input fingerprints, then invokes the pinned `execute` with `fetch=False` in the one-use audit workspace. Its command line carries only the installed bootstrap path. The child receives its bounded venue selection through inherited stdin. A Windows process job gives the child 25 minutes and drains it and any remaining descendants before the parent reads the fresh `last-run.json`. The audit's existing checks apply to the receipt, observations and release after the child exits. Normal temporary-directory cleanup then runs with the runtime's file leases released.

For an existing installation, keep its directory and receipts as rollback evidence. Disable and drain the two Windows definitions before removing them using the commands in Roll back. Keep the two original Hermes jobs paused if continuing the migration. Stage the revised code in a fresh directory and follow the rehearsal commands with the new configuration seal. Use the default installation path for the monitor shim, or update the shim's worker path at monitor setup for a deliberately different directory.

## Rehearse the actual tasks

Pause both original Hermes jobs and verify that any in-flight executions have finished. Check the same profile that owns the installed launchers. Leave the Windows tasks disabled if the Hermes jobs have yet to drain.

```powershell
hermes cron pause 8f91e5f9b53b
hermes cron pause b3a04a05f37d
hermes cron list --all
hermes cron runs 8f91e5f9b53b --limit 3
hermes cron runs b3a04a05f37d --limit 3
```

After confirming both Hermes jobs are paused and idle, take a local checksum before the rehearsal. Start the two tasks serially. Each has zero triggers in rehearsal mode. The browser checks exactly the chosen venue using a temporary profile and validates the real observation against the public release. The consumer verifies the saved receipt and the original public Actions run using the existing validators. It performs a read-only GET and uses no App key. Both operations leave the audit claim and consumer state untouched.

```powershell
function MapsEvidenceFingerprint {
    $evidencePaths = @(
        Get-ChildItem -LiteralPath $auditState -Recurse -File
        Get-ChildItem -LiteralPath $consumerState -File |
            Where-Object Name -Match '^(receipt-[0-9a-f]{64}\.json|maps-followups\.json)$'
    )
    $evidencePaths | Sort-Object FullName | ForEach-Object {
        $_.FullName + ' ' + (Get-FileHash -LiteralPath $_.FullName).Hash
    }
}
$before = @(MapsEvidenceFingerprint)
for ($index = 0; $index -lt $roles.Count; $index++) {
    $role = $roles[$index]
    $name = $taskNames[$index]
    $previous = (Get-ScheduledTaskInfo -TaskPath '\' -TaskName $name).LastRunTime
    $deadline = [datetime]::UtcNow.AddMinutes(5)
    Enable-ScheduledTask -TaskPath '\' -TaskName $name | Out-Null
    try {
        Start-ScheduledTask -TaskPath '\' -TaskName $name
        do {
            Start-Sleep -Seconds 2
            $task = Get-ScheduledTask -TaskPath '\' -TaskName $name
            $info = Get-ScheduledTaskInfo -TaskPath '\' -TaskName $name
            if ([datetime]::UtcNow -ge $deadline) { throw "Rehearsal timed out for $name" }
        } until ($info.LastRunTime -gt $previous -and $task.State -eq 'Ready')
        if ($info.LastTaskResult -ne 0) { throw "Rehearsal failed for $name" }
    } finally {
        Disable-ScheduledTask -TaskPath '\' -TaskName $name | Out-Null
    }
    MapsTask Inspect $role rehearsal
}
$after = @(MapsEvidenceFingerprint)
if (Compare-Object $before $after) { throw 'Audit or consumer evidence changed during rehearsal' }
& $stagePython -I -S -B $worker proofs
if ($LASTEXITCODE) { throw 'Two verified Windows task receipts are required' }
```

Expect distinct native instance GUIDs and `ok: true`. The browser should show `diagnostic_verified` with one selected, attempted and checked. The consumer should show `retained_receipt_verified` with the original Actions run ID and a SHA-256 of the retained receipt. A nonzero last result, missing receipt, `ok: false`, or evidence mismatch blocks cutover. A dated `.started` record without its corresponding JSON outcome indicates the task established identity and stopped before finishing. If even the start record is absent, check task result, interpreter path, execution policy and native identity attestation before repeating the rehearsal. A browser child timeout, nonzero exit or missing or invalid execution receipt blocks the audit without promoting its observations.

## Cut over and verify production

Keep both Hermes jobs paused. Replace the drained rehearsal definitions with the disabled production definitions and inspect them before enabling. The production workers require the arm record, which binds the two successful rehearsal receipts to this installation.

```powershell
foreach ($role in $roles) { MapsTask Replace $role production }
foreach ($role in $roles) { MapsTask Inspect $role production }
& $stagePython -I -S -B $worker arm
if ($LASTEXITCODE) { throw 'Could not arm this installation' }
foreach ($name in $taskNames) { Enable-ScheduledTask -TaskPath '\' -TaskName $name | Out-Null }
foreach ($role in $roles) { MapsTask Inspect $role production }
```

Verify after the next ordinary eligible turn for each role. For a normal browser run, match the Windows instance GUID with its hyphens removed to `scheduler_execution_id` in the audit's `last-run.json`. Match `audit_id`, the retained job ID and the batch counts as well. A successful `duplicate` receipt with `previous_state: complete` means the date's existing complete claim stayed in force. For the consumer, `pending` can represent genuine GitHub work still awaiting readback. Check referenced Actions run IDs against the original consumer receipts and verify the next scheduled reconciliation. A same-slot catch-up or an early logon yields a successful skip and does not reset the health check.

```powershell
foreach ($role in $roles) { MapsTask Inspect $role production }
Get-ChildItem -LiteralPath (Join-Path $inst 'runs') -Filter '*.json' -File |
    Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 8 |
    ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }
$audit = Get-Content -LiteralPath (Join-Path $auditState 'last-run.json') -Raw | ConvertFrom-Json
$audit | Select-Object scheduler_job_id,scheduler_execution_id,audit_id,state,batch
& $stagePython -I -S -B $worker health
```

The `health` command needs no scheduler context or GitHub access. Before arming it shows `unarmed`. After arming it exits nonzero for a failed outcome, missing due outcome after the grace interval, or a consumer receipt still pending past the consumer's two-hour stall threshold. The threshold follows the first attempt, including retries, and health can report it between scheduled runs. The Windows receipts record pending work and counts of held items without including case bodies, venues, URLs or credentials.

## Optional existing Hermes monitor

The parent can copy the standalone shim after arming the default installation and point the existing script-only monitor at it. Use the intended Python interpreter and the existing approved delivery target.

```powershell
$monitor = Join-Path $hermesHome 'scripts\bass_maps_windows_monitor.py'
if (Test-Path -LiteralPath $monitor) { throw 'Inspect the existing monitor shim before replacing it' }
Copy-Item -LiteralPath (Join-Path $repo 'windows_maps_monitor.py') -Destination $monitor
```
```

Empty stdout keeps a healthy or already-reported poll silent. Each role emits at most one notification until it has a new successful outcome. The local alert marker is written before emitting, so a delivery interruption can consume that notice. `health` continues to expose the fault and the receipts remain available. A missing, unreadable or failed monitor installation returns a nonzero result with a diagnostic on stderr. Run the shim directly during monitor setup.

`venues_unavailable` notifications include the unavailable count and a tally of allowlisted reasons when the receipt has batch counts. The native browser receipt also records per-venue stage and reason codes for unavailable observations and verified saved-CID lookups. A saved-CID lookup uses the link shared by the release and registry after ordinary discovery returns unavailable, and verifies the named panel, CID, identity, postcode and marker within the batch budget.

The shim defers a lone consumer receipt fault while the latest production run and its local receipts show that every failed part has a first replacement in flight after a blocked HTTP error with no case results. The grace expires 30 minutes after the earliest replacement started or at the original pending deadline, whichever comes first. During that grace the shim leaves the alert marker available for a later poll.

```powershell
& $stagePython -I -S -B $monitor
```

## Roll back

Disable the two Windows tasks first and wait for any in-flight execution to finish. Keep the standalone directory and all original snapshots and receipts for inspection. Only resume the original jobs when the parent has confirmed that their native Hermes execution identity works again.

```powershell
foreach ($name in $taskNames) { Disable-ScheduledTask -TaskPath '\' -TaskName $name | Out-Null }
$checks = foreach ($role in $roles) { MapsTask Inspect $role production | ConvertFrom-Json }
$checks | Select-Object Task,Enabled,Instances
if ($checks | Where-Object { $_.Enabled -or $_.Instances -ne 0 }) { throw 'Windows tasks have not drained' }
hermes cron resume 8f91e5f9b53b
hermes cron resume b3a04a05f37d
hermes cron list --all
```

Before production replacement, use `rehearsal` instead of `production` for the applicable inspection. If replacement stopped partway, inspect each role in the phase it reached. Suspend the optional health monitor when handing scheduling back. To retain both disabled definitions, stop there. If removal is required after both jobs have drained, remove those two definitions with the following command. The work and evidence directories stay on disk.

```powershell
foreach ($name in $taskNames) { Unregister-ScheduledTask -TaskPath '\' -TaskName $name -Confirm:$false }
```

## Offline fixture checks

```powershell
python -I -S -B tests/test_windows_maps.py -v
& (Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe') `
    -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File tests/test_windows_maps_identity.ps1
git diff --check
```
