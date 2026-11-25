# R10 portable verification entry point (Windows PowerShell 5.1+)
#
# Uses only relative paths inside the delivery bundle. It first checks every shipped
# file against BUNDLE-MANIFEST.json, then either extracts the candidate ZIP or reuses
# an already extracted implementation/ directory, lays out docs/CANDIDATE.sha256 and
# the two dist ZIPs, and runs: preflight -> legacy-log relative recheck -> all required
# commands (fresh evidence) -> final gate. Any non-zero step fails the whole run.
# Runner/interpreter identity, full argv, cwd, candidate actual bytes, exit codes,
# timeouts and log digests are recorded in verify-r10/<stamp>/result.json.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\Verify-R10.ps1
#
# Options:
#   -Python <path>        interpreter to use (default: python from PATH)
#   -RebindAllowlist      rebuild allowlist after manual runner review (recorded in result)
[cmdletBinding()]
param(
    [string]$Python = "",
    [switch]$RebindAllowlist
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Windows PowerShell 5.1 can inherit a PowerShell 7 PSModulePath from the caller and
# then fail to discover its built-in modules (Get-FileHash/ConvertTo-Json/...). Pin the
# 5.1 system module path before any cmdlet is used; newer PowerShell keeps its own path.
if ($PSVersionTable.PSVersion.Major -lt 6) {
    $env:PSModulePath = $env:SystemRoot + "\system32\WindowsPowerShell\v1.0\Modules"
}

$Bundle = $PSScriptRoot
if (-not $Bundle) { $Bundle = Split-Path -Parent $MyInvocation.MyCommand.Path }
$Bundle = (Resolve-Path -LiteralPath $Bundle).Path
$Stamp = (Get-Date).ToString("yyyyMMdd-HHmmss")
$StepRel = "verify-r10/$Stamp"
$StepDir = Join-Path $Bundle ($StepRel -replace '/', '\')
New-Item -ItemType Directory -Force -Path $StepDir | Out-Null
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$script:PythonPath = ""
$script:PythonSha = ""
$script:PythonVersion = ""
$script:PythonImplementation = ""
$script:Steps = New-Object System.Collections.ArrayList
$script:Result = $null

function Get-Sha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToUpperInvariant()
}

function New-Backslashes([int]$Count) {
    if ($Count -le 0) { return "" }
    $parts = @()
    for ($i = 0; $i -lt $Count; $i++) { $parts += '\' }
    return ($parts -join '')
}

function Quote-Argument([string]$Argument) {
    if ([string]::IsNullOrEmpty($Argument)) { return '""' }
    if ($Argument -notmatch '[\s"]') { return $Argument }
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $slashes = 0
    foreach ($character in $Argument.ToCharArray()) {
        if ($character -eq [char]'\') { $slashes++; continue }
        if ($character -eq [char]'"') {
            [void]$builder.Append((New-Backslashes ($slashes * 2 + 1)))
            [void]$builder.Append('"')
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) {
            [void]$builder.Append((New-Backslashes $slashes))
            $slashes = 0
        }
        [void]$builder.Append($character)
    }
    if ($slashes -gt 0) { [void]$builder.Append((New-Backslashes ($slashes * 2))) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Get-CleanEnvironment {
    $allowed = @('PATH', 'SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP',
                 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'PATHEXT', 'COMSPEC',
                 'HOMEDRIVE', 'HOMEPATH', 'NUMBER_OF_PROCESSORS',
                 'PROCESSOR_ARCHITECTURE', 'OS')
    $table = @{}
    foreach ($key in $allowed) {
        $value = [Environment]::GetEnvironmentVariable($key, 'Process')
        if ($value) { $table[$key] = $value }
    }
    $table['PYTHONPATH'] = 'src'
    $table['PYTHONIOENCODING'] = 'utf-8'
    $table['PYTHONUTF8'] = '1'
    $table['PYTHONWARNINGS'] = 'ignore::ResourceWarning'
    return $table
}

function Get-FilteredVariableCount {
    $allowed = @('PATH', 'SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP',
                 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'PATHEXT', 'COMSPEC',
                 'HOMEDRIVE', 'HOMEPATH', 'NUMBER_OF_PROCESSORS',
                 'PROCESSOR_ARCHITECTURE', 'OS', 'PYTHONPATH', 'PYTHONIOENCODING',
                 'PYTHONUTF8', 'PYTHONWARNINGS')
    $count = 0
    foreach ($key in [Environment]::GetEnvironmentVariables('Process').Keys) {
        if ($allowed -notcontains $key) { $count++ }
    }
    return $count
}

$script:CleanEnv = Get-CleanEnvironment
$script:FilteredCount = Get-FilteredVariableCount

function Invoke-Step {
    param(
        [string]$Name,
        [string]$WorkDirRelative,
        [string[]]$Arguments,
        [int]$TimeoutSeconds = 600
    )
    $workDir = Join-Path $Bundle ($WorkDirRelative -replace '/', '\')
    $logRel = "$StepRel/$Name.log"
    $logAbs = Join-Path $Bundle ($logRel -replace '/', '\')
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $script:PythonPath
    $quoted = @()
    foreach ($argument in $Arguments) { $quoted += (Quote-Argument $argument) }
    $psi.Arguments = ($quoted -join ' ')
    $psi.WorkingDirectory = $workDir
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)
    try { $psi.EnvironmentVariables.Clear() } catch { }
    foreach ($key in $script:CleanEnv.Keys) {
        $envName = [string]$key
        $psi.EnvironmentVariables[$envName] = [string]$script:CleanEnv[$key]
    }
    $startedAt = (Get-Date).ToUniversalTime().ToString("o")
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $psi
    [void]$process.Start()
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $timedOut = $false
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        $timedOut = $true
        try { $process.Kill() } catch { }
        [void]$process.WaitForExit(10000)
    }
    $stdout = [string]$stdoutTask.Result
    $stderr = [string]$stderrTask.Result
    $exitCode = $process.ExitCode
    $watch.Stop()
    $finishedAt = (Get-Date).ToUniversalTime().ToString("o")
    $logText = $stdout
    if ($stderr) { $logText = $logText + "`n[stderr]`n" + $stderr }
    [System.IO.File]::WriteAllText($logAbs, $logText, $Utf8NoBom)
    $portableArgv = @("python") + $Arguments
    $record = @{
        name = $Name
        argv = $portableArgv
        cwd = $WorkDirRelative
        exit = $exitCode
        timedOut = $timedOut
        timeoutSeconds = $TimeoutSeconds
        startedAt = $startedAt
        finishedAt = $finishedAt
        durationMs = [int]$watch.ElapsedMilliseconds
        log = $logRel
        logSha256 = (Get-Sha256 $logAbs)
        ok = (($exitCode -eq 0) -and (-not $timedOut))
    }
    [void]$script:Steps.Add($record)
    if (-not $record.ok) {
        $tail = $stdout
        if ($tail.Length -gt 2000) { $tail = $tail.Substring($tail.Length - 2000) }
        $record['stdoutTail'] = $tail
        if ($stderr.Length -gt 1000) { $stderr = $stderr.Substring($stderr.Length - 1000) }
        $record['stderrTail'] = $stderr
    }
    return @{ record = $record; stdout = $stdout; stderr = $stderr }
}

function Save-Result([bool]$Ok, [string]$ErrorText) {
    $resultPath = (Join-Path $Bundle ($StepRel -replace '/', '\')) + "\result.json"
    if ($null -eq $script:Result) { $script:Result = @{} }
    $script:Result['format'] = 1
    $script:Result['ok'] = $Ok
    $script:Result['error'] = $ErrorText
    $script:Result['finishedAt'] = (Get-Date).ToUniversalTime().ToString("o")
    $script:Result['steps'] = @($script:Steps)
    $script:Result['result'] = "$StepRel/result.json"
    [System.IO.File]::WriteAllText($resultPath,
        (ConvertTo-Json -InputObject $script:Result -Depth 10), $Utf8NoBom)
    Write-Output "RESULT $StepRel/result.json ok=$Ok"
    if ($ErrorText) { Write-Output "FAILED $ErrorText" }
}

function Stop-Failed([string]$ErrorText) {
    Save-Result $false $ErrorText
    exit 1
}

try {
    $startedAt = (Get-Date).ToUniversalTime().ToString("o")
    $script:Result = @{ startedAt = $startedAt }

    # --- 0. locate interpreter and capture its identity ---
    if (-not $Python) {
        $command = Get-Command python -ErrorAction SilentlyContinue
        if ($null -eq $command) { throw "python not found in PATH; pass -Python <path>" }
        $Python = [string]$command.Source
    }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "python interpreter missing: $Python"
    }
    $script:PythonPath = (Resolve-Path -LiteralPath $Python).Path
    $script:PythonSha = Get-Sha256 $script:PythonPath

    # --- 1. bundle integrity self-check against BUNDLE-MANIFEST.json ---
    $manifestPath = Join-Path $Bundle "BUNDLE-MANIFEST.json"
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        Stop-Failed "BUNDLE-MANIFEST.json missing"
    }
    $manifestText = [System.IO.File]::ReadAllText($manifestPath, [System.Text.Encoding]::UTF8)
    $manifest = ConvertFrom-Json -InputObject $manifestText
    $integrityProblems = @()
    foreach ($entry in @($manifest.files)) {
        $rel = [string]$entry.path
        $abs = Join-Path $Bundle ($rel -replace '/', '\')
        if (-not (Test-Path -LiteralPath $abs -PathType Leaf)) {
            $integrityProblems += "missing $rel"
            continue
        }
        if ((Get-Sha256 $abs) -ne [string]$entry.sha256) { $integrityProblems += "sha256 mismatch $rel" }
    }
    $entryPath = Join-Path $Bundle ([string]$manifest.verifyEntry.path)
    if (-not (Test-Path -LiteralPath $entryPath -PathType Leaf)) {
        $integrityProblems += "verify entry missing"
    } elseif ((Get-Sha256 $entryPath) -ne [string]$manifest.verifyEntry.sha256) {
        $integrityProblems += "verify entry sha256 mismatch"
    }
    if ($integrityProblems.Count -gt 0) {
        Stop-Failed ("bundle integrity failed: " + (($integrityProblems | Select-Object -First 8) -join "; "))
    }
    $manifestSha = Get-Sha256 $manifestPath
    $script:Result['bundle'] = @{
        manifestSha256 = $manifestSha
        candidateSha = [string]$manifest.candidateSha
        candidateContentSha256 = [string]$manifest.candidateContentSha256
        windowsZipSha = [string]$manifest.windowsZip.sha256
        claimZipSha = [string]$manifest.claimZip.sha256
        designFiles = [int]$manifest.design.files
        legacyLogs = $(if ($null -ne $manifest.legacy) { [int]$manifest.legacy.logs } else { 0 })
    }

    # --- 2. candidate directory: extract ZIP or reuse an existing extraction ---
    $candidateRel = "implementation"
    $candidateDir = Join-Path $Bundle "implementation"
    $extracted = $false
    if (Test-Path -LiteralPath $candidateDir -PathType Leaf) {
        Stop-Failed "implementation path is a file"
    }
    $needsExtract = $true
    if (Test-Path -LiteralPath $candidateDir -PathType Container) {
        $childCount = @(Get-ChildItem -LiteralPath $candidateDir -Force).Count
        if ($childCount -gt 0) { $needsExtract = $false }
    }
    $windowsZip = Join-Path $Bundle (([string]$manifest.windowsZip.path) -replace '/', '\')
    if (-not (Test-Path -LiteralPath $windowsZip -PathType Leaf)) {
        Stop-Failed "candidate zip missing: $($manifest.windowsZip.path)"
    }
    if ($needsExtract) {
        New-Item -ItemType Directory -Force -Path $candidateDir | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($windowsZip, $candidateDir)
        $extracted = $true
    }
    $candidateManifest = Join-Path $candidateDir "docs\CANDIDATE.sha256"
    $assetManifest = Join-Path $Bundle (([string]$manifest.candidateManifest) -replace '/', '\')
    if (-not (Test-Path -LiteralPath $assetManifest -PathType Leaf)) {
        Stop-Failed "external candidate manifest missing: $($manifest.candidateManifest)"
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $candidateDir "docs") | Out-Null
    Copy-Item -LiteralPath $assetManifest -Destination $candidateManifest -Force
    $distDir = Join-Path $candidateDir "dist"
    New-Item -ItemType Directory -Force -Path $distDir | Out-Null
    $claimZip = Join-Path $Bundle (([string]$manifest.claimZip.path) -replace '/', '\')
    if (-not (Test-Path -LiteralPath $claimZip -PathType Leaf)) {
        Stop-Failed "claim zip missing: $($manifest.claimZip.path)"
    }
    Copy-Item -LiteralPath $claimZip -Destination (Join-Path $distDir "trisession-claim-0.2.0.zip") -Force
    Copy-Item -LiteralPath $windowsZip -Destination (Join-Path $distDir (Split-Path -Leaf $windowsZip)) -Force
    $designDir = Join-Path $Bundle (([string]$manifest.design.source) -replace '/', '\')
    if (-not (Test-Path -LiteralPath $designDir -PathType Container)) {
        Stop-Failed "design input missing: $($manifest.design.source)"
    }
    $legacyDir = Join-Path $Bundle "legacy"
    $legacyPresent = (Test-Path -LiteralPath (Join-Path $legacyDir "ARCHIVE-MANIFEST.json") -PathType Leaf)
    if ($null -ne $manifest.legacy -and -not $legacyPresent) {
        Stop-Failed "legacy archive missing: legacy/ARCHIVE-MANIFEST.json"
    }
    $script:Result['layout'] = @{
        candidate = $candidateRel
        extracted = $extracted
        candidateManifest = "docs/CANDIDATE.sha256"
        design = [string]$manifest.design.source
        legacy = $(if ($legacyPresent) { "../legacy" } else { "" })
    }

    # --- 3. interpreter identity inside the controlled environment ---
    $identityCode = "import json,platform,sys;print(json.dumps({'version':sys.version,'implementation':platform.python_implementation()}))"
    $identity = Invoke-Step -Name "identity" -WorkDirRelative $candidateRel `
        -Arguments @("-c", $identityCode) -TimeoutSeconds 120
    if (-not $identity.record.ok) { Stop-Failed "interpreter identity check failed" }
    try {
        $identityJson = ConvertFrom-Json -InputObject $identity.stdout.Trim()
    } catch {
        Stop-Failed "interpreter identity output unreadable"
    }
    $script:PythonVersion = [string]$identityJson.version
    $script:PythonImplementation = [string]$identityJson.implementation
    $script:Result['python'] = @{
        argv0 = "python"
        sha256 = $script:PythonSha
        version = $script:PythonVersion
        implementation = $script:PythonImplementation
    }
    $runnerFile = Join-Path $candidateDir "scripts\control_runner.py"
    if (Test-Path -LiteralPath $runnerFile -PathType Leaf) {
        $script:Result['runner'] = @{ path = "scripts/control_runner.py"; sha256 = (Get-Sha256 $runnerFile) }
    }

    # --- 4. candidate actual-byte digest before the run ---
    $digestCode = "import sys;sys.path.insert(0,'scripts');import verify_release;from pathlib import Path;print(verify_release.candidate_content_digest(Path('.'))[0])"
    $digestBefore = Invoke-Step -Name "digest-before" -WorkDirRelative $candidateRel `
        -Arguments @("-c", $digestCode) -TimeoutSeconds 300
    if (-not $digestBefore.record.ok) { Stop-Failed "candidate digest-before failed" }
    $contentShaBefore = $digestBefore.stdout.Trim()
    $manifestShaBefore = Get-Sha256 $candidateManifest

    if ($RebindAllowlist) {
        $rebind = Invoke-Step -Name "rebind-allowlist" -WorkDirRelative $candidateRel `
            -Arguments @("scripts/control_runner.py", "--write-allowlist") -TimeoutSeconds 120
        if (-not $rebind.record.ok) { Stop-Failed "allowlist rebind failed" }
        $script:Result['allowlistRebuilt'] = $true
        $manifestShaBefore = Get-Sha256 $candidateManifest
    }

    # --- 5. preflight ---
    $preflight = Invoke-Step -Name "preflight" -WorkDirRelative $candidateRel `
        -Arguments @("scripts/verify_release.py", "--preflight", "--require-design") -TimeoutSeconds 900
    if (-not $preflight.record.ok) {
        Stop-Failed "preflight failed (exit=$($preflight.record.exit))"
    }
    try {
        $preflightJson = ConvertFrom-Json -InputObject $preflight.stdout
        if ($preflightJson.ok -ne $true) { Stop-Failed "preflight reported ok=false" }
    } catch {
        Stop-Failed "preflight output unreadable"
    }

    # --- 6. legacy 12 logs relative-path recheck ---
    if ($legacyPresent) {
        $legacyStep = Invoke-Step -Name "legacy" -WorkDirRelative $candidateRel `
            -Arguments @("scripts/verify_release.py", "--legacy", "../legacy") -TimeoutSeconds 300
        if (-not $legacyStep.record.ok) { Stop-Failed "legacy recheck failed" }
        try {
            $legacyJson = ConvertFrom-Json -InputObject $legacyStep.stdout
            if ($legacyJson.ok -ne $true) { Stop-Failed "legacy recheck reported ok=false" }
            $script:Result['legacy'] = $legacyJson.legacy
        } catch {
            Stop-Failed "legacy output unreadable"
        }
    }

    # --- 7. all required commands with fresh evidence (contains controlled final gate) ---
    $retest = Invoke-Step -Name "retest" -WorkDirRelative $candidateRel `
        -Arguments @("scripts/retest_evidence.py", "--root", ".", "--relative", "--require-design") `
        -TimeoutSeconds 7200
    if (-not $retest.record.ok) {
        Stop-Failed "required commands failed (exit=$($retest.record.exit))"
    }
    $retestSummary = $null
    foreach ($line in ($retest.stdout -split "`n")) {
        if ($line.Trim().StartsWith("{")) {
            try { $retestSummary = ConvertFrom-Json -InputObject $line.Trim() } catch { }
        }
    }
    if ($null -eq $retestSummary -or $retestSummary.ok -ne $true) {
        Stop-Failed "retest evidence summary not ok"
    }
    $evidenceRel = [string]$retestSummary.evidence
    if (-not $evidenceRel) { Stop-Failed "retest evidence path missing" }
    $evidenceAbs = Join-Path $candidateDir ($evidenceRel -replace '/', '\')
    if (-not (Test-Path -LiteralPath $evidenceAbs -PathType Leaf)) {
        Stop-Failed "evidence missing after retest: $evidenceRel"
    }

    # --- 8. final gate in a clean subprocess ---
    $final = Invoke-Step -Name "final" -WorkDirRelative $candidateRel `
        -Arguments @("scripts/verify_release.py", "--final", "--root", ".", "--evidence", $evidenceRel,
                     "--portable", "--require-design") -TimeoutSeconds 900
    if (-not $final.record.ok) { Stop-Failed "final gate failed (exit=$($final.record.exit))" }
    $finalJson = $null
    try { $finalJson = ConvertFrom-Json -InputObject $final.stdout } catch { }
    if ($null -eq $finalJson -or $finalJson.ok -ne $true) {
        Stop-Failed "final gate reported ok=false"
    }

    # --- 9. candidate digest after the run, record everything ---
    $manifestShaAfter = Get-Sha256 $candidateManifest
    $digestAfter = Invoke-Step -Name "digest-after" -WorkDirRelative $candidateRel `
        -Arguments @("-c", $digestCode) -TimeoutSeconds 300
    if (-not $digestAfter.record.ok) { Stop-Failed "candidate digest-after failed" }
    $contentShaAfter = $digestAfter.stdout.Trim()
    if ($manifestShaBefore -ne $manifestShaAfter) {
        Stop-Failed "candidate manifest changed during verification"
    }
    if ($contentShaBefore -ne $contentShaAfter) {
        Stop-Failed "candidate bytes changed during verification"
    }
    if ($manifestShaBefore -ne [string]$manifest.candidateSha) {
        Stop-Failed "candidate manifest does not match bundle manifest"
    }
    if ($contentShaBefore -ne [string]$manifest.candidateContentSha256) {
        Stop-Failed "candidate content digest does not match bundle manifest"
    }
    $evidenceSha = Get-Sha256 $evidenceAbs
    $script:Result['candidate'] = @{
        manifestSha256Before = $manifestShaBefore
        manifestSha256After = $manifestShaAfter
        contentSha256Before = $contentShaBefore
        contentSha256After = $contentShaAfter
    }
    $script:Result['evidence'] = @{
        path = "implementation/$evidenceRel"
        sha256 = $evidenceSha
        ok = $true
        commands = [int]$retestSummary.commands
    }
    $script:Result['gate'] = @{ warnings = @() }
    if ($null -ne $finalJson.warnings) { $script:Result['gate']['warnings'] = @($finalJson.warnings) }
    $script:Result['environment'] = @{
        policy = "allowlist"
        allowedKeys = @('PATH', 'SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP',
                        'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'PATHEXT', 'COMSPEC',
                        'HOMEDRIVE', 'HOMEPATH', 'NUMBER_OF_PROCESSORS',
                        'PROCESSOR_ARCHITECTURE', 'OS', 'PYTHONPATH',
                        'PYTHONIOENCODING', 'PYTHONUTF8', 'PYTHONWARNINGS')
        python = @{
            PYTHONPATH = "src"
            PYTHONIOENCODING = "utf-8"
            PYTHONUTF8 = "1"
            PYTHONWARNINGS = "ignore::ResourceWarning"
        }
        filteredCallerVariableCount = $script:FilteredCount
    }
    $script:Result['ok'] = $true
    Save-Result $true ""
    Write-Output "PASS R10 portable verification; evidence=$evidenceRel"
    exit 0
} catch {
    Stop-Failed ("unhandled: " + $_.Exception.Message)
}
