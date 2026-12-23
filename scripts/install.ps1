# Team Up one-line installer for Windows PowerShell 5.1+.
# Usage: irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex
$ErrorActionPreference = 'Stop'

if (-not [string]::IsNullOrWhiteSpace($env:TEAMUP_INSTALL_DIR)) {
    $InstallDir = $env:TEAMUP_INSTALL_DIR
} elseif (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    $InstallDir = Join-Path $env:LOCALAPPDATA 'TeamUp\repo'
} else {
    $InstallDir = Join-Path $HOME 'TeamUp\repo'
}

$RepoUrl = if (-not [string]::IsNullOrWhiteSpace($env:TEAMUP_REPO)) {
    $env:TEAMUP_REPO
} else {
    'https://github.com/tiboman310/team-up.git'
}

if ($InstallDir.StartsWith('-')) {
    throw "Error: TEAMUP_INSTALL_DIR must not start with '-'."
}
if ($RepoUrl.StartsWith('-')) {
    throw "Error: TEAMUP_REPO must not start with '-'."
}
if ($RepoUrl -notmatch '^(https?://|ssh://|git@)') {
    throw 'Error: TEAMUP_REPO must start with https://, http://, ssh://, or git@.'
}

$OpenBrowser = if (-not [string]::IsNullOrWhiteSpace($env:TEAMUP_OPEN_BROWSER)) {
    $env:TEAMUP_OPEN_BROWSER
} else {
    '1'
}

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw 'Error: python >= 3.11 is required but was not found in PATH.'
}
& python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'
if ($LASTEXITCODE -ne 0) {
    $PyVersion = & python -c 'import sys; print(sys.version.split()[0])'
    throw "Error: python >= 3.11 is required (found $PyVersion)."
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw 'Error: git is required but was not found in PATH.'
}

$GitDir = Join-Path $InstallDir '.git'
if (Test-Path -LiteralPath $GitDir) {
    Write-Host "Updating Team Up in $InstallDir ..."
    & git -C $InstallDir pull --ff-only
    if ($LASTEXITCODE -ne 0) {
        throw "git pull --ff-only failed with exit code $LASTEXITCODE"
    }
} elseif ((Test-Path -LiteralPath $InstallDir) -and (Get-ChildItem -LiteralPath $InstallDir -Force | Select-Object -First 1)) {
    throw "Error: $InstallDir exists and is not a Team Up git checkout."
} else {
    Write-Host "Cloning Team Up into $InstallDir ..."
    $ParentDir = Split-Path -Parent $InstallDir
    if ($ParentDir -and -not (Test-Path -LiteralPath $ParentDir)) {
        [System.IO.Directory]::CreateDirectory($ParentDir) | Out-Null
    }
    & git clone --depth 1 -- $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) {
        throw "git clone failed with exit code $LASTEXITCODE"
    }
}

if ($env:TEAMUP_NO_START -eq '1') {
    Write-Host "Team Up installed at $InstallDir (daemon start skipped via TEAMUP_NO_START=1)."
    Write-Host "Start later with: powershell.exe -NoProfile -ExecutionPolicy Bypass -File '$InstallDir\scripts\start_teamupd.ps1' -OpenBrowser"
    return
}

Write-Host "Starting Team Up daemon from $InstallDir ..."
$StartScript = Join-Path $InstallDir 'scripts\start_teamupd.ps1'
$PsArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $StartScript)
if ($OpenBrowser -ne '0') {
    $PsArgs += '-OpenBrowser'
}
& powershell.exe @PsArgs
if ($LASTEXITCODE -ne 0) {
    throw "start_teamupd.ps1 failed with exit code $LASTEXITCODE"
}
Write-Host 'Team Up is running at http://127.0.0.1:8766'
