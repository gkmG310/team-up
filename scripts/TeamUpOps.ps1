<#
.SYNOPSIS
    Zero-CLI self-service operations wrapper for Team up six-host Windows production deployments.
.DESCRIPTION
    Provides single-command Status, Install, Upgrade, Retire, Start, Stop, and Heal operations
    aligned with C:\ProgramData\TeamUpR9SixProd-<8hex> while preserving High IL / UAC / ACL boundaries.
#>
[CmdletBinding()]
param(
    [ValidateSet('Status', 'Install', 'Upgrade', 'Retire', 'Start', 'Stop', 'Heal')]
    [string]$Action = 'Status',

    [string]$Tag = '',

    [string]$Bundle = '',

    [string]$RuntimeArchive = 'C:\ProgramData\TeamUpR9Pilot-7e8d3a41\runtime.zip',

    [string]$Root = '',

    [switch]$ElevatedAttempt,

    [switch]$Json
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$ProgramData = [Environment]::GetFolderPath('CommonApplicationData')

$SystemExcludedNames = @(
    'system', 'idle', 'system idle process', 'explorer.exe', 'svchost.exe',
    'services.exe', 'lsass.exe', 'csrss.exe', 'smss.exe', 'wininit.exe',
    'winlogon.exe', 'dwm.exe', 'conhost.exe', 'taskmgr.exe', 'fontdrvhost.exe',
    'sihost.exe', 'ctfmon.exe', 'runtimebroker.exe', 'powershell.exe', 'pwsh.exe'
)

function Assert-NotReparsePoint {
    param([Parameter(Mandatory)][string]$Path, [string]$Label = '')
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        $desc = if ($Label) { $Label } else { $Path }
        throw ($desc + ' is a reparse point; refusing to operate.')
    }
}

function Assert-SafeProgramData {
    if (-not (Test-Path -LiteralPath $ProgramData)) {
        throw 'ProgramData directory is unavailable.'
    }
    Assert-NotReparsePoint -Path $ProgramData -Label 'ProgramData'
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function ConvertTo-Win32Arg {
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Value)
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

function Invoke-SingleUacElevation {
    if ($ElevatedAttempt) {
        throw 'Administrator (High IL) privilege is required and single-UAC elevation did not elevate.'
    }
    $psExe = Join-Path $PSHOME 'powershell.exe'
    if (-not (Test-Path -LiteralPath $psExe -PathType Leaf)) {
        $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    }
    $argList = [System.Collections.Generic.List[string]]::new()
    $argList.Add('-NoProfile')
    $argList.Add('-ExecutionPolicy')
    $argList.Add('Bypass')
    $argList.Add('-File')
    $argList.Add((ConvertTo-Win32Arg $PSCommandPath))
    $argList.Add('-Action')
    $argList.Add((ConvertTo-Win32Arg $Action))
    $argList.Add('-ElevatedAttempt')
    if ($Tag) {
        $argList.Add('-Tag')
        $argList.Add((ConvertTo-Win32Arg $Tag))
    }
    if ($Bundle) {
        $argList.Add('-Bundle')
        $argList.Add((ConvertTo-Win32Arg $Bundle))
    }
    if ($RuntimeArchive) {
        $argList.Add('-RuntimeArchive')
        $argList.Add((ConvertTo-Win32Arg $RuntimeArchive))
    }
    if ($Root) {
        $argList.Add('-Root')
        $argList.Add((ConvertTo-Win32Arg $Root))
    }
    if ($Json) {
        $argList.Add('-Json')
    }
    $proc = Start-Process -FilePath $psExe -ArgumentList ($argList -join ' ') -Verb RunAs -Wait -PassThru
    if ($null -eq $proc) {
        throw 'Single-UAC elevation was cancelled or failed to launch.'
    }
    exit $proc.ExitCode
}

function Resolve-ActiveProductionRoot {
    param([string]$RequestedRoot, [string]$RequestedTag)
    Assert-SafeProgramData
    if ($RequestedRoot) {
        $full = [IO.Path]::GetFullPath($RequestedRoot)
        if ((Split-Path -Parent $full) -cne $ProgramData -or
            (Split-Path -Leaf $full) -cnotmatch '^TeamUpR9SixProd-[a-f0-9]{8}$') {
            throw ('Invalid production root path: ' + $RequestedRoot)
        }
        if (Test-Path -LiteralPath $full) {
            $item = Get-Item -LiteralPath $full -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Production root is a reparse point.'
            }
            return $full
        }
        return ''
    }
    if ($RequestedTag) {
        if ($RequestedTag -cnotmatch '^[a-f0-9]{8}$') {
            throw 'Tag must be 8 lowercase hexadecimal characters.'
        }
        $candidate = Join-Path $ProgramData ('TeamUpR9SixProd-' + $RequestedTag)
        if (Test-Path -LiteralPath $candidate) {
            $item = Get-Item -LiteralPath $candidate -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Production root is a reparse point.'
            }
            return $candidate
        }
        return ''
    }
    $found = @(Get-ChildItem -LiteralPath $ProgramData -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -cmatch '^TeamUpR9SixProd-[a-f0-9]{8}$' -and
            -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
        } |
        Sort-Object LastWriteTimeUtc -Descending)
    if ($found.Count -gt 1) {
        throw ('Multiple active TeamUpR9SixProd-* deployments found; pass -Tag or -Root explicitly: ' +
            (($found | ForEach-Object { $_.Name }) -join ', '))
    }
    if ($found.Count -eq 1) {
        return $found[0].FullName
    }
    return ''
}

