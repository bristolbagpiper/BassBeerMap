# Windows PowerShell 5.1. Use the intended interactive user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Xml','Validate','Create','Arm','Disarm','Remove','Inspect','Run','Attest')]
    [string]$Operation,
    [Parameter(Mandatory)][ValidateSet('rehearsal','production')][string]$Phase,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{64}$')][string]$Seal
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$taskName = if ($Phase -eq 'production') { 'BassBeerMap Pin Review' } else { 'BassBeerMap Pin Review Rehearsal' }
$taskPath = '\' + $taskName
$actionId = 'BassBeerMap-PinReview'
$workDir = $PSScriptRoot
$script = Join-Path $workDir 'windows_pin_review_task.ps1'
$entry = Join-Path $workDir 'windows_pin_review.py'
$configPath = Join-Path $workDir 'private.json'
$exe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$prefix = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + $script + '"'
$runArguments = "$prefix -Operation Run -Phase $Phase -Seal $Seal"
$expectedSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value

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

function New-TaskXml {
    $triggers = ''
    $production = ($Phase -eq 'production').ToString().ToLowerInvariant()
    $demand = ($Phase -eq 'rehearsal').ToString().ToLowerInvariant()
    $deadline = if ($Phase -eq 'production') { 'PT45M' } else { 'PT5M' }
    if ($Phase -eq 'production') {
        $triggers = @"
<CalendarTrigger><StartBoundary>2020-01-01T08:31:00</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
<LogonTrigger><Enabled>true</Enabled><UserId>$expectedSid</UserId><Delay>PT1M</Delay></LogonTrigger>
"@
    }
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>BassBeerMap pin review ($Phase)</Description></RegistrationInfo>
  <Triggers>$triggers</Triggers>
  <Principals><Principal id="Owner"><UserId>$expectedSid</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>$production</StartWhenAvailable>
    <AllowStartOnDemand>$demand</AllowStartOnDemand>
    <Enabled>false</Enabled>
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

function Assert-Task($Task) {
    $definition = $Task.Definition
    $settings = $definition.Settings
    $production = $Phase -eq 'production'
    Assert-Local ($Task.Path -ceq $taskPath -and (Resolve-Sid $definition.Principal.UserId) -eq $expectedSid -and
        $definition.Principal.LogonType -eq 3 -and $definition.Principal.RunLevel -eq 0 -and
        $settings.MultipleInstances -eq 2 -and $settings.StartWhenAvailable -eq $production -and
        $settings.AllowDemandStart -ne $production -and !$settings.DisallowStartIfOnBatteries -and
        !$settings.StopIfGoingOnBatteries -and $definition.Actions.Count -eq 1) 'unexpected_task_definition'
    $action = $definition.Actions.Item(1)
    Assert-Local ($action.Type -eq 0 -and $action.Id -ceq $actionId -and $action.Path -ieq $exe -and
        $action.Arguments -ceq $runArguments -and $action.WorkingDirectory -ieq $workDir) 'unexpected_task_action'
    $triggers = $definition.Triggers
    if ($production) {
        Assert-Local ($triggers.Count -eq 2) 'unexpected_task_triggers'
        $calendar = $triggers.Item(1)
        $logon = $triggers.Item(2)
        Assert-Local ($calendar.Type -eq 2 -and $calendar.DaysInterval -eq 1 -and $calendar.Enabled -and
            $calendar.StartBoundary -ceq '2020-01-01T08:31:00' -and !$calendar.EndBoundary -and
            (!$calendar.RandomDelay -or $calendar.RandomDelay -eq 'PT0S') -and !$calendar.Repetition.Interval -and
            $logon.Type -eq 9 -and $logon.Enabled -and $logon.Delay -eq 'PT1M' -and
            !$logon.StartBoundary -and !$logon.EndBoundary -and !$logon.Repetition.Interval -and
            (Resolve-Sid $logon.UserId) -eq $expectedSid) 'unexpected_task_times'
    } else {
        Assert-Local ($triggers.Count -eq 0) 'rehearsal_must_have_no_triggers'
    }
    $minutes = if ($production) { 45 } else { 5 }
    Assert-Local ([Xml.XmlConvert]::ToTimeSpan($settings.ExecutionTimeLimit) -eq
        [TimeSpan]::FromMinutes($minutes)) 'unexpected_task_deadline'
}

function Get-ProcessById([uint32]$ProcessId) {
    Assert-Local ($ProcessId -gt 0) 'invalid_process_ancestry'
    $process = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$ProcessId"
    Assert-Local ($null -ne $process -and $process.ProcessId -eq $ProcessId) 'missing_process_ancestor'
    $process
}

function Get-OlderParent($Child) {
    $parent = Get-ProcessById $Child.ParentProcessId
    Assert-Local ($parent.CreationDate -and $Child.CreationDate -and
        $parent.CreationDate -le $Child.CreationDate) 'process_parent_reused'
    $parent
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
        # A shared engine PID alone does not identify a process. Refuse an
        # ambiguous engine rather than borrowing another task's instance.
        $inventory = $connection.GetRunningTasks(1)
        $engineInstances = 0
        foreach ($other in $inventory) {
            if ($other.EnginePID -eq $running.EnginePID) {
                $engineInstances++
                Assert-Local ([Guid]::Parse($other.InstanceGuid) -eq $native) 'scheduler_engine_ambiguous'
            }
        }
        Assert-Local ($engineInstances -eq 1) 'scheduler_engine_ownership_unavailable'
    }
    $running.Refresh()
    Assert-Local ($running.State -eq 4 -and [Guid]::Parse($running.InstanceGuid) -eq $native -and
        (Get-ProcessById $anchor.ProcessId).CreationDate -eq $anchor.CreationDate) 'task_instance_changed'
    $native.ToString('D')
}

