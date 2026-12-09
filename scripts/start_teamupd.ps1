<#
.SYNOPSIS
    Start Team Up v0.3.0 local-first daemon (teamupd) on D:\TeamUpData with zero UAC / zero Windows Services.
#>
param(
    [string]$DataDir = 'D:\Teamup\data',
    [int]$Port = 8766,
    [switch]$OpenBrowser
)
$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = "$RepoRoot\src;$RepoRoot"
$env:TEAMUP_DATA_ROOT = $DataDir

if (-not (Test-Path -LiteralPath $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}
$logDir = Join-Path $DataDir 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

# Check if already listening
$listening = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    $ownerPid = $listening[0].OwningProcess
    $ownerProc = Get-CimInstance Win32_Process -Filter "ProcessId=$ownerPid" -ErrorAction SilentlyContinue
    if ($ownerProc -and ($ownerProc.CommandLine -like '*teamupd*')) {
        Write-Host "teamupd already listening on http://127.0.0.1:$Port (PID $ownerPid)"
        if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
        exit 0
    }
    throw "Port 127.0.0.1:$Port is already in use by non-teamupd PID $ownerPid ($($ownerProc.Name)). Stop it or choose another -Port."
}

$py = (Get-Command python -ErrorAction Stop).Source
$outLog = Join-Path $logDir 'teamupd.stdout.log'
$errLog = Join-Path $logDir 'teamupd.stderr.log'
$quotedData = '"' + ($DataDir -replace '"', '\"') + '"'
$proc = Start-Process -FilePath $py `
    -ArgumentList @('-B', '-m', 'teamupd', '--data-dir', $quotedData, '--port', "$Port") `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $outLog `
    -RedirectStandardError $errLog `
    -PassThru

for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 250
    $ready = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($ready) {
        Write-Host "teamupd v0.3.0 started (PID $($proc.Id)) -> http://127.0.0.1:$Port (data=$DataDir)"
        if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
        exit 0
    }
    if ($proc.HasExited) {
        $err = if (Test-Path $errLog) { Get-Content $errLog -Raw } else { '' }
        throw "teamupd exited immediately (code $($proc.ExitCode)): $err"
    }
}
throw "Timed out waiting for teamupd on 127.0.0.1:$Port"
