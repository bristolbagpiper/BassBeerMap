# Windows PowerShell 5.1. Run all deployment commands as the intended interactive user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Xml','Create','Replace','Inspect','Run','Attest')][string]$Operation,
    [Parameter(Mandatory)][ValidateSet('browser','consumer')][string]$Role,
    [Parameter(Mandatory)][ValidateSet('rehearsal','production')][string]$Phase,
    [ValidatePattern('^[0-9a-f]{64}$')][string]$Seal
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$taskName = if ($Role -eq 'browser') { 'BassBeerMap Maps Browser' } else { 'BassBeerMap Maps Consumer' }
$taskPath = '\' + $taskName
$actionId = 'BassBeerMap-' + $Role
$workDir = $PSScriptRoot
$script = Join-Path $workDir 'windows_maps_task.ps1'
$entry = Join-Path $workDir 'windows_maps.py'
$configPath = Join-Path $workDir 'private.json'
$exe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$prefix = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + $script + '"'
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
    $deadline = if ($Role -eq 'browser') { 'PT35M' } else { 'PT25M' }
    if ($Phase -eq 'production') {
        $time = if ($Role -eq 'browser') { '07:40:00' } else { '08:12:00' }
        $repeat = if ($Role -eq 'consumer') {
            '<Repetition><Interval>PT15M</Interval><Duration>PT3H46M</Duration><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>'
        } else { '' }
        $triggers = @"
<CalendarTrigger id="daily">$repeat<StartBoundary>2020-01-01T$time</StartBoundary><EndBoundary>2099-12-31T23:59:59</EndBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
<LogonTrigger id="logon"><Enabled>true</Enabled><UserId>$expectedSid</UserId><Delay>PT1M</Delay></LogonTrigger>
"@
    }
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>BassBeerMap $Role ($Phase)</Description></RegistrationInfo>
  <Triggers>$triggers</Triggers>
  <Principals><Principal id="Owner"><UserId>$expectedSid</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>false</Enabled>
    <ExecutionTimeLimit>$deadline</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Owner"><Exec id="$actionId"><Command>$(Escape-Xml $exe)</Command><Arguments>$(Escape-Xml $runArguments)</Arguments><WorkingDirectory>$(Escape-Xml $workDir)</WorkingDirectory></Exec></Actions>
</Task>
"@
}

