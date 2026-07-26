[CmdletBinding()]
param(
    [string]$PythonExe = "",
    [string]$HealthUrl = "http://127.0.0.1:5050/api/autotune/status",
    [ValidateRange(5, 3600)]
    [int]$RestartDelaySeconds = 60,
    [ValidateRange(5, 3600)]
    [int]$HealthPollSeconds = 30
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($null -eq $pythonCommand) {
        throw "python.exe was not found. Pass -PythonExe with the interpreter path."
    }
    $PythonExe = $pythonCommand.Source
}

if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python interpreter does not exist: $PythonExe"
}

# Keep the task process alive as the controller watchdog. If a manually launched
# controller already owns the endpoint, wait without duplicating it and take over
# only if that controller later disappears. Running Python synchronously makes an
# unexpected child exit visible immediately without polling or PID guessing.
while ($true) {
    $controllerHealthy = $false
    try {
        $health = Invoke-RestMethod -Uri $HealthUrl -Method Get -TimeoutSec 3
        $controllerHealthy = (
            $null -ne $health -and
            $null -ne $health.PSObject.Properties["active"]
        )
    }
    catch {
        $controllerHealthy = $false
    }

    if ($controllerHealthy) {
        Start-Sleep -Seconds $HealthPollSeconds
        continue
    }

    $pythonExitCode = $null
    Push-Location -LiteralPath $repoRoot
    try {
        Write-Output "Starting Bitaxe headless controller with $PythonExe."
        & $PythonExe "main.py" "headless"
        $pythonExitCode = $LASTEXITCODE
    }
    catch {
        Write-Warning "Bitaxe headless controller launch failed: $_"
    }
    finally {
        Pop-Location
    }

    Write-Warning (
        "Bitaxe headless controller exited unexpectedly " +
        "(code: $pythonExitCode). Retrying in $RestartDelaySeconds seconds."
    )
    Start-Sleep -Seconds $RestartDelaySeconds
}
