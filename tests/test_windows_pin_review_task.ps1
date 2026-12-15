# Test the actual XML builder and process attestation without connecting to Task Scheduler.
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'windows_pin_review_task.ps1'
$errors = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$null, [ref]$errors)
if ($errors) { throw ($errors | Out-String) }
foreach ($name in @('Assert-Local','Escape-Xml','New-TaskXml')) {
    $definition = $tree.Find({ param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    . ([scriptblock]::Create($definition.Extent.Text))
}
$expectedSid = 'S-1-5-21-1-2-3-1000'
$actionId = 'BassBeerMap-PinReview'
$exe = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$workDir = 'C:\Example\Private & Sealed'
$runArguments = '-File "C:\Example\Private & Sealed\windows_pin_review_task.ps1" -Operation Run'
foreach ($Phase in @('rehearsal','production')) {
    $xml = [xml](New-TaskXml)
    $task = $xml.Task
    $principal = $task.Principals.Principal
    $settings = $task.Settings
    Assert-Local ($principal.UserId -ceq $expectedSid -and $principal.LogonType -eq 'InteractiveToken' -and
        $principal.RunLevel -eq 'LeastPrivilege') 'wrong_principal'
    Assert-Local ($settings.Enabled -eq 'false' -and $settings.MultipleInstancesPolicy -eq 'IgnoreNew' -and
        $settings.DisallowStartIfOnBatteries -eq 'false' -and $settings.StopIfGoingOnBatteries -eq 'false') 'wrong_settings'
    Assert-Local ($task.Actions.Exec.Arguments -ceq $runArguments -and $task.Actions.Exec.WorkingDirectory -ceq $workDir -and
        $task.Actions.Exec.Command -ceq $exe) 'wrong_action'
    if ($Phase -eq 'rehearsal') {
        Assert-Local (!$task.Triggers -and $settings.AllowStartOnDemand -eq 'true' -and
            $settings.StartWhenAvailable -eq 'false' -and $settings.ExecutionTimeLimit -eq 'PT5M') 'unsafe_rehearsal'
    } else {
        $calendar = $task.Triggers.CalendarTrigger
        $logon = $task.Triggers.LogonTrigger
        Assert-Local ($task.Triggers.ChildNodes.Count -eq 2 -and $calendar.ScheduleByDay.DaysInterval -eq '1' -and
            $calendar.StartBoundary -eq '2020-01-01T08:31:00' -and !$calendar.Repetition -and
            $logon.Delay -eq 'PT1M' -and $logon.UserId -ceq $expectedSid) 'wrong_production_triggers'
        Assert-Local ($settings.AllowStartOnDemand -eq 'false' -and $settings.StartWhenAvailable -eq 'true' -and
            $settings.ExecutionTimeLimit -eq 'PT45M') 'unsafe_production'
        $zone = [TimeZoneInfo]::FindSystemTimeZoneById('GMT Standard Time')
        $due = ([datetime]$calendar.StartBoundary).TimeOfDay
        foreach ($case in @(@('2026-03-28','08:31'), @('2026-03-29','07:31'),
                            @('2026-10-24','07:31'), @('2026-10-25','08:31'))) {
            $local = ([datetime]$case[0]).Date.Add($due)
            $utc = [TimeZoneInfo]::ConvertTimeToUtc($local, $zone)
            Assert-Local ($utc.ToString('HH:mm') -eq $case[1]) 'london_dst_timing_changed'
        }
    }
}
Assert-Local ($tree.Extent.Text.Contains('RegisterTask($taskName, (New-TaskXml), 1,')) 'missing_validate_only_flag'
& (Join-Path $PSScriptRoot 'test_windows_maps_identity.ps1') -Source $source
'Pin task XML, logon and London DST fixtures passed'
