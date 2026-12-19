<#
.SYNOPSIS
    Registers launcher.py as a Windows service (AshwaX) via NSSM.

.DESCRIPTION
    One-time setup. Must be run as Administrator (service registration
    requires elevation). Installs NSSM via Chocolatey if not already
    present, then wraps "python launcher.py" as a Windows service that
    starts automatically (delayed, on boot) with no auto-restart-on-crash
    - if the stack goes down after starting, it stays down until a human
    restarts it, rather than looping unattended.

    Restart is then just:
        nssm restart AshwaX

    launcher.py itself is unchanged: NSSM's stop sequence sends Ctrl+C,
    which launcher.py already catches (KeyboardInterrupt) to gracefully
    stop its children, and launcher.py's own _kill_stale_processes()
    already sweeps any leftover python.exe on every start.

.NOTES
    Run this script once. Re-running is safe (nssm install/set calls are
    idempotent for an existing service of the same name).
#>

#Requires -RunAsAdministrator

param(
    # Full path to the python.exe the service should run. Default: the python found on PATH.
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"

$ServiceName = "AshwaX"
$ProjectRoot = (Resolve-Path "$PSScriptRoot\..").Path
$LauncherArg = "launcher.py"
$LogDir      = Join-Path $ProjectRoot "logs"

if (-not $PythonExe) {
    # Use the python on PATH, but not the Microsoft Store stub (WindowsApps), which cannot run a service.
    $found = Get-Command python -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -and $_.Source -notlike "*\WindowsApps\*" } |
        Select-Object -First 1
    if ($found) { $PythonExe = $found.Source }
    elseif (Test-Path "C:\Python313\python.exe") { $PythonExe = "C:\Python313\python.exe" }
}
if (-not $PythonExe -or -not (Test-Path $PythonExe)) {
    throw "Python not found. Run:  .\ops\service_setup.ps1 -PythonExe `"C:\Program Files\Python313\python.exe`"  (use your own path; find it with: python -c `"import sys; print(sys.executable)`")."
}
Write-Host "Using Python: $PythonExe"

# The service runs as LocalSystem, which cannot see packages installed in a user's own folder.
# -s makes Python ignore that folder, which is how the service sees things.
# Windows PowerShell 5.1 turns a native command's stderr into a terminating error under "Stop", so relax it here.
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $PythonExe -s -c "import asyncpg, pandas, fastapi, dotenv, httpx" 2>&1 | Out-Null
$importsOk = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = $prevEap
if (-not $importsOk) {
    Write-Warning ("The service's Python cannot import the required packages when user-installed packages are ignored. " +
        "Install them machine-wide from this Administrator shell, then re-run:`n" +
        "  & `"$PythonExe`" -m pip install -r `"$ProjectRoot\requirements.txt`"`n" +
        "If pip says 'already satisfied' but this warning stays, force a machine-wide copy of the package named in the error:`n" +
        "  & `"$PythonExe`" -m pip install --ignore-installed --no-deps <package>`n" +
        "Or run the service under your own Windows account instead (services.msc > AshwaX > Log On). See INSTALL.md section 11.")
}

if (-not (Get-Command nssm -ErrorAction SilentlyContinue)) {
    if (Get-Command choco -ErrorAction SilentlyContinue) {
        Write-Host "Installing NSSM via Chocolatey..."
        choco install nssm -y
    } else {
        throw ("NSSM is not installed and Chocolatey is not available. Either install Chocolatey (https://chocolatey.org/install) " +
            "or download nssm.exe from https://nssm.cc and copy the 64-bit nssm.exe into C:\Windows\System32, " +
            "open a NEW Administrator PowerShell, then run this script again.")
    }
    if (-not (Get-Command nssm -ErrorAction SilentlyContinue)) {
        throw "NSSM was installed but is not on PATH in this window. Open a NEW Administrator PowerShell and run this script again."
    }
}

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir | Out-Null
}

$existingService = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($existingService) {
    Write-Host "Service '$ServiceName' already exists (status: $($existingService.Status)) - updating config only."
} else {
    Write-Host "Installing service '$ServiceName'..."
    nssm install $ServiceName $PythonExe $LauncherArg
}

nssm set $ServiceName AppDirectory $ProjectRoot
nssm set $ServiceName AppStdout (Join-Path $LogDir "service_stdout.log")
nssm set $ServiceName AppStderr (Join-Path $LogDir "service_stderr.log")
nssm set $ServiceName AppRotateFiles 1
nssm set $ServiceName AppRotateOnline 1
nssm set $ServiceName AppRotateBytes 10485760

# Automatic (delayed) start - the service comes up on every boot, after
# other services/network are up, without needing a human to start it.
nssm set $ServiceName Start SERVICE_AUTO_START
nssm set $ServiceName DelayedAutostart 1

# No auto-restart loop on crash/exit - if the stack goes down, it stays
# down until a human looks at the logs and restarts it. Auto-restarting a
# trading engine that just crashed for an unknown reason is not a safe
# default.
nssm set $ServiceName AppExit Default Exit

Write-Host ""
Write-Host "Done. Service '$ServiceName' is registered (auto-start at boot, no auto-restart-on-crash)."
Write-Host "  Start:   nssm start $ServiceName"
Write-Host "  Stop:    nssm stop $ServiceName"
Write-Host "  Restart: nssm restart $ServiceName"
Write-Host "  Status:  nssm status $ServiceName"
Write-Host "  Logs:    $LogDir\service_stdout.log / service_stderr.log (plus the existing logs\*.log per-component files)"
