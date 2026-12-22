# Windows PowerShell 5.1. Use the intended interactive user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Xml','Validate','Create','Arm','Disarm','Remove','Inspect','Run','Attest')]
    [string]$Operation,
    [Parameter(Mandatory)][ValidateSet('pdf','validation','trading')][string]$Job,
    [Parameter(Mandatory)][ValidateSet('rehearsal','production')][string]$Phase,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{64}$')][string]$Seal
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$Job = $Job.ToLowerInvariant()
$Phase = $Phase.ToLowerInvariant()
$jobName = switch ($Job) {
    pdf { 'Update CSV From PDF' }
    validation { 'Map validation' }
    trading { 'Trading notice review' }
}
$baseName = 'BassBeerMap Directory ' + $jobName
$taskName = if ($Phase -eq 'production') { $baseName } else { $baseName + ' Rehearsal' }
$due = switch ($Job) {
    pdf { '06:17' }
    validation { '06:47' }
    trading { '05:23' }
}
$minutes = if ($Phase -eq 'rehearsal') { 5 } elseif ($Job -eq 'trading') { 20 } elseif ($Job -eq 'pdf') { 170 } else { 45 }
$taskPath = '\' + $taskName
$actionId = "BassBeerMap-Directory-$Job"
$workDir = $PSScriptRoot
$script = Join-Path $workDir 'windows_directory_clock_task.ps1'
$entry = Join-Path $workDir 'windows_directory_clock.py'
$configPath = Join-Path $workDir 'private.json'
$pinHelper = Join-Path $workDir 'windows_pin_review_task.ps1'
$exe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$prefix = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + $script + '"'
$runArguments = "$prefix -Operation Run -Job $Job -Phase $Phase -Seal $Seal"
$expectedSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$sddl = "O:${expectedSid}D:P(A;;GA;;;SY)(A;;GA;;;$expectedSid)"

function Assert-Local([bool]$Condition, [string]$Code) {
    if (!$Condition) { throw $Code }
}