function Get-UsedPilotTags {
    Assert-SafeProgramData
    $used = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $dirs = Get-ChildItem -LiteralPath $ProgramData -Directory -Force -ErrorAction SilentlyContinue
    foreach ($dir in $dirs) {
        if ($dir.Name -match '^TeamUpR9Six(?:Prod|Test)(?:Prep)?-([a-fA-F0-9]{8})(?:-retired(?:-[^-]+)*)?$') {
            [void]$used.Add($Matches[1].ToLowerInvariant())
        }
    }
    try {
        foreach ($pipePath in [IO.Directory]::GetFiles('\\.\pipe\')) {
            if ($pipePath -match 'teamup-r9-six-([a-fA-F0-9]{8})$') {
                [void]$used.Add($Matches[1].ToLowerInvariant())
            }
        }
    } catch { }
    try {
        foreach ($user in @(Get-LocalUser -ErrorAction SilentlyContinue)) {
            if ($user.Name -match '^tu9s[cs]([a-fA-F0-9]{8})$') {
                [void]$used.Add($Matches[1].ToLowerInvariant())
            }
        }
    } catch { }
    return $used
}

function New-UniquePilotTag {
    param(
        [string]$PreferredTag = '',
        [string[]]$ExcludeTags = @()
    )
    $used = Get-UsedPilotTags
    foreach ($ex in $ExcludeTags) {
        if ($ex) { [void]$used.Add($ex.Trim().ToLowerInvariant()) }
    }
    if ($PreferredTag) {
        $norm = $PreferredTag.Trim().ToLowerInvariant()
        if ($norm -cmatch '^[a-f0-9]{8}$' -and -not $used.Contains($norm)) {
            return $norm
        }
        throw ('Requested tag is invalid or already in use: ' + $PreferredTag)
    }
    for ($attempt = 0; $attempt -lt 256; $attempt++) {
        $candidate = ([guid]::NewGuid().ToString('N')).Substring(0, 8).ToLowerInvariant()
        if (-not $used.Contains($candidate)) {
            return $candidate
        }
    }
    throw 'Unable to allocate a unique 8-hex pilot tag.'
}

function Test-PathReferencesRoot {
    param([string]$Text, [string]$DeploymentRoot, [string]$RootLeaf = '')
    if (-not $Text -or -not $DeploymentRoot) { return $false }
    $normalizedText = $Text.Replace('/', '\').ToLowerInvariant()
    $normalizedRoot = $DeploymentRoot.Replace('/', '\').TrimEnd('\').ToLowerInvariant()
    if (-not $normalizedRoot) { return $false }
    $startDelims = @('"', "'", ' ', "`t", '=', ';', ',')
    $endDelims = @('\', '"', "'", ' ', "`t", ';', ',')
    $idx = $normalizedText.IndexOf($normalizedRoot, [StringComparison]::Ordinal)
    while ($idx -ge 0) {
        $startOk = ($idx -eq 0) -or ($startDelims -contains [string]$normalizedText[$idx - 1])
        $endIdx = $idx + $normalizedRoot.Length
        $endOk = ($endIdx -eq $normalizedText.Length) -or ($endDelims -contains [string]$normalizedText[$endIdx])
        if ($startOk -and $endOk) { return $true }
        $idx = $normalizedText.IndexOf($normalizedRoot, $idx + 1, [StringComparison]::Ordinal)
    }
    return $false
}

function Get-TeamUpLockHolders {
    param([Parameter(Mandatory)][string]$DeploymentRoot)
    $rootFull = [IO.Path]::GetFullPath($DeploymentRoot)
    $rootLeaf = Split-Path -Leaf $rootFull
    $tagPart = ''
    if ($rootLeaf -match '-([a-fA-F0-9]{8})$') {
        $tagPart = $Matches[1].ToLowerInvariant()
    }
    $holders = [System.Collections.Generic.List[psobject]]::new()
    $processes = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    $parentByPid = @{}
    foreach ($proc in $processes) {
        if ($null -eq $proc) { continue }
        $parentByPid[[int]$proc.ProcessId] = [int]$proc.ParentProcessId
    }
    $protectedPids = [System.Collections.Generic.HashSet[int]]::new()
    $cursorPid = [int]$PID
    for ($hop = 0; $hop -lt 32; $hop++) {
        if ($cursorPid -le 4 -or -not $protectedPids.Add($cursorPid)) { break }
        if (-not $parentByPid.ContainsKey($cursorPid)) { break }
        $cursorPid = [int]$parentByPid[$cursorPid]
    }
    foreach ($proc in $processes) {
        if ($null -eq $proc) { continue }
        $procId = [int]$proc.ProcessId
        # Never touch the current wrapper process ($PID), its ancestor shells, or system/shell processes.
        if ($procId -le 4 -or $protectedPids.Contains($procId)) { continue }
        $procName = [string]$proc.Name
        if ($SystemExcludedNames -contains $procName.ToLowerInvariant()) { continue }

        $exe = [string]$proc.ExecutablePath
        $cmd = [string]$proc.CommandLine
        $matchesRoot = (Test-PathReferencesRoot $exe $rootFull $rootLeaf) -or
                       (Test-PathReferencesRoot $cmd $rootFull $rootLeaf) -or
                       ($tagPart -and $cmd -and $cmd.ToLowerInvariant().Contains(('teamup-r9-six-' + $tagPart)))
        if (-not $matchesRoot) { continue }

        $component = 'child_process'
        $phase = 'stop_child_pids'
        $cmdLower = $cmd.ToLowerInvariant()
        $nameLower = $procName.ToLowerInvariant()
        if ($cmdLower.Contains('headless_desktop.py')) {
            $component = 'headless_desktop'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('kimi_board.py')) {
            $component = 'kimi_board'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('approval_window.py')) {
            $component = 'approval_window'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('opencode_pipe_entry.py')) {
            $component = 'opencode_pipe'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('dsh_shared_mcp_entry.py')) {
            $component = 'dsh_mcp'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('dsh-host-bridge') -or $cmdLower.Contains('dsh-runtime')) {
            $component = 'dsh_bridge'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('shared_service.py')) {
            $component = 'service_worker'
            $phase = 'stop_services'
        } elseif ($nameLower -like 'opencode-cli*') {
            $component = 'opencode_cli'
            $phase = 'stop_child_pids'
        }

        $holders.Add([pscustomobject]@{
            ProcessId      = $procId
            Name           = $procName
            SessionId      = [int]$proc.SessionId
            Component      = $component
            Phase          = $phase
            ExecutablePath = $exe
        })
    }
    return @($holders)
}

function Get-RedactedHostReadiness {
    param([string]$DeploymentRoot)
    $hosts = @('codex', 'antigravity', 'opencode', 'kimicode', 'kimiwork', 'dsh')
    $result = [ordered]@{}
    if (-not $DeploymentRoot) {
        foreach ($h in $hosts) {
            $result[$h] = @{
                status          = 'missing'
                reason          = 'No active TeamUpR9SixProd deployment found.'
                suggestedAction = 'Run TeamUpOps.ps1 -Action Install -Bundle <path>.'
            }
        }
        return $result
    }
    $publicDir = Join-Path $DeploymentRoot 'public'
    $preloadDir = Join-Path $publicDir 'preload'
    $coordClient = Join-Path $publicDir 'coordinator-client.json'
    $coordOk = Test-Path -LiteralPath $coordClient -PathType Leaf
    $hostChecks = @{
        codex       = (Test-Path -LiteralPath (Join-Path $DeploymentRoot 'signer-package\scripts\codex_final_pilot.py') -PathType Leaf)
        antigravity = (Test-Path -LiteralPath (Join-Path $preloadDir 'teamupagr9pilot\manifest.json') -PathType Leaf) -or
                      (Test-Path -LiteralPath (Join-Path $preloadDir 'teamupagr9pilot\package.json') -PathType Leaf)
        opencode    = (Test-Path -LiteralPath (Join-Path $preloadDir 'opencode-config.json') -PathType Leaf) -or
                      (Test-Path -LiteralPath (Join-Path $publicDir 'opencode-config.json') -PathType Leaf)
        kimicode    = (Test-Path -LiteralPath (Join-Path $preloadDir 'kimicode\kimi.plugin.json') -PathType Leaf)
        kimiwork    = (Test-Path -LiteralPath (Join-Path $preloadDir 'kimiwork\kimi.plugin.json') -PathType Leaf)
        dsh         = (Test-Path -LiteralPath (Join-Path $publicDir 'dsh-shared-config.json') -PathType Leaf)
    }
    foreach ($h in $hosts) {
        if (-not $hostChecks[$h]) {
            $result[$h] = @{
                status          = 'missing'
                reason          = ($h + ' preloaded configuration artifact not present.')
                suggestedAction = ('Re-run Install or Upgrade to publish ' + $h + ' configuration.')
            }
        } elseif (-not $coordOk) {
            $result[$h] = @{
                status          = 'needs_attention'
                reason          = 'Coordinator client descriptor is missing.'
                suggestedAction = 'Run TeamUpOps.ps1 -Action Heal.'
            }
        } else {
            $result[$h] = @{
                status          = 'ready'
                reason          = ($h + ' deployment artifact present (read-only check).')
                suggestedAction = 'none'
            }
        }
    }
    return $result
}

function Get-TeamUpStatusCard {
    param([string]$DeploymentRoot)
    $services = @('TeamUpCoordinator', 'TeamUpSigner')
    $svcStates = [ordered]@{}
    $allRunning = $true
    $anyPresent = $false
    foreach ($svcName in $services) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($null -eq $svc) {
            $svcStates[$svcName] = 'Missing'
            $allRunning = $false
        } else {
            $anyPresent = $true
            $svcStates[$svcName] = [string]$svc.Status
            if ($svc.Status -ne 'Running') { $allRunning = $false }
        }
    }
    $locks = if ($DeploymentRoot) { @(Get-TeamUpLockHolders -DeploymentRoot $DeploymentRoot) } else { @() }
    $hostSummary = Get-RedactedHostReadiness -DeploymentRoot $DeploymentRoot
    $tagPart = ''
    if ($DeploymentRoot -and ((Split-Path -Leaf $DeploymentRoot) -match '-([a-f0-9]{8})$')) {
        $tagPart = $Matches[1]
    }
    $depId = if ($tagPart) { 'DEP-SIX-PROD-' + $tagPart } else { 'NONE' }
    $ledgerId = if ($tagPart) { 'LEDGER-SIX-PROD-' + $tagPart } else { 'NONE' }
    $hasHostIssue = $false
    foreach ($entry in $hostSummary.Values) {
        if ($entry.status -in @('missing', 'needs_attention')) {
            $hasHostIssue = $true
            break
        }
    }
    $overall = if (-not $DeploymentRoot -and -not $anyPresent) {
        'not_installed'
    } elseif (-not $allRunning) {
        'degraded'
    } elseif ($locks.Count -gt 0) {
        'locked'
    } elseif ($hasHostIssue) {
        'action_required'
    } else {
        'healthy'
    }
    return [ordered]@{
        schema        = 'teamup.ops.status.v1'
        deploymentId  = $depId
        ledgerId      = $ledgerId
        root          = $DeploymentRoot
        servicesOk    = ($anyPresent -and $allRunning)
        services      = $svcStates
        overallStatus = $overall
        hosts         = $hostSummary
        lockHolders   = @($locks | ForEach-Object {
            [ordered]@{
                pid       = $_.ProcessId
                name      = $_.Name
                component = $_.Component
                phase     = $_.Phase
            }
        })
        lockCount     = $locks.Count
        redacted      = $true
        displayMode   = 'medium_il_readonly'
    }
}

function Invoke-TeamUpRetire {
    param([Parameter(Mandatory)][string]$DeploymentRoot)
    if (-not (Test-IsAdministrator)) {
        throw 'Retire requires Administrator (High IL) privilege.'
    }
    $rootFull = [IO.Path]::GetFullPath($DeploymentRoot)
    if ((Split-Path -Parent $rootFull) -cne $ProgramData -or
        (Split-Path -Leaf $rootFull) -cnotmatch '^TeamUpR9SixProd-[a-f0-9]{8}$') {
        throw 'Refusing to retire a non-production or out-of-scope directory.'
    }
    $rootItem = Get-Item -LiteralPath $rootFull -Force
    if ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Refusing to retire a reparse point.'
    }

    # Phase 1: stop_plugin_components
    $bridgeRuntimeDir = Join-Path $rootFull 'public\dsh-runtime'
    $bridgeStopSignal = Join-Path $bridgeRuntimeDir 'stop'
    Assert-NotReparsePoint -Path (Join-Path $rootFull 'public') -Label 'public'
    Assert-NotReparsePoint -Path $bridgeRuntimeDir -Label 'public\dsh-runtime'
    Assert-NotReparsePoint -Path $bridgeStopSignal -Label 'public\dsh-runtime\stop'
    if (Test-Path -LiteralPath $bridgeRuntimeDir -PathType Container) {
        if (-not (Test-Path -LiteralPath $bridgeStopSignal)) {
            try { [IO.File]::WriteAllText($bridgeStopSignal, '') } catch { }
        }
    }
    $locks = @(Get-TeamUpLockHolders -DeploymentRoot $rootFull)
    foreach ($holder in ($locks | Where-Object { $_.Phase -eq 'stop_plugin_components' })) {
        if ($holder.ProcessId -eq $PID) { continue }
        $proc = Get-Process -Id $holder.ProcessId -ErrorAction SilentlyContinue
        if ($proc -and $SystemExcludedNames -notcontains ($proc.ProcessName + '.exe').ToLowerInvariant()) {
            try {
                Stop-Process -Id $proc.Id -ErrorAction Stop
                $null = $proc.WaitForExit(5000)
            } catch { Write-Warning ('Plugin component stop warning for PID ' + $proc.Id + ': ' + $_.Exception.Message) }
        }
    }

    # Phase 2: stop_services
    $sc = Join-Path $env:SystemRoot 'System32\sc.exe'
    $serviceControl = Join-Path $ScriptDir 'TeamUpServiceControl.ps1'
    foreach ($svcName in @('TeamUpSigner', 'TeamUpCoordinator')) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($svc) {
            try {
                if ($svc.Status -ne 'Stopped') {
                    & $sc stop $svcName | Out-Null
                    $svc.WaitForStatus([ServiceProcess.ServiceControllerStatus]::Stopped, [TimeSpan]::FromSeconds(45))
                }
                & $sc delete $svcName | Out-Null
            } catch {
                if (Test-Path -LiteralPath $serviceControl -PathType Leaf) {
                    Write-Warning ('SCM stop/delete requires review for ' + $svcName + ': ' + $_.Exception.Message)
                } else {
                    throw
                }
            } finally {
                $svc.Dispose()
            }
        }
    }
    try {
        $scheduler = New-Object -ComObject 'Schedule.Service'
        $scheduler.Connect()
        $folder = $scheduler.GetFolder('\')
        $existingTask = $folder.GetTasks(1) | Where-Object { $_.Name -eq 'TeamUpApproval' }
        if ($existingTask) {
            $folder.DeleteTask('TeamUpApproval', 0)
        }
    } catch {
        Write-Warning ('Scheduled task cleanup requires review: ' + $_.Exception.Message)
    }

    # Phase 3: stop_child_pids
    $remainingLocks = @(Get-TeamUpLockHolders -DeploymentRoot $rootFull)
    foreach ($holder in ($remainingLocks | Where-Object { $_.Phase -eq 'stop_child_pids' })) {
        if ($holder.ProcessId -eq $PID) { continue }
        $proc = Get-Process -Id $holder.ProcessId -ErrorAction SilentlyContinue
        if ($proc -and $SystemExcludedNames -notcontains ($proc.ProcessName + '.exe').ToLowerInvariant()) {
            try {
                Stop-Process -Id $proc.Id -Force -ErrorAction Stop
                $null = $proc.WaitForExit(5000)
            } catch { Write-Warning ('Child PID stop warning for PID ' + $proc.Id + ': ' + $_.Exception.Message) }
        }
    }

    # Phase 4: seal_worktrees
    $packageDir = Join-Path $rootFull 'package'
    $packageRuntimeDir = Join-Path $packageDir 'runtime'
    $pythonExe = Join-Path $packageRuntimeDir 'python.exe'
    $pilotHelper = Join-Path $packageDir 'scripts\six_host_shared_pilot.py'
    $privateDir = Join-Path $rootFull 'private'
    Assert-NotReparsePoint -Path $packageDir -Label 'package'
    Assert-NotReparsePoint -Path $packageRuntimeDir -Label 'package\runtime'
    Assert-NotReparsePoint -Path $pythonExe -Label 'package\runtime\python.exe'
    Assert-NotReparsePoint -Path $pilotHelper -Label 'package\scripts\six_host_shared_pilot.py'
    Assert-NotReparsePoint -Path $privateDir -Label 'private'
    if ((Test-Path -LiteralPath $pythonExe -PathType Leaf) -and
        (Test-Path -LiteralPath $pilotHelper -PathType Leaf) -and
        (Test-Path -LiteralPath $privateDir -PathType Container)) {
        & $pythonExe -I -S -B $pilotHelper closeout-seal --config-dir $privateDir | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw ('Protected worktree closeout-seal failed with exit code ' + $LASTEXITCODE)
        }
    }

    # Phase 5: rename_to_retired
    $retiredName = (Split-Path -Leaf $rootFull) + '-retired'
    $retiredPath = Join-Path $ProgramData $retiredName
    if (Test-Path -LiteralPath $retiredPath) {
        $stamp = [DateTime]::UtcNow.ToString('yyyyMMddHHmmss')
        $retiredName = (Split-Path -Leaf $rootFull) + '-retired-' + $stamp
        $retiredPath = Join-Path $ProgramData $retiredName
    }
    Rename-Item -LiteralPath $rootFull -NewName $retiredName -ErrorAction Stop
    Write-Output ('Retired deployment ' + $rootFull + ' -> ' + $retiredPath)
}

function Test-TeamUpInstallPrerequisites {
    param([string]$BundlePath, [string]$RuntimeArchivePath)
    if (-not $BundlePath -or -not (Test-Path -LiteralPath $BundlePath -PathType Container)) {
        throw 'Valid -Bundle directory is required for Install/Upgrade.'
    }
    Assert-NotReparsePoint -Path $BundlePath -Label 'Bundle'
    $manifestPath = Join-Path $BundlePath 'manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw ('Bundle manifest.json not found in ' + $BundlePath)
    }
    Assert-NotReparsePoint -Path $manifestPath -Label 'manifest.json'
    $manifestHash = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash
    $manifestObj = [IO.File]::ReadAllText($manifestPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
    $launcher = Join-Path $BundlePath 'Start-SixHostSharedPilot.ps1'
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
        $launcher = Join-Path $ScriptDir 'Start-SixHostSharedPilot.ps1'
    }
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
        throw 'Start-SixHostSharedPilot.ps1 not found in bundle or scripts directory.'
    }
    Assert-NotReparsePoint -Path $launcher -Label 'Start-SixHostSharedPilot.ps1'
    if (-not $RuntimeArchivePath -or -not (Test-Path -LiteralPath $RuntimeArchivePath -PathType Leaf)) {
        throw ('Runtime archive not found: ' + $RuntimeArchivePath)
    }
    Assert-NotReparsePoint -Path $RuntimeArchivePath -Label 'RuntimeArchive'
    return [pscustomobject]@{
        ManifestPath = $manifestPath
        ManifestHash = $manifestHash
        ManifestObj  = $manifestObj
        Launcher     = $launcher
    }
}

