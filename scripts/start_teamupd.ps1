<#
.SYNOPSIS
    Start Team Up v0.3.0 local-first daemon (teamupd) with optional per-user logon startup.
#>
param(
    [string]$DataDir = '',
    [ValidateRange(1, 65535)]
    [int]$Port = 8766,
    [string]$PythonExe = '',
    [switch]$OpenBrowser,
    [switch]$InstallStartup,
    [switch]$RemoveStartup
)
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($DataDir)) {
    if (-not [string]::IsNullOrWhiteSpace($env:TEAMUP_DATA_ROOT)) {
        $DataDir = $env:TEAMUP_DATA_ROOT
    } elseif (Test-Path -LiteralPath 'D:\Teamup\data') {
        $DataDir = 'D:\Teamup\data'
    } else {
        $DataDir = Join-Path $env:USERPROFILE '.teamup\data'
    }
}
$RepoRoot = Split-Path -Parent $PSScriptRoot
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName = 'TeamUpV030Daemon'

if ($InstallStartup -and $RemoveStartup) {
    throw '-InstallStartup and -RemoveStartup cannot be used together.'
}

function ConvertTo-WindowsQuotedPath {
    param([string]$Value)
    $trailingBackslashes = 0
    for ($i = $Value.Length - 1; $i -ge 0 -and $Value[$i] -eq '\'; $i--) {
        $trailingBackslashes++
    }
    return '"' + $Value + ''.PadLeft($trailingBackslashes, '\') + '"'
}

function ConvertTo-PowerShellSingleQuotedString {
    param([string]$Value)
    return "'" + $Value.Replace("'", "''") + "'"
}

function Test-TeamUpDaemonProcess {
    param([object]$Process)
    $pythonModulePattern = '^\s*(?:"[^"]*python(?:w)?\.exe"|[^\s]*python(?:w)?\.exe)(?:\s+-[A-Za-z])*\s+-m\s+"?teamupd"?(?:\s|$)'
    return $null -ne $Process -and $Process.CommandLine -match $pythonModulePattern
}

function Test-ProcessInCreatedTree {
    param([object]$Process, [int]$RootPid)
    $current = $Process
    for ($i = 0; $i -lt 16 -and $current; $i++) {
        if ($current.ProcessId -eq $RootPid -or $current.ParentProcessId -eq $RootPid) {
            return $true
        }
        $current = Get-CimInstance Win32_Process -Filter "ProcessId=$($current.ParentProcessId)" -ErrorAction SilentlyContinue
    }
    return $false
}

function Stop-CreatedProcessTree {
    param([int]$RootPid)
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$RootPid" -ErrorAction SilentlyContinue)
    foreach ($child in $children) {
        Stop-CreatedProcessTree -RootPid $child.ProcessId
    }
    Stop-Process -Id $RootPid -Force -ErrorAction SilentlyContinue
}

if ($RemoveStartup) {
    if (Test-Path -LiteralPath $runKey) {
        $runProperties = Get-ItemProperty -Path $runKey -ErrorAction Stop
        if ($runProperties.PSObject.Properties[$runName]) {
            Remove-ItemProperty -Path $runKey -Name $runName -ErrorAction Stop
        }
    }
    Write-Host "Removed per-user teamupd startup entry $runName"
    exit 0
}

if ($InstallStartup) {
    $DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
    $powershellExe = Join-Path $PSHOME 'powershell.exe'
    $startupInvocation = '& {0} -DataDir {1} -Port {2}' -f (ConvertTo-PowerShellSingleQuotedString $PSCommandPath), (ConvertTo-PowerShellSingleQuotedString $DataDir), $Port
    $startupEncoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($startupInvocation))
    $startupCommand = '"{0}" -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -EncodedCommand {1}' -f $powershellExe, $startupEncoded
    if (-not (Test-Path -LiteralPath $runKey)) {
        New-Item -Path $runKey -Force | Out-Null
    }
    New-ItemProperty -Path $runKey -Name $runName -PropertyType String -Value $startupCommand -Force | Out-Null
    Write-Host "Installed per-user teamupd startup entry $runName"
}

function Get-TeamUpCliProbeState {
    param(
        [string]$PythonExe,
        [int]$OwnerPid,
        [int]$ExpectedPort,
        [double]$TimeoutSec = 1.0
    )
    $cliScript = Join-Path $PSScriptRoot 'teamup_cli.py'
    if (-not (Test-Path -LiteralPath $cliScript -PathType Leaf)) {
        return 'not_ready'
    }
    try {
        $probeCode = "import importlib.util, sys; spec = importlib.util.spec_from_file_location('tu_cli', sys.argv[1]); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); print(mod.probe_cli_ready(int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])))"
        $out = & $PythonExe -B -c $probeCode $cliScript $OwnerPid $ExpectedPort $TimeoutSec 2>$null
        $state = (($out | Select-Object -Last 1) + '').Trim()
        if ($state -eq 'ready' -or $state -eq 'recovering') {
            return $state
        }
        return 'not_ready'
    } catch {
        return 'not_ready'
    }
}

