# Run the ten production Maps rechecks now

Promote the reviewed commit to `main` and upgrade both existing pinned launchers using the installation steps in [BASS_MAPS_CASES.md](BASS_MAPS_CASES.md). Run both installers with `--check`. Keep the existing scheduler jobs, launcher locations and state directories. The browser launcher is `run-bass-google-audit.py`. The case launcher is `bass_maps_cases_daily.py`.

Use a standalone PowerShell window. The commands take the absolute `launcher` and `interpreter` paths returned by the installer checks, so they work from any directory without PATH entries or scheduler variables.

```powershell
$auditPython = Read-Host 'Audit installer check interpreter (absolute path)'
$auditLauncher = Read-Host 'Audit installer check launcher (absolute path)'
$casePython = Read-Host 'Case installer check interpreter (absolute path)'
$caseLauncher = Read-Host 'Case installer check launcher (absolute path)'

$queueJson = & $auditPython -I -B $auditLauncher --show-recheck-queue
if ($LASTEXITCODE -ne 0) { throw 'Could not verify the pending queue' }
$queue = $queueJson | ConvertFrom-Json
$queue.requests | Format-Table issue, venue, attempt, due
$queue.digest
$expectedIssues = 55..64
$queuedIssues = @($queue.requests.issue | Sort-Object)
if ($queuedIssues.Count -ne 10 -or (Compare-Object $expectedIssues $queuedIssues)) {
    throw 'The pending queue does not contain exactly the ten authorized original issues'
}

$approvedDigest = Read-Host 'Paste the reviewed SHA-256 to authorize one browser run'
if ($approvedDigest -cne $queue.digest) { throw 'Authorization digest differs from the reviewed queue' }
$auditJson = & $auditPython -I -B $auditLauncher --run-rechecks-now $approvedDigest
$auditJson
$auditResult = $auditJson | ConvertFrom-Json
if ([int]$auditResult.results -lt 1 -or $auditResult.state -eq 'blocked') {
    throw 'The browser run produced no usable result set'
}

& $casePython -I -B $caseLauncher --apply-rechecks-now $approvedDigest
```

The browser result should show `state: complete`, `requested: 10`, `results: 10`, and the audit and browser execution IDs. If it reports `partial`, the case launcher can apply only the venues with verified observations. Report the missing venues. An interrupted claim stays reserved for review. Reusing its digest cannot launch a second browser run.

The case launcher uses the existing App and issue-only workflow. Record its `run_id` values, then rerun the following command after those workflows finish to verify their artifacts. The same command can reconcile a pending dispatch without creating another browser attempt.

```powershell
& $casePython -I -B $caseLauncher --apply-rechecks-now $approvedDigest
```

Require `state: complete`, `verified_results: 10`, and `accepted: 10`, with a `rechecked` receipt on each original issue and its immutable `issue_id`. Check the issue journal for `Early on-demand Maps check` and the original due time. Repeating the apply command should return the same completed receipt IDs. The separate `maps-recheck-on-demand.json` record retains the authorization and real browser times. The daily audit keeps its existing snapshot, scheduler claim and receipt paths.