function Assert-London {
    $zone = [TimeZoneInfo]::Local
    $year = [datetime]::UtcNow.Year
    Assert-Local ($zone.Id -eq 'GMT Standard Time' -and
        $zone.GetUtcOffset([datetime]::new($year, 1, 15, 12, 0, 0)).TotalMinutes -eq 0 -and
        $zone.GetUtcOffset([datetime]::new($year, 7, 15, 12, 0, 0)).TotalMinutes -eq 60) 'windows_time_zone_must_be_london'
}

function Assert-Rehearsed($Folder) {
    # Compare the real registration and last native completion to this seal's receipt.
    $rehearsal = $Folder.GetTask('BassBeerMap Pin Review Rehearsal')
    $taskPath = '\BassBeerMap Pin Review Rehearsal'
    $Phase = 'rehearsal'
    $runArguments = "$prefix -Operation Run -Phase rehearsal -Seal $Seal"
    Assert-Task $rehearsal
    $last = $rehearsal.LastRunTime.ToUniversalTime()
    Assert-Local (!$rehearsal.Enabled -and $rehearsal.GetInstances(0).Count -eq 0 -and
        $rehearsal.LastTaskResult -eq 0 -and $last -gt [datetime]::UtcNow.AddDays(-1)) 'fresh_native_rehearsal_required'
    $proof = @(Get-ChildItem -LiteralPath (Join-Path $workDir 'runs') -File -Filter '*.json' |
        Where-Object LastWriteTimeUtc -ge $last.AddMinutes(-1) |
        ForEach-Object {
            $record = Get-Content -LiteralPath $_.FullName -Encoding UTF8 -Raw | ConvertFrom-Json
            if ($record.phase -ceq 'rehearsal' -and $record.task -ceq 'BassBeerMap Pin Review Rehearsal' -and
                $record.state -ceq 'get_only_verified' -and $record.exit_code -eq 0 -and
                $record.seal -ceq $Seal -and $record.revision -ceq $config.revision -and
                $record.instance -match '^[0-9a-f-]{36}$' -and $_.BaseName.EndsWith('-' + $record.instance) -and
                [Math]::Abs((([datetimeoffset]$record.started).UtcDateTime - $last).TotalSeconds) -lt 120) {
                $record
            }
        })
    Assert-Local ($proof.Count -eq 1) 'native_rehearsal_receipt_required'
}

try {
    if ($Operation -notin @('Inspect','Disarm','Remove')) { Assert-London }
    Assert-Local ((Get-Sha $configPath) -ceq $Seal) 'configuration_seal_mismatch'
    $config = Get-Content -LiteralPath $configPath -Encoding UTF8 -Raw | ConvertFrom-Json
    Assert-Local ($config.version -eq 1 -and $config.sid -ceq $expectedSid -and
        (Get-Sha $entry) -ceq $config.files.'windows_pin_review.py' -and
        (Get-Sha $script) -ceq $config.files.'windows_pin_review_task.ps1') 'scheduler_code_or_user_changed'
    if ($Operation -eq 'Run') {
        & $config.app.python -I -B $entry task $Phase $Seal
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
        "Validated $Phase"
        exit 0
    }
    if ($Operation -eq 'Create') {
        # TASK_CREATE | TASK_DONT_ADD_PRINCIPAL_ACE | TASK_IGNORE_REGISTRATION_TRIGGERS
        $null = $folder.RegisterTask($taskName, (New-TaskXml), 50, $expectedSid, $null, 3, $null)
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
        & $config.app.python -I -B $entry preflight $Seal
        Assert-Local ($LASTEXITCODE -eq 0) 'promotion_preflight_failed'
        $registered.Enabled = $true
    }
    if ($Operation -eq 'Disarm') { $registered.Enabled = $false }
    if ($Operation -eq 'Remove') {
        Assert-Local (!$registered.Enabled -and $registered.GetInstances(0).Count -eq 0) 'disable_and_drain_before_remove'
        $folder.DeleteTask($taskName, 0)
        exit 0
    }
    [pscustomobject]@{
        Task = $registered.Path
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
