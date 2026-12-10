<#
.SYNOPSIS
    Start Team Up v0.3.0 local-first daemon (teamupd) with optional per-user logon startup.
#>
param(
    [string]$DataDir = 'D:\Teamup\data',
    [ValidateRange(1, 65535)]
    [int]$Port = 8766,
    [switch]$OpenBrowser,
    [switch]$InstallStartup,
    [switch]$RemoveStartup
)
$ErrorActionPreference = 'Stop'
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

$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
if ($InstallStartup) {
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

$env:PYTHONPATH = "$RepoRoot\src;$RepoRoot"
$env:TEAMUP_DATA_ROOT = $DataDir

if (-not (Test-Path -LiteralPath $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}
$logDir = Join-Path $DataDir 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

$listening = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    $ownerPid = $listening[0].OwningProcess
    $ownerProc = Get-CimInstance Win32_Process -Filter "ProcessId=$ownerPid" -ErrorAction SilentlyContinue
    if (Test-TeamUpDaemonProcess $ownerProc) {
        Write-Host "teamupd already listening on http://127.0.0.1:$Port (PID $ownerPid)"
        if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
        exit 0
    }
    throw "Port 127.0.0.1:$Port is already in use by non-teamupd PID $ownerPid ($($ownerProc.Name)). Stop it or choose another -Port."
}

$py = (Get-Command python -ErrorAction Stop).Source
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

for ($i = 0; $i -lt 60; $i++) {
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

    $ready = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($ready) {
        $readyOwnerPid = $ready[0].OwningProcess
        $readyProc = Get-CimInstance Win32_Process -Filter "ProcessId=$readyOwnerPid" -ErrorAction SilentlyContinue
        if ((Test-TeamUpDaemonProcess $readyProc) -and (Test-ProcessInCreatedTree -Process $readyProc -RootPid $daemonPid)) {
            Write-Host "teamupd v0.3.0 started (PID $readyOwnerPid) -> http://127.0.0.1:$Port (data=$DataDir)"
            if ($OpenBrowser) { Start-Process "http://127.0.0.1:$Port" }
            exit 0
        }
        Stop-CreatedProcessTree -RootPid $daemonPid
        throw "Port 127.0.0.1:$Port was claimed by non-teamupd PID $readyOwnerPid during startup."
    }
}
Stop-CreatedProcessTree -RootPid $daemonPid
throw "Timed out waiting for teamupd on 127.0.0.1:$Port"