function Get-Sha([string]$Path) {
    $item = Get-Item -LiteralPath $Path
    Assert-Local (!$item.PSIsContainer -and !($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) 'invalid_install_file'
    (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Connect-Scheduler {
    $connection = New-Object -ComObject 'Schedule.Service'
    $connection.Connect()
    $connection
}

function Escape-Xml([string]$Text) { [Security.SecurityElement]::Escape($Text) }

function New-TaskXml([switch]$Armed) {
    $triggers = ''
    $missedStart = ($Phase -eq 'production' -and $Job -ne 'trading').ToString().ToLowerInvariant()
    $demand = ($Phase -eq 'rehearsal').ToString().ToLowerInvariant()
    $deadline = "PT${minutes}M"
    $enabled = $Armed.IsPresent.ToString().ToLowerInvariant()
    if ($Phase -eq 'production') {
        $logonDelay = if ($Job -eq 'trading') { 'PT3M' } else { 'PT1M' }
        $triggers = @"
<CalendarTrigger><StartBoundary>2020-01-01T${due}:00</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
<LogonTrigger><Enabled>true</Enabled><UserId>$expectedSid</UserId><Delay>$logonDelay</Delay></LogonTrigger>
"@
        if ($Job -ne 'trading') {
            $triggers += '<RegistrationTrigger><Enabled>true</Enabled><Delay>PT1M</Delay></RegistrationTrigger>'
        }
    }
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>BassBeerMap directory $Job ($Phase)</Description></RegistrationInfo>
  <Triggers>$triggers</Triggers>
  <Principals><Principal id="Owner"><UserId>$expectedSid</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>$missedStart</StartWhenAvailable>
    <AllowStartOnDemand>$demand</AllowStartOnDemand>
    <Enabled>$enabled</Enabled>
    <ExecutionTimeLimit>$deadline</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Owner"><Exec id="$actionId"><Command>$(Escape-Xml $exe)</Command><Arguments>$(Escape-Xml $runArguments)</Arguments><WorkingDirectory>$(Escape-Xml $workDir)</WorkingDirectory></Exec></Actions>
</Task>
"@
}

function Resolve-Sid([string]$User) {
    if ($User -like 'S-1-*') { return $User }
    ([Security.Principal.NTAccount]$User).Translate([Security.Principal.SecurityIdentifier]).Value
}

function Assert-PrivatePath([string]$Path, [switch]$Root) {
    $item = Get-Item -LiteralPath $Path -Force
    $acl = Get-Acl -LiteralPath $Path
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    Assert-Local (!($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
        (!$Root -or $acl.AreAccessRulesProtected) -and
        $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ceq $expectedSid -and
        $rules.Count -gt 0 -and !@($rules | Where-Object { $_.IdentityReference.Value -cne $expectedSid }).Count) 'private_install_acl_required'
}

function Import-NativeProof {
    # Load the existing process and London time-zone checks from the sealed
    # pin helper. Execute only the selected function definitions.
    $errors = $null
    $tree = [System.Management.Automation.Language.Parser]::ParseFile($pinHelper, [ref]$null, [ref]$errors)
    Assert-Local (!$errors) 'invalid_pinned_native_helper'
    foreach ($name in @('Assert-London','Get-ProcessById','Get-OlderParent')) {
        $node = $tree.Find({ param($candidate)
            $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $candidate.Name -ceq $name
        }, $false)
        Assert-Local ($null -ne $node) 'missing_pinned_native_function'
        $node.Extent.Text
    }
}

function Assert-Task($Task) {
    $acl = [Security.AccessControl.RawSecurityDescriptor]::new($Task.GetSecurityDescriptor(5))
    $allowed = @($expectedSid, 'S-1-5-18')
    $actual = @($acl.DiscretionaryAcl | ForEach-Object {
        Assert-Local ($_ -is [Security.AccessControl.CommonAce] -and $_.AceType -eq 'AccessAllowed' -and
            $_.SecurityIdentifier.Value -cin $allowed) 'unexpected_task_acl'
        $_.SecurityIdentifier.Value
    } | Sort-Object -Unique)
    Assert-Local ($acl.Owner.Value -ceq $expectedSid -and
        ($acl.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclProtected) -and
        $actual.Count -eq 2) 'unexpected_task_acl'
    $definition = $Task.Definition
    $settings = $definition.Settings
    $production = $Phase -eq 'production'
    Assert-Local ($Task.Path -ceq $taskPath -and (Resolve-Sid $definition.Principal.UserId) -eq $expectedSid -and
        $definition.Principal.LogonType -eq 3 -and $definition.Principal.RunLevel -eq 0 -and
        $settings.MultipleInstances -eq 2 -and $settings.StartWhenAvailable -eq ($production -and $Job -ne 'trading') -and
        $settings.AllowDemandStart -ne $production -and !$settings.DisallowStartIfOnBatteries -and
        !$settings.StopIfGoingOnBatteries -and $definition.Actions.Count -eq 1) 'unexpected_task_definition'
    $action = $definition.Actions.Item(1)
    Assert-Local ($action.Type -eq 0 -and $action.Id -ceq $actionId -and $action.Path -ieq $exe -and
        $action.Arguments -ceq $runArguments -and $action.WorkingDirectory -ieq $workDir) 'unexpected_task_action'
    $triggers = $definition.Triggers
    if ($production) {
        $count = if ($Job -eq 'trading') { 2 } else { 3 }
        $logonDelay = if ($Job -eq 'trading') { 'PT3M' } else { 'PT1M' }
        Assert-Local ($triggers.Count -eq $count) 'unexpected_task_triggers'
        $calendar = $triggers.Item(1)
        $logon = $triggers.Item(2)
        Assert-Local ($calendar.Type -eq 2 -and $calendar.DaysInterval -eq 1 -and $calendar.Enabled -and
            $calendar.StartBoundary -ceq "2020-01-01T${due}:00" -and !$calendar.EndBoundary -and
            (!$calendar.RandomDelay -or $calendar.RandomDelay -eq 'PT0S') -and !$calendar.Repetition.Interval -and
            $logon.Type -eq 9 -and $logon.Enabled -and $logon.Delay -eq $logonDelay -and
            !$logon.StartBoundary -and !$logon.EndBoundary -and !$logon.Repetition.Interval -and
            (Resolve-Sid $logon.UserId) -eq $expectedSid) 'unexpected_task_times'
        if ($Job -ne 'trading') {
            $registration = $triggers.Item(3)
            Assert-Local ($registration.Type -eq 7 -and $registration.Enabled -and $registration.Delay -eq 'PT1M' -and
                !$registration.StartBoundary -and !$registration.EndBoundary -and !$registration.Repetition.Interval) 'unexpected_task_times'
        }
    } else {
        Assert-Local ($triggers.Count -eq 0) 'rehearsal_must_have_no_triggers'
    }
    Assert-Local ([Xml.XmlConvert]::ToTimeSpan($settings.ExecutionTimeLimit) -eq
        [TimeSpan]::FromMinutes($minutes)) 'unexpected_task_deadline'
}

function Assert-DirectorySibling($Connection, $Other) {
    Assert-Local ($Job -cne 'trading' -and $Phase -ceq 'production' -and $Other.State -eq 4) 'scheduler_engine_ambiguous'
    # Scope changes to the sibling's exact definition. Assert-Task checks its
    # action arguments, installation seal, task DACL and interactive principal.
    $Job = if ($Job -ceq 'pdf') { 'validation' } else { 'pdf' }
    $taskPath = if ($Job -ceq 'pdf') { '\BassBeerMap Directory Update CSV From PDF' } else { '\BassBeerMap Directory Map validation' }
    $due = if ($Job -ceq 'pdf') { '06:17' } else { '06:47' }
    $minutes = if ($Job -ceq 'pdf') { 170 } else { 45 }
    $actionId = "BassBeerMap-Directory-$Job"
    $runArguments = "$prefix -Operation Run -Job $Job -Phase production -Seal $Seal"
    Assert-Local ($Other.Path -ceq $taskPath -and
        ($Other.CurrentAction -ceq $actionId -or $Other.CurrentAction -ieq $exe)) 'scheduler_engine_ambiguous'
    $registered = $Connection.GetFolder('\').GetTask($taskPath)
    Assert-Task $registered
    $instances = $registered.GetInstances(0)
    Assert-Local ($instances.Count -eq 1 -and
        [Guid]::Parse($instances.Item(1).InstanceGuid) -eq [Guid]::Parse($Other.InstanceGuid)) 'scheduler_engine_ambiguous'
}

function Get-Instance {
    # Attest is a child of the isolated Python worker. The official Windows venv
    # redirector can add one extra Python process. A shell launched by hand cannot
    # substitute for the scheduler-owned PowerShell action.
    $probe = Get-ProcessById $PID
    $worker = Get-OlderParent $probe
    Assert-Local ($worker.Name -ieq 'python.exe') 'missing_python_worker'
    $launcher = Get-OlderParent $worker
    if ($launcher.Name -ieq 'python.exe') {
        $anchor = Get-OlderParent $launcher
    } else {
        $anchor = $launcher
        $launcher = $worker
    }
    Assert-Local ($launcher.ExecutablePath -ieq $config.app.python -and
        $anchor.ExecutablePath -ieq $exe) 'unexpected_task_process_image'
    $expectedCommand = '^(?:"' + [regex]::Escape($exe) + '"|' + [regex]::Escape($exe) + ')\s+' +
        [regex]::Escape($runArguments) + '$'
    Assert-Local ($anchor.CommandLine -imatch $expectedCommand) 'unexpected_task_command_line'
    $owner = Invoke-CimMethod -InputObject $anchor -MethodName GetOwnerSid
    Assert-Local ($owner.ReturnValue -eq 0 -and $owner.Sid -eq $expectedSid) 'unexpected_task_process_owner'
    $engine = Get-OlderParent $anchor
    $connection = Connect-Scheduler
    $registered = $connection.GetFolder('\').GetTask($taskName)
    Assert-Task $registered
    $instances = $registered.GetInstances(0)
    Assert-Local ($instances.Count -eq 1) 'task_instance_not_unique'
    $running = $instances.Item(1)
    $running.Refresh()
    Assert-Local ($running.State -eq 4 -and $running.Path -ceq $taskPath -and
        ($running.CurrentAction -ceq $actionId -or $running.CurrentAction -ieq $exe) -and
        ($running.EnginePID -eq $anchor.ProcessId -or $running.EnginePID -eq $engine.ProcessId)) 'running_action_does_not_own_process'
    $native = [Guid]::Parse($running.InstanceGuid)
    Assert-Local ($native -ne [Guid]::Empty) 'invalid_native_instance'
    if ($running.EnginePID -ne $anchor.ProcessId) {
        # Keep the original shared-engine guard. The other sealed directory
        # production task can share it only if its distinct registration and
        # current action are verified against the same release and owner.
        $inventory = $connection.GetRunningTasks(1)
        $own = 0
        foreach ($other in $inventory) {
            if ($other.EnginePID -ne $running.EnginePID) { continue }
            if ([Guid]::Parse($other.InstanceGuid) -eq $native) {
                $own++
            } else {
                Assert-DirectorySibling $connection $other
            }
        }
        Assert-Local ($own -eq 1) 'scheduler_engine_ownership_unavailable'
    }
    $running.Refresh()
    Assert-Local ($running.State -eq 4 -and [Guid]::Parse($running.InstanceGuid) -eq $native -and
        (Get-ProcessById $anchor.ProcessId).CreationDate -eq $anchor.CreationDate) 'task_instance_changed'
    $native.ToString('D')
}

function Assert-Rehearsed($Folder) {
    # Compare the real registration and last native completion to this seal's receipt.
    $rehearsalName = $baseName + ' Rehearsal'
    $rehearsal = $Folder.GetTask($rehearsalName)
    $taskPath = '\' + $rehearsalName
    $Phase = 'rehearsal'
    $minutes = 5
    $runArguments = "$prefix -Operation Run -Job $Job -Phase rehearsal -Seal $Seal"
    Assert-Task $rehearsal
    $last = $rehearsal.LastRunTime.ToUniversalTime()
    Assert-Local (!$rehearsal.Enabled -and $rehearsal.GetInstances(0).Count -eq 0 -and
        $rehearsal.LastTaskResult -eq 0 -and $last -gt [datetime]::UtcNow.AddDays(-1)) 'fresh_native_rehearsal_required'
    $proof = @(Get-ChildItem -LiteralPath (Join-Path $workDir 'runs') -File -Filter "$Job-*.json" |
        Where-Object LastWriteTimeUtc -ge $last.AddMinutes(-1) |
        ForEach-Object {
            Assert-PrivatePath $_.FullName
            $record = Get-Content -LiteralPath $_.FullName -Encoding UTF8 -Raw | ConvertFrom-Json
            if ($record.phase -ceq 'rehearsal' -and $record.task -ceq $rehearsalName -and $record.job -ceq $Job -and
                $record.state -ceq 'get_only_verified' -and $record.exit_code -eq 0 -and
                $record.seal -ceq $Seal -and $record.revision -ceq $config.revision -and
                $record.instance -match '^[0-9a-f-]{36}$' -and $_.BaseName.EndsWith('-' + $record.instance) -and
                [Math]::Abs((([datetimeoffset]$record.started).UtcDateTime - $last).TotalSeconds) -lt 120) {
                $record
            }
        })
    Assert-Local ($proof.Count -eq 1) 'native_rehearsal_receipt_required'
}

# Trading logons outside the catch-up window should not start an observer or
# contend with the already installed PDF and validation tasks.
if ($Job -eq 'trading' -and $Phase -eq 'production' -and $Operation -eq 'Run') {
    $wall = [datetime]::Now.TimeOfDay
    if ($wall -lt [timespan]'05:23:00' -or $wall -ge [timespan]'05:53:00') { exit 0 }
}

try {
    $privateRoot = Split-Path -Parent $workDir
    Assert-Local ((Split-Path -Leaf $privateRoot) -ceq 'BassBeerMap-DirectoryClock') 'wrong_private_root'
    Assert-PrivatePath $privateRoot -Root
    Assert-PrivatePath $workDir
    Assert-PrivatePath (Join-Path $workDir 'runs')
    $claims = Join-Path $privateRoot 'claims'
    Assert-PrivatePath $claims
    if ($Phase -eq 'production' -and $Operation -in @('Run','Attest')) {
        $date = [datetime]::Now.ToString('yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
        foreach ($name in @("$Job.lock","$Job-$date.claim.json","$Job-$date.run.json")) {
            $path = Join-Path $claims $name
            if (Test-Path -LiteralPath $path) { Assert-PrivatePath $path }
        }
    }
    Assert-PrivatePath $configPath
    Assert-Local ((Get-Sha $configPath) -ceq $Seal) 'configuration_seal_mismatch'
    $config = Get-Content -LiteralPath $configPath -Encoding UTF8 -Raw | ConvertFrom-Json
    Assert-Local ($config.version -eq 1 -and $config.sid -ceq $expectedSid -and
        $config.revision -ceq (Split-Path -Leaf $workDir) -and
        $config.gates.PSObject.Properties.Name -ccontains $Job -and
        (Get-Sha $entry) -ceq $config.files.'windows_directory_clock.py' -and
        (Get-Sha $script) -ceq $config.files.'windows_directory_clock_task.ps1' -and
        (Get-Sha $pinHelper) -ceq $config.files.'windows_pin_review_task.ps1') 'scheduler_code_or_user_changed'
    foreach ($file in $config.files.PSObject.Properties.Name) {
        Assert-Local ($file -cmatch '^[a-z][a-z0-9_]*\.(py|ps1)$') 'invalid_payload_filename'
        Assert-PrivatePath (Join-Path $workDir $file)
    }
    . ([scriptblock]::Create((Import-NativeProof) -join [Environment]::NewLine))
    if ($Operation -notin @('Inspect','Disarm','Remove')) { Assert-London }
    if ($Operation -eq 'Run') {
        & $config.app.python -I -S -B $entry task $Job $Phase $Seal
        exit $LASTEXITCODE
    }
    if ($Operation -eq 'Attest') {
        Get-Instance
        exit 0
    }
    if ($Operation -eq 'Xml') {
        New-TaskXml
        exit 0
    }
    $service = Connect-Scheduler
    $folder = $service.GetFolder('\')
    if ($Operation -eq 'Validate') {
        # TASK_VALIDATE_ONLY never registers a definition.
        $null = $folder.RegisterTask($taskName, (New-TaskXml), 1, $expectedSid, $null, 3, $null)
        "Validated $Job $Phase"
        exit 0
    }
    if ($Operation -eq 'Create') {
        # TASK_CREATE | TASK_DONT_ADD_PRINCIPAL_ACE | TASK_IGNORE_REGISTRATION_TRIGGERS
        $null = $folder.RegisterTask($taskName, (New-TaskXml), 50, $expectedSid, $null, 3, $sddl)
    }
    $registered = $folder.GetTask($taskName)
    Assert-Task $registered
    if ($Operation -eq 'Create') {
        Assert-Local (!$registered.Enabled -and $registered.GetInstances(0).Count -eq 0) 'task_was_not_registered_disabled'
    }
    if ($Operation -eq 'Arm') {
        Assert-Local ($Phase -eq 'production' -and !$registered.Enabled -and
            $registered.GetInstances(0).Count -eq 0) 'arm_requires_disabled_production'
        Assert-Rehearsed $folder
        & $config.app.python -I -S -B $entry preflight $Job $Seal
        Assert-Local ($LASTEXITCODE -eq 0) 'promotion_preflight_failed'
        # TASK_UPDATE | TASK_DONT_ADD_PRINCIPAL_ACE. Only the original pair has
        # a registration trigger. Trading starts naturally at the next slot.
        $registered = $folder.RegisterTask($taskName, (New-TaskXml -Armed), 20, $expectedSid, $null, 3, $sddl)
        Assert-Task $registered
        Assert-Local $registered.Enabled 'task_was_not_armed'
    }
    if ($Operation -eq 'Disarm') { $registered.Enabled = $false }
    if ($Operation -eq 'Remove') {
        Assert-Local (!$registered.Enabled -and $registered.GetInstances(0).Count -eq 0) 'disable_and_drain_before_remove'
        $folder.DeleteTask($taskName, 0)
        exit 0
    }
    [pscustomobject]@{
        Task = $registered.Path
        Job = $Job
        Phase = $Phase
        Enabled = $registered.Enabled
        State = $registered.State
        Instances = $registered.GetInstances(0).Count
        NextRunTime = $registered.NextRunTime
        LastRunTime = $registered.LastRunTime
        LastTaskResult = ('0x{0:X8}' -f $registered.LastTaskResult)
    } | ConvertTo-Json -Compress
} catch {
    $safe = if ($_.Exception.Message -cmatch '^[a-z_]{1,80}$') { $_.Exception.Message }
            else { 'windows_scheduler_error (0x{0:X8})' -f $_.Exception.HResult }
    [Console]::Error.WriteLine($safe)
    exit 1
}