function Invoke-TeamUpInstall {
    param(
        [string]$RequestedTag,
        [string]$BundlePath,
        [string[]]$ExcludeTags = @()
    )
    if (-not (Test-IsAdministrator)) {
        throw 'Install requires Administrator (High IL) privilege.'
    }
    $prereq = Test-TeamUpInstallPrerequisites -BundlePath $BundlePath -RuntimeArchivePath $RuntimeArchive
    $resolvedTag = if ($RequestedTag) {
        New-UniquePilotTag -PreferredTag $RequestedTag -ExcludeTags $ExcludeTags
    } elseif ($prereq.ManifestObj.tag) {
        New-UniquePilotTag -PreferredTag ([string]$prereq.ManifestObj.tag) -ExcludeTags $ExcludeTags
    } else {
        New-UniquePilotTag -ExcludeTags $ExcludeTags
    }
    & $prereq.Launcher -Tag $resolvedTag -Bundle $BundlePath -ManifestSha256 $prereq.ManifestHash -RuntimeArchive $RuntimeArchive -InstallProduction
    if ($LASTEXITCODE -ne 0) {
        throw ('Start-SixHostSharedPilot.ps1 failed with exit code ' + $LASTEXITCODE)
    }
}

function Invoke-TeamUpHeal {
    param([string]$DeploymentRoot)
    if (-not (Test-IsAdministrator)) {
        throw 'Heal requires Administrator (High IL) privilege.'
    }
    if (-not $DeploymentRoot) {
        throw 'No active TeamUpR9SixProd-* deployment found to heal.'
    }
    $locks = @(Get-TeamUpLockHolders -DeploymentRoot $DeploymentRoot)
    foreach ($holder in ($locks | Where-Object { $_.Phase -ne 'stop_services' })) {
        if ($holder.ProcessId -eq $PID) { continue }
        $proc = Get-Process -Id $holder.ProcessId -ErrorAction SilentlyContinue
        if ($proc -and $SystemExcludedNames -notcontains ($proc.ProcessName + '.exe').ToLowerInvariant()) {
            try {
                Stop-Process -Id $proc.Id -ErrorAction Stop
                $null = $proc.WaitForExit(5000)
            } catch { Write-Warning ('Heal process cleanup warning: ' + $_.Exception.Message) }
        }
    }
    $sc = Join-Path $env:SystemRoot 'System32\sc.exe'
    foreach ($svcName in @('TeamUpCoordinator', 'TeamUpSigner')) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($null -eq $svc) {
            throw ('Missing Windows service ' + $svcName + '; run Upgrade or Install.')
        }
        try {
            if ($svc.Status -ne 'Running') {
                & $sc start $svcName | Out-Null
                $svc.WaitForStatus([ServiceProcess.ServiceControllerStatus]::Running, [TimeSpan]::FromSeconds(45))
            }
        } finally {
            $svc.Dispose()
        }
    }
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    $task = $scheduler.GetFolder('\').GetTasks(1) | Where-Object { $_.Name -eq 'TeamUpApproval' }
    if (-not $task) {
        throw 'Scheduled task TeamUpApproval is missing; run Upgrade or Install.'
    }
    Write-Output ('Healed production deployment: ' + $DeploymentRoot)
}