function Resolve-TeamUpPythonExe {
    param(
        [string]$Preferred = '',
        [object]$OwnerProcess = $null
    )
    $candidates = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($Preferred)) {
        $candidates.Add($Preferred)
    }
    if ($null -ne $OwnerProcess -and -not [string]::IsNullOrWhiteSpace([string]$OwnerProcess.ExecutablePath)) {
        $candidates.Add([string]$OwnerProcess.ExecutablePath)
    }
    foreach ($cand in $candidates) {
        if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
        $leaf = Split-Path -Path $cand -Leaf
        if ($leaf -ieq 'pythonw.exe') {
            $sibling = Join-Path (Split-Path -Path $cand -Parent) 'python.exe'
            if (Test-Path -LiteralPath $sibling -PathType Leaf) {
                return $sibling
            }
        }
        return $cand
    }
    return (Get-Command python -ErrorAction Stop).Source
}

$listening = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::', '::1') })
if ($listening.Count -gt 0) {
    $ownerPids = @($listening | Select-Object -ExpandProperty OwningProcess -Unique | Where-Object { $_ -gt 0 })
    $ownerPid = $null
    $ownerProc = $null
    foreach ($candidatePid in $ownerPids) {
        $candidateProc = Get-CimInstance Win32_Process -Filter "ProcessId=$candidatePid" -ErrorAction SilentlyContinue
        if (Test-TeamUpDaemonProcess $candidateProc) {
            $ownerPid = $candidatePid
            $ownerProc = $candidateProc
            break
        }
    }
    if ($null -ne $ownerPid) {
        $probePy = Resolve-TeamUpPythonExe -Preferred $PythonExe -OwnerProcess $ownerProc
        $existingState = 'not_ready'
        $existingWatch = [Diagnostics.Stopwatch]::StartNew()
        while ($true) {
            $existingState = Get-TeamUpCliProbeState -PythonExe $probePy -OwnerPid $ownerPid -ExpectedPort $Port -TimeoutSec 1.0
            if ($existingState -eq 'ready') {
                break
            }
            $remainingMs = 5000 - $existingWatch.ElapsedMilliseconds
            if ($remainingMs -le 0) { break }
            Start-Sleep -Milliseconds ([Math]::Min(250, [int]$remainingMs))
        }
        if ($existingState -eq 'recovering') {
            throw "teamupd PID $ownerPid is listening on 127.0.0.1:$Port and still recovering (HTTP proof not yet responding)."
        }
        if ($existingState -ne 'ready') {
            throw "teamupd PID $ownerPid is listening on 127.0.0.1:$Port, but CLI session/shim (cli-session.json / teamup.cmd) is missing, invalid, or failed proof."
        }
        Write-Host "teamupd already listening on http://127.0.0.1:$Port (PID $ownerPid)"
        if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
        exit 0
    }
    $blockerPid = if ($ownerPids.Count -gt 0) { $ownerPids[0] } else { $listening[0].OwningProcess }
    $blockerProc = Get-CimInstance Win32_Process -Filter "ProcessId=$blockerPid" -ErrorAction SilentlyContinue
    throw "Port 127.0.0.1:$Port is already in use by non-teamupd PID $blockerPid ($($blockerProc.Name)). Stop it or choose another -Port."
}

$py = Resolve-TeamUpPythonExe -Preferred $PythonExe
$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
$env:PYTHONPATH = "$RepoRoot\src;$RepoRoot"
$env:TEAMUP_DATA_ROOT = $DataDir

if (-not (Test-Path -LiteralPath $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}
$logDir = Join-Path $DataDir 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

$outLog = Join-Path $logDir 'teamupd.stdout.log'
$errLog = Join-Path $logDir 'teamupd.stderr.log'
$quotedData = ConvertTo-WindowsQuotedPath $DataDir
$argumentLine = '-B -m teamupd --data-dir ' + $quotedData + ' --port ' + $Port

$pythonPath = ConvertTo-PowerShellSingleQuotedString $env:PYTHONPATH
$dataRoot = ConvertTo-PowerShellSingleQuotedString $DataDir
$workingDir = ConvertTo-PowerShellSingleQuotedString $RepoRoot
$pythonExe = ConvertTo-PowerShellSingleQuotedString $py
$pythonArguments = ConvertTo-PowerShellSingleQuotedString $argumentLine
$stdoutPath = ConvertTo-PowerShellSingleQuotedString $outLog
$stderrPath = ConvertTo-PowerShellSingleQuotedString $errLog
$wrapper = @"
`$env:PYTHONPATH = $pythonPath
`$env:TEAMUP_DATA_ROOT = $dataRoot
`$daemon = Start-Process -FilePath $pythonExe -ArgumentList $pythonArguments -WorkingDirectory $workingDir -WindowStyle Hidden -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath -PassThru -Wait
exit `$daemon.ExitCode
"@
$encodedWrapper = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($wrapper))
$powershellExe = Join-Path $PSHOME 'powershell.exe'
$commandLine = '"{0}" -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {1}' -f $powershellExe, $encodedWrapper

