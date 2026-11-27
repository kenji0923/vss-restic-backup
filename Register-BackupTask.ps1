#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[\p{L}\p{N}][\p{L}\p{N} ._-]{0,127}$')]
    [string]$TaskName,

    [Parameter(Mandatory)]
    [string]$Config,

    [Parameter(Mandatory)]
    [string]$PythonPath,

    [Parameter(Mandatory)]
    [ValidateNotNullOrEmpty()]
    [ValidatePattern('^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string[]]$DailyAt,

    [switch]$RunOnlyWhenLoggedOn
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Resolve-LocalFile {
    param([string]$Path)

    $item = Get-Item -LiteralPath $Path -Force
    if ($item -isnot [System.IO.FileInfo] -or $item.FullName -notmatch '^[A-Za-z]:\\') {
        throw "Expected a file on a Windows drive: $Path"
    }
    if ($item.FullName.Contains('%')) {
        throw "Task Scheduler expands environment variables in paths. Use a path without percent signs: $Path"
    }
    return $item.FullName
}

$runner = Resolve-LocalFile (Join-Path $PSScriptRoot 'backup.py')
$profilePath = Resolve-LocalFile $Config
$python = Resolve-LocalFile $PythonPath
if ([System.IO.Path]::GetExtension($python) -ine '.exe') {
    throw 'PythonPath must point to the Python executable (.exe).'
}

$taskPath = '\'
if (Get-ScheduledTask -TaskPath $taskPath -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw "Task already exists: $taskPath$TaskName"
}
$times = @($DailyAt | Sort-Object -Unique)
$schedule = $times -join ', '
if (-not $PSCmdlet.ShouldProcess("$taskPath$TaskName", "Register daily backup task at $schedule")) {
    return
}

$triggers = @(foreach ($clockTime in $times) {
    $time = [DateTime]::ParseExact($clockTime, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
    New-ScheduledTaskTrigger -Daily -At $time
})
$arguments = '"{0}" --config "{1}"' -f $runner, $profilePath
$workingDirectory = [System.IO.Path]::GetDirectoryName($runner)
$options = @{
    TaskName = $TaskName
    TaskPath = $taskPath
    Action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $workingDirectory
    Trigger = $triggers
    Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable
    Description = 'Runs a restic backup using the specified backup profile.'
}

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if ($RunOnlyWhenLoggedOn) {
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
    Register-ScheduledTask @options -Principal $principal
} else {
    $credential = Get-Credential -UserName $user -Message 'Enter the Windows password for the account that runs the backup.'
    if ($null -eq $credential -or $credential.UserName -ine $user -or $credential.Password.Length -eq 0) {
        throw "Provide a password for the current Windows account ($user)."
    }
    Register-ScheduledTask @options -User $user -Password ($credential.GetNetworkCredential().Password) -RunLevel Highest
}
