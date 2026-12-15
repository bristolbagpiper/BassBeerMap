# Exercise the exact attestation function with disposable process and COM fixtures.
param([string]$Source = (Join-Path (Split-Path $PSScriptRoot -Parent) 'windows_maps_task.ps1'))
$ErrorActionPreference = 'Stop'
$parseErrors = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile($Source, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw 'Invalid scheduler source' }
$function = $tree.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-Instance'
}, $true)
. ([scriptblock]::Create($function.Extent.Text))

$Role = 'browser'
$taskName = 'BassBeerMap Maps Browser'
$taskPath = '\' + $taskName
$actionId = 'BassBeerMap-browser'
$exe = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$python = 'C:\User\Browser Runtime\Scripts\python.exe'
$runArguments = '-File "C:\Local\Maps\windows_maps_task.ps1" -Operation Run'
$expectedSid = 'S-1-5-21-1-2-3-1000'
$config = @{browser = @{python = $python}; app = @{python = $python}}
$commandLine = '"' + $exe + '" ' + $runArguments
$native = [Guid]::NewGuid()
$epoch = [datetime]'2026-12-12T07:40:00Z'

function New-Process($id, $parent, $name, $path, $created) {
    [pscustomobject]@{ProcessId=$id; ParentProcessId=$parent; Name=$name; ExecutablePath=$path
                      CreationDate=$epoch.AddSeconds($created); CommandLine=$commandLine}
}
$processes = @{}
$processes[$PID] = New-Process $PID 104 'powershell.exe' $exe 5
$processes[104] = New-Process 104 103 'python.exe' 'C:\Python\python.exe' 4
$processes[103] = New-Process 103 102 'python.exe' $python 3
$processes[102] = New-Process 102 101 'powershell.exe' $exe 2
$processes[101] = New-Process 101 0 'svchost.exe' 'C:\Windows\System32\svchost.exe' 1
function Assert-Local([bool]$test, [string]$code) { if (!$test) { throw $code } }
function Assert-Task($subject) { Assert-Local ($subject.Path -eq $taskPath) 'unexpected_task' }
function Get-ProcessById($id) { $processes[[int]$id] }
function Get-OlderParent($child) { $processes[[int]$child.ParentProcessId] }
function Invoke-CimMethod($InputObject, $MethodName) { @{ ReturnValue = 0; Sid = $expectedSid } }

$active = [pscustomobject]@{State = 4; Path = $taskPath; CurrentAction = $actionId; EnginePID = 101
                           InstanceGuid = $native.ToString('B')}
$active | Add-Member ScriptMethod Refresh {}
$instances = [pscustomobject]@{Count = 1}
$instances | Add-Member ScriptMethod Item { param($index) $active }
$registered = [pscustomobject]@{Path = $taskPath}
$registered | Add-Member ScriptMethod GetInstances { param($flags) $instances }
$folder = [pscustomobject]@{}
$folder | Add-Member ScriptMethod GetTask { param($path) $registered }
$service = [pscustomobject]@{}
$service | Add-Member ScriptMethod GetFolder { param($path) $folder }
$service | Add-Member ScriptMethod GetRunningTasks { param($flags) $inventory }
function Connect-Scheduler { $service }

function Require-Rejection([string]$ErrorCode) {
    try {
        $null = Get-Instance
        throw 'unbound invocation accepted'
    } catch {
        if ($_.Exception.Message -ne $ErrorCode) { throw }
    }
}

$inventory = @($active)
if ((Get-Instance) -ne $native.ToString('D')) { throw 'Native instance identity was not retained' }
$inventory = @($active, @{EnginePID = 101; InstanceGuid = [Guid]::NewGuid().ToString()})
Require-Rejection 'scheduler_engine_ambiguous'
$inventory = @($active)
$active.EnginePID = 900
Require-Rejection 'running_action_does_not_own_process'
$active.EnginePID = 101
$active.CurrentAction = 'another-action'
Require-Rejection 'running_action_does_not_own_process'
$active.CurrentAction = $actionId
$processes[102].CommandLine = 'powershell.exe -Command manual'
Require-Rejection 'unexpected_task_command_line'
'Native attestation fixtures passed'