$proc = $null
$daemonPid = $null
try {
    $created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $commandLine } -ErrorAction Stop
    if ($created.ReturnValue -eq 0 -and $created.ProcessId -gt 0) {
        $daemonPid = $created.ProcessId
    } else {
        Write-Warning "Win32_Process.Create returned $($created.ReturnValue); falling back to Start-Process."
    }
} catch {
    Write-Warning "Win32_Process.Create failed ($($_.Exception.Message)); falling back to Start-Process."
}

if ($null -eq $daemonPid) {
    $proc = Start-Process -FilePath $py `
        -ArgumentList $argumentLine `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog `
        -PassThru
    $daemonPid = $proc.Id
}

$lastProbeState = 'not_ready'
$lastReadyOwnerPid = $null
$startWatch = [Diagnostics.Stopwatch]::StartNew()
while ($startWatch.ElapsedMilliseconds -lt 15000) {
    Start-Sleep -Milliseconds 250
    if ($proc) {
        $hasExited = $proc.HasExited
        $exitCode = if ($hasExited) { $proc.ExitCode } else { $null }
    } else {
        $hasExited = $null -eq (Get-Process -Id $daemonPid -ErrorAction SilentlyContinue)
        $exitCode = 'unknown'
    }
    if ($hasExited) {
        Stop-CreatedProcessTree -RootPid $daemonPid
        $err = if (Test-Path $errLog) { Get-Content $errLog -Raw } else { '' }
        throw "teamupd exited immediately (code $exitCode): $err"
    }

    $ready = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::', '::1') })
    if ($ready.Count -gt 0) {
        $readyPids = @($ready | Select-Object -ExpandProperty OwningProcess -Unique | Where-Object { $_ -gt 0 })
        $readyOwnerPid = $null
        $readyProc = $null
        foreach ($candidatePid in $readyPids) {
            $candidateProc = Get-CimInstance Win32_Process -Filter "ProcessId=$candidatePid" -ErrorAction SilentlyContinue
            if ((Test-TeamUpDaemonProcess $candidateProc) -and (Test-ProcessInCreatedTree -Process $candidateProc -RootPid $daemonPid)) {
                $readyOwnerPid = $candidatePid
                $readyProc = $candidateProc
                break
            }
        }
        if ($null -ne $readyOwnerPid) {
            $probeState = Get-TeamUpCliProbeState -PythonExe $py -OwnerPid $readyOwnerPid -ExpectedPort $Port -TimeoutSec 1.0
            $lastProbeState = $probeState
            $lastReadyOwnerPid = $readyOwnerPid
            if ($probeState -ne 'ready') { continue }
            $ver = '0.3.x'
            $initPy = Join-Path $RepoRoot 'src\teamupd\__init__.py'
            if (Test-Path -LiteralPath $initPy) {
                $verMatch = [regex]::Match((Get-Content -LiteralPath $initPy -Encoding UTF8 -Raw), '(?m)^(?:\uFEFF)?VERSION\s*=\s*(["''])([^"'']+)\1')
                if ($verMatch.Success) { $ver = $verMatch.Groups[2].Value }
            }
            Write-Host "teamupd v$ver started (PID $readyOwnerPid) -> http://127.0.0.1:$Port (data=$DataDir)"
            if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
            exit 0
        }
        $claimPid = if ($readyPids.Count -gt 0) { $readyPids[0] } else { $ready[0].OwningProcess }
        Stop-CreatedProcessTree -RootPid $daemonPid
        throw "Port 127.0.0.1:$Port was claimed by non-teamupd PID $claimPid during startup."
    }
}
if ($lastProbeState -eq 'recovering' -and $null -ne $lastReadyOwnerPid -and $null -ne (Get-Process -Id $lastReadyOwnerPid -ErrorAction SilentlyContinue)) {
    throw "teamupd PID $lastReadyOwnerPid is still recovering previous tasks on 127.0.0.1:$Port (CLI session/shim published, HTTP not yet accepting requests)."
}
Stop-CreatedProcessTree -RootPid $daemonPid
throw "Timed out waiting for teamupd on 127.0.0.1:$Port (state=$lastProbeState)"
