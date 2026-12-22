# Exercise the real definition builder, admission checks and pinned native proof without COM or network.
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$source = Join-Path $repo 'windows_directory_clock_task.ps1'
$pinHelper = Join-Path $repo 'windows_pin_review_task.ps1'
$errors = $null
$tree = [Management.Automation.Language.Parser]::ParseFile($source, [ref]$null, [ref]$errors)
if ($errors) { throw ($errors | Out-String) }
foreach ($name in @('Assert-Local','Escape-Xml','Import-NativeProof','New-TaskXml','Resolve-Sid',
                    'Assert-Task','Assert-DirectorySibling','Get-Instance')) {
    $definition = $tree.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $false)
    . ([scriptblock]::Create($definition.Extent.Text))
}
. ([scriptblock]::Create((Import-NativeProof) -join [Environment]::NewLine))
Assert-Local ($null -ne (Get-Command Get-Instance)) 'pinned_attestation_missing'

$expectedSid = 'S-1-5-21-1-2-3-1000'
$exe = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$workDir = 'C:\Example\Private & Sealed'
$zone = [TimeZoneInfo]::FindSystemTimeZoneById('GMT Standard Time')
$spec = @{
    pdf = @{Due = '06:17'; Summer = '05:17'; Limit = 170}
    validation = @{Due = '06:47'; Summer = '05:47'; Limit = 45}
    trading = @{Due = '05:23'; Summer = '04:23'; Limit = 20}
}
$productions = @{}
$prefix = '-File "fixture"'
$Seal = 'a' * 64

function As-Collection([object[]]$Items) {
    $collection = [pscustomobject]@{Values = $Items; Count = $Items.Count}
    $collection | Add-Member ScriptMethod Item { param($Index) $this.Values[$Index - 1] }
    $collection
}