$adminRequiredActions = @('Install', 'Upgrade', 'Retire', 'Heal')
if (($adminRequiredActions -contains $Action) -and -not (Test-IsAdministrator)) {
    Invoke-SingleUacElevation
}

$activeRoot = Resolve-ActiveProductionRoot -RequestedRoot $Root -RequestedTag $Tag

switch ($Action) {
    'Status' {
        $card = Get-TeamUpStatusCard -DeploymentRoot $activeRoot
        if ($Json) {
            $card | ConvertTo-Json -Depth 10
        } else {
            Write-Output ('Deployment: ' + $card.deploymentId + ' | Status: ' + $card.overallStatus + ' | Locks: ' + $card.lockCount)
            $card.services.GetEnumerator() | ForEach-Object {
                Write-Output ('  Service ' + $_.Key + ': ' + $_.Value)
            }
            $card.hosts.GetEnumerator() | ForEach-Object {
                Write-Output ('  Host ' + $_.Key + ': ' + $_.Value.status + ' (' + $_.Value.reason + ')')
            }
        }
    }
    'Start' {
        if (-not $activeRoot) { throw 'No active TeamUpR9SixProd-* deployment found.' }
        $svcCtrl = Join-Path $ScriptDir 'TeamUpServiceControl.ps1'
        & $svcCtrl -Action Start -Root $activeRoot
    }
    'Stop' {
        if (-not $activeRoot) { throw 'No active TeamUpR9SixProd-* deployment found.' }
        $svcCtrl = Join-Path $ScriptDir 'TeamUpServiceControl.ps1'
        & $svcCtrl -Action Stop -Root $activeRoot
    }
    'Retire' {
        if (-not $activeRoot) { throw 'No active TeamUpR9SixProd-* deployment found to retire.' }
        Invoke-TeamUpRetire -DeploymentRoot $activeRoot
    }
    'Install' {
        if ($activeRoot) {
            throw ('Active production deployment already exists at ' + $activeRoot + '. Use -Action Upgrade or Retire first.')
        }
        Invoke-TeamUpInstall -RequestedTag $Tag -BundlePath $Bundle
    }
    'Upgrade' {
        $prereq = Test-TeamUpInstallPrerequisites -BundlePath $Bundle -RuntimeArchivePath $RuntimeArchive
        $retiredTag = ''
        if ($activeRoot -and ((Split-Path -Leaf $activeRoot) -match '-([a-fA-F0-9]{8})$')) {
            $retiredTag = $Matches[1].ToLowerInvariant()
        }
        $exclude = if ($retiredTag) { @($retiredTag) } else { @() }
        $preferredNextTag = ''
        if ($Tag -and $Tag.Trim().ToLowerInvariant() -ne $retiredTag) {
            $preferredNextTag = $Tag
        } elseif ($prereq.ManifestObj.tag -and ([string]$prereq.ManifestObj.tag).Trim().ToLowerInvariant() -ne $retiredTag) {
            $preferredNextTag = [string]$prereq.ManifestObj.tag
        }
        $nextTag = New-UniquePilotTag -PreferredTag $preferredNextTag -ExcludeTags $exclude
        if ($activeRoot) {
            Invoke-TeamUpRetire -DeploymentRoot $activeRoot
        }
        Invoke-TeamUpInstall -RequestedTag $nextTag -BundlePath $Bundle -ExcludeTags $exclude
    }
    'Heal' {
        Invoke-TeamUpHeal -DeploymentRoot $activeRoot
    }
}
