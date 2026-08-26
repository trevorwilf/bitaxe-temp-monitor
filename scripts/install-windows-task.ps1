[CmdletBinding()]
param(
    [string]$TaskName = "Bitaxe Temp Monitor Headless",
    [string]$PythonExe = "",
    [ValidateRange(1, 60)]
    [int]$RecoveryPollMinutes = 1,
    [switch]$RunAtStartupAsSystem,
    [switch]$DoNotStart
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$launcher = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "run-headless.ps1")).Path

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($null -eq $pythonCommand) {
        throw "python.exe was not found. Pass -PythonExe with the interpreter path."
    }
    $PythonExe = $pythonCommand.Source
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path

$powerShellExe = (Get-Command powershell.exe -ErrorAction Stop).Source
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$actionArguments = (
    '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass ' +
    '-File "' + $launcher + '" -PythonExe "' + $PythonExe + '"'
)

$action = New-ScheduledTaskAction `
    -Execute $powerShellExe `
    -Argument $actionArguments `
    -WorkingDirectory $repoRoot
# RestartOnFailure is not invoked when Windows classifies a termination as an
# operator stop (for example STATUS_CONTROL_C_EXIT). This indefinite trigger is
# the outermost watchdog. IgnoreNew makes every tick a no-op while the long-lived
# launcher task is healthy.
$recoveryTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes($RecoveryPollMinutes) `
    -RepetitionInterval (New-TimeSpan -Minutes $RecoveryPollMinutes)
if ($RunAtStartupAsSystem) {
    $startupTrigger = New-ScheduledTaskTrigger -AtStartup
    $triggers = @($startupTrigger, $recoveryTrigger)
    $principal = New-ScheduledTaskPrincipal `
        -UserId "SYSTEM" `
        -LogonType ServiceAccount `
        -RunLevel Highest
    $launchDescription = (
        "at Windows startup under the local SYSTEM service account, without " +
        "requiring an interactive sign-in"
    )
}
else {
    $logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $triggers = @($logonTrigger, $recoveryTrigger)
    $principal = New-ScheduledTaskPrincipal `
        -UserId $identity `
        -LogonType Interactive `
        -RunLevel Limited
    $launchDescription = "at logon for $identity"
}
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$task = New-ScheduledTask `
    -Action $action `
    -Trigger $triggers `
    -Principal $principal `
    -Settings $settings `
    -Description (
        "Runs the Bitaxe headless controller $launchDescription, restarts it after " +
        "unexpected exits, and recovers an externally stopped watchdog. " +
        "Miner autostart remains controlled by config.json."
    )

Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force | Out-Null

if (-not $DoNotStart) {
    Start-ScheduledTask -TaskName $TaskName
}

Write-Output "Installed scheduled task '$TaskName' for $identity."
Write-Output "Controller: $repoRoot"
Write-Output "Python: $PythonExe"
if ($RunAtStartupAsSystem) {
    Write-Output "Launch mode: Windows startup as SYSTEM (no interactive sign-in required)."
}
else {
    Write-Output "Launch mode: user logon for $identity."
}
if ($DoNotStart) {
    Write-Output "The task is installed but was not started."
}
else {
    Write-Output "The task was started."
}