foreach ($Job in @('pdf','validation','trading')) {
    $due = $spec[$Job].Due
    $actionId = "BassBeerMap-Directory-$Job"
    foreach ($Phase in @('rehearsal','production')) {
        $production = $Phase -eq 'production'
        $minutes = if ($production) { $spec[$Job].Limit } else { 5 }
        $taskPath = "\fixture-$Job-$Phase"
        $runArguments = "-File `"$workDir\windows_directory_clock_task.ps1`" -Operation Run -Job $Job -Phase $Phase"
        $task = ([xml](New-TaskXml)).Task
        $principal = $task.Principals.Principal
        $settings = $task.Settings
        Assert-Local ($principal.UserId -ceq $expectedSid -and $principal.LogonType -eq 'InteractiveToken' -and
            $principal.RunLevel -eq 'LeastPrivilege') 'wrong_principal'
        Assert-Local ($settings.Enabled -eq 'false' -and $settings.MultipleInstancesPolicy -eq 'IgnoreNew' -and
            $settings.DisallowStartIfOnBatteries -eq 'false' -and $settings.StopIfGoingOnBatteries -eq 'false' -and
            $settings.ExecutionTimeLimit -eq "PT${minutes}M") 'wrong_settings'
        Assert-Local ($task.Actions.Exec.Arguments -ceq $runArguments -and
            $task.Actions.Exec.WorkingDirectory -ceq $workDir -and $task.Actions.Exec.Command -ceq $exe) 'wrong_action'
        $triggers = @()
        if ($production) {
            $calendar = $task.Triggers.CalendarTrigger
            $logon = $task.Triggers.LogonTrigger
            $register = $task.Triggers.RegistrationTrigger
            $catchup = if ($Job -eq 'trading') { 'PT3M' } else { 'PT1M' }
            Assert-Local ($calendar.ScheduleByDay.DaysInterval -eq '1' -and
                $calendar.StartBoundary -ceq "2020-01-01T${due}:00" -and !$calendar.Repetition -and
                $logon.Delay -eq $catchup -and $logon.UserId -ceq $expectedSid -and
                $settings.AllowStartOnDemand -eq 'false' -and
                ([xml](New-TaskXml -Armed)).Task.Settings.Enabled -eq 'true') 'wrong_production_triggers'
            if ($Job -eq 'trading') {
                Assert-Local ($task.Triggers.ChildNodes.Count -eq 2 -and !$register -and
                    $settings.StartWhenAvailable -eq 'false') 'trading_requires_natural_first_start'
            } else {
                Assert-Local ($task.Triggers.ChildNodes.Count -eq 3 -and $register.Delay -eq 'PT1M' -and
                    !$register.Repetition -and !$register.EndBoundary -and
                    $settings.StartWhenAvailable -eq 'true') 'wrong_registration_trigger'
            }
            foreach ($case in @(@('2026-03-28',$due), @('2026-03-29',$spec[$Job].Summer),
                                @('2026-10-24',$spec[$Job].Summer), @('2026-10-25',$due))) {
                $local = ([datetime]$case[0]).Date.Add(([datetime]$calendar.StartBoundary).TimeOfDay)
                $utc = [TimeZoneInfo]::ConvertTimeToUtc($local, $zone)
                Assert-Local ($utc.ToString('HH:mm') -ceq $case[1]) 'london_dst_timing_changed'
            }
            $triggers = @(
                @{Type=2; DaysInterval=1; Enabled=$true; StartBoundary=$calendar.StartBoundary; Repetition=@{}},
                @{Type=9; Enabled=$true; UserId=$logon.UserId; Delay=$logon.Delay; Repetition=@{}}
            )
            if ($register) { $triggers += @{Type=7; Enabled=$true; Delay=$register.Delay; Repetition=@{}} }
        } else {
            Assert-Local (!$task.Triggers -and $settings.AllowStartOnDemand -eq 'true' -and
                $settings.StartWhenAvailable -eq 'false') 'unsafe_rehearsal'
        }
        $registered = [pscustomobject]@{
            Path = $taskPath
            Sddl = "O:${expectedSid}D:P(A;;GA;;;SY)(A;;GA;;;$expectedSid)"
            Definition = @{
                Principal = @{UserId=$expectedSid; LogonType=3; RunLevel=0}
                Settings = @{MultipleInstances=2; StartWhenAvailable=($production -and $Job -ne 'trading'); AllowDemandStart=!$production;
                             ExecutionTimeLimit=$settings.ExecutionTimeLimit}
                Triggers = As-Collection $triggers
                Actions = As-Collection @(@{Type=0; Id=$actionId; Path=$exe; Arguments=$runArguments;
                                            WorkingDirectory=$workDir})
            }
        }
        $registered | Add-Member ScriptMethod GetSecurityDescriptor { param($Mask) $this.Sddl }
        Assert-Task $registered
        $registered.Sddl += '(A;;GA;;;WD)'
        try {
            Assert-Task $registered
            throw 'wrong_acl_accepted'
        } catch {
            if ($_.Exception.Message -ne 'unexpected_task_acl') { throw }
        }
        if ($production -and $Job -ne 'trading') {
            $registered.Path = if ($Job -eq 'pdf') { '\BassBeerMap Directory Update CSV From PDF' } else { '\BassBeerMap Directory Map validation' }
            $registered.Sddl = "O:${expectedSid}D:P(A;;GA;;;SY)(A;;GA;;;$expectedSid)"
            $registered.Definition.Actions.Item(1).Arguments = "$prefix -Operation Run -Job $Job -Phase production -Seal $Seal"
            $active = [pscustomobject]@{InstanceGuid = [Guid]::NewGuid().ToString(); Path = $registered.Path;
                                       State = 4; CurrentAction = $actionId}
            $registered | Add-Member NoteProperty Instances (As-Collection @($active))
            $registered | Add-Member ScriptMethod GetInstances { param($Flags) $this.Instances }
            $productions[$Job] = $registered
        }
    }
}
$folder = [pscustomobject]@{Tasks = @($productions.Values)}
$folder | Add-Member ScriptMethod GetTask { param($Path) $this.Tasks | Where-Object Path -ceq $Path }
$connection = [pscustomobject]@{Folder = $folder}
$connection | Add-Member ScriptMethod GetFolder { param($Path) $this.Folder }
foreach ($Job in 'pdf','validation') {
    $otherJob = if ($Job -eq 'pdf') { 'validation' } else { 'pdf' }
    $other = $productions[$otherJob].Instances.Item(1)
    Assert-DirectorySibling $connection $other
    $other.CurrentAction = 'another-action'
    try {
        Assert-DirectorySibling $connection $other
        throw 'wrong_sibling_accepted'
    } catch {
        if ($_.Exception.Message -ne 'scheduler_engine_ambiguous') { throw }
    }
    $other.CurrentAction = "BassBeerMap-Directory-$otherJob"
}
$Job = 'trading'
try {
    Assert-DirectorySibling $connection $productions.pdf.Instances.Item(1)
    throw 'trading_sibling_accepted'
} catch {
    if ($_.Exception.Message -ne 'scheduler_engine_ambiguous') { throw }
}
Assert-Local ($tree.Extent.Text.Contains('RegisterTask($taskName, (New-TaskXml), 1,')) 'missing_validate_only_flag'
Assert-Local ($tree.Extent.Text.Contains('RegisterTask($taskName, (New-TaskXml), 50,')) 'missing_disabled_create_flag'
Assert-Local ($tree.Extent.Text.Contains('RegisterTask($taskName, (New-TaskXml -Armed), 20,')) 'missing_native_arm_update'
& (Join-Path $PSScriptRoot 'test_windows_maps_identity.ps1') -Source $source
'Directory task XML, ACL admission, native identity and London DST fixtures passed'