function Assert-Task($Task) {
    $definition = $Task.Definition
    $user = $definition.Principal.UserId
    if ($user -ne $expectedSid) {
        $user = ([Security.Principal.NTAccount]$user).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    Assert-Local ($Task.Path -ceq $taskPath -and $user -eq $expectedSid -and
        $definition.Principal.LogonType -eq 3 -and $definition.Principal.RunLevel -eq 0 -and
        $definition.Settings.MultipleInstances -eq 2 -and $definition.Settings.StartWhenAvailable -and
        $definition.Settings.AllowDemandStart -and !$definition.Settings.DisallowStartIfOnBatteries -and
        !$definition.Settings.StopIfGoingOnBatteries -and $definition.Actions.Count -eq 1) 'unexpected_task_definition'
    $action = $definition.Actions.Item(1)
    Assert-Local ($action.Type -eq 0 -and $action.Id -ceq $actionId -and $action.Path -ieq $exe -and
        $action.Arguments -ceq $runArguments -and $action.WorkingDirectory -ieq $workDir) 'unexpected_task_action'
    $triggers = $definition.Triggers
    if ($Phase -eq 'rehearsal') {
        Assert-Local ($triggers.Count -eq 0) 'rehearsal_must_have_no_triggers'
    } else {
        Assert-Local ($triggers.Count -eq 2) 'unexpected_task_triggers'
        $calendar = $triggers.Item(1)
        $logon = $triggers.Item(2)
        $expectedTime = if ($Role -eq 'browser') { '07:40:00' } else { '08:12:00' }
        Assert-Local ($calendar.Type -eq 2 -and $calendar.DaysInterval -eq 1 -and $calendar.Enabled -and
            $calendar.StartBoundary -ceq "2020-01-01T$expectedTime" -and
            $calendar.EndBoundary -ceq '2099-12-31T23:59:59' -and
            $logon.Type -eq 9 -and $logon.Enabled -and $logon.Delay -eq 'PT1M') 'unexpected_task_times'
        $logonUser = $logon.UserId
        if ($logonUser -ne $expectedSid) {
            $logonUser = ([Security.Principal.NTAccount]$logonUser).Translate([Security.Principal.SecurityIdentifier]).Value
        }
        Assert-Local ($logonUser -eq $expectedSid) 'unexpected_logon_user'
        if ($Role -eq 'consumer') {
            Assert-Local ($calendar.Repetition.Interval -eq 'PT15M' -and
                [Xml.XmlConvert]::ToTimeSpan($calendar.Repetition.Duration) -eq [TimeSpan]::FromMinutes(226) -and
                !$calendar.Repetition.StopAtDurationEnd) 'unexpected_consumer_repetition'
        } else {
            Assert-Local (!$calendar.Repetition.Interval) 'unexpected_browser_repetition'
        }
    }
    $deadline = if ($Role -eq 'browser') { 35 } else { 25 }
    Assert-Local ([Xml.XmlConvert]::ToTimeSpan($definition.Settings.ExecutionTimeLimit) -eq
        [TimeSpan]::FromMinutes($deadline)) 'unexpected_task_deadline'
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
    Assert-Local ($launcher.ExecutablePath -ieq $config.$Role.python -and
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

try {
    $zone = [TimeZoneInfo]::Local
    $year = [datetime]::UtcNow.Year
    Assert-Local ($zone.Id -eq 'GMT Standard Time' -and
        $zone.GetUtcOffset([datetime]::new($year, 1, 15, 12, 0, 0)).TotalMinutes -eq 0 -and
        $zone.GetUtcOffset([datetime]::new($year, 7, 15, 12, 0, 0)).TotalMinutes -eq 60) 'windows_time_zone_must_be_london'
    $actualSeal = Get-Sha $configPath
    if (!$Seal -and $Operation -in @('Xml','Create','Replace','Inspect')) { $Seal = $actualSeal }
    Assert-Local ($actualSeal -ceq $Seal) 'configuration_seal_mismatch'
    $config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
    Assert-Local ($config.version -eq 1 -and $config.sid -eq $expectedSid -and
        (Get-Sha $entry) -ceq $config.code.'windows_maps.py' -and
        (Get-Sha $script) -ceq $config.code.'windows_maps_task.ps1') 'scheduler_code_or_user_changed'
    $suffix = "-Role $Role -Phase $Phase -Seal $Seal"
    $runArguments = "$prefix -Operation Run $suffix"
    if ($Operation -eq 'Run') {
        $python = $config.$Role.python
        & $python -I -S -B $entry task $Role $Phase $Seal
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
    if ($Operation -in @('Create','Replace')) {
        # TASK_CREATE vs. TASK_UPDATE, never CREATE_OR_UPDATE. Only replace
        # a disabled rehearsal/production task for this installation.
        $flag = 2
        if ($Operation -eq 'Replace') {
            $previous = $folder.GetTask($taskName)
            Assert-Local (!$previous.Enabled -and $previous.GetInstances(0).Count -eq 0) 'disable_and_drain_existing_task'
            $previousAction = $previous.Definition.Actions.Item(1)
            $allowed = @('rehearsal','production') | ForEach-Object {
                "$prefix -Operation Run -Role $Role -Phase $_ -Seal $Seal"
            }
            Assert-Local ($previous.Definition.Actions.Count -eq 1 -and $previousAction.Path -ieq $exe -and
                $previousAction.Id -ceq $actionId -and $previousAction.Arguments -cin $allowed -and
                $previousAction.WorkingDirectory -ieq $workDir) 'refusing_to_replace_foreign_task'
            $flag = 4
        }
        # TASK_DONT_ADD_PRINCIPAL_ACE + TASK_IGNORE_REGISTRATION_TRIGGERS
        $null = $folder.RegisterTask($taskName, (New-TaskXml), ($flag + 16 + 32), $expectedSid, $null, 3, $null)
    }
    $registered = $folder.GetTask($taskName)
    Assert-Task $registered
    if ($Operation -in @('Create','Replace')) {
        Assert-Local (!$registered.Enabled -and $registered.GetInstances(0).Count -eq 0) 'task_was_not_registered_disabled'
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
        Principal = $expectedSid
        ActionId = $actionId
        LogonType = 'InteractiveToken'
        RunLevel = 'LeastPrivilege'
        MultipleInstances = 'IgnoreNew'
        StartWhenAvailable = $true
        Triggers = if ($Phase -eq 'rehearsal') { 'none' } elseif ($Role -eq 'browser') { '07:40 daily; user logon' }
                   else { '08:12 through 11:57 every 15 minutes; user logon' }
    } | ConvertTo-Json -Compress
} catch {
    $safe = if ($_.Exception.Message -cmatch '^[a-z_]{1,80}$') { $_.Exception.Message } else { 'windows_scheduler_error' }
    [Console]::Error.WriteLine($safe)
    exit 1
}
