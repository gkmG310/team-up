<#
.SYNOPSIS
    Zero-CLI self-service operations wrapper for Team up six-host Windows production deployments.
.DESCRIPTION
    Provides Status, Install, Retire, Start, Stop, Heal, and RepairAntigravityPlugin operations
    aligned with C:\ProgramData\TeamUpR9SixProd-<8hex> while preserving High IL / UAC / ACL boundaries.
#>
[CmdletBinding()]
param(
    [ValidateSet('Status', 'Install', 'Upgrade', 'Retire', 'Start', 'Stop', 'Heal', 'RepairAntigravityPlugin')]
    [string]$Action = 'Status',

    [string]$Tag = '',

    [string]$ActiveTag = '',

    [string]$Bundle = '',

    [string]$RuntimeArchive = 'C:\ProgramData\TeamUpR9Pilot-7e8d3a41\runtime.zip',

    [string]$ManifestSha256 = '',

    [string]$LauncherSha256 = '',

    [string]$SelfSha256 = '',

    [string]$ServiceControlSha256 = '',

    [string]$CloseoutHelperSha256 = '',

    [string]$ScriptPath = '',

    [string]$Root = '',

    [string]$DataRoot = '',

    [switch]$ElevatedAttempt,

    [switch]$Json
)

$ErrorActionPreference = 'Stop'

$EffectiveScriptPath = if ($ScriptPath) {
    $ScriptPath
} elseif ($PSCommandPath) {
    $PSCommandPath
} else {
    $MyInvocation.MyCommand.Path
}
$ScriptDir = if ($EffectiveScriptPath) { Split-Path -Parent $EffectiveScriptPath } else { '' }
$RepoRoot = if ($ScriptDir) { Split-Path -Parent $ScriptDir } else { '' }
# A fresh installation allocates a different deployment and ledger. Reject all Upgrade callers
# before reading a bundle, prompting for elevation, or touching the existing deployment.
if ($Action -eq 'Upgrade') {
    throw 'upgrade_same_ledger_required: Upgrade is blocked until a verified same-ledger update and recovery path exists.'
}
$ProgramData = [Environment]::GetFolderPath('CommonApplicationData')
$TrustedInstallSids = @(
    'S-1-5-32-544',
    'S-1-5-18',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
)

$SystemExcludedNames = @(
    'system', 'idle', 'system idle process', 'explorer.exe', 'svchost.exe',
    'services.exe', 'lsass.exe', 'csrss.exe', 'smss.exe', 'wininit.exe',
    'winlogon.exe', 'dwm.exe', 'conhost.exe', 'taskmgr.exe', 'fontdrvhost.exe',
    'sihost.exe', 'ctfmon.exe', 'runtimebroker.exe', 'powershell.exe', 'pwsh.exe'
)

function Get-BytesSha256 {
    param([Parameter(Mandatory)][byte[]]$Bytes)
    $h = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($h.ComputeHash($Bytes)).Replace('-', '')).ToUpperInvariant()
    } finally {
        $h.Dispose()
    }
}

function Assert-NotReparsePoint {
    param([Parameter(Mandatory)][string]$Path, [string]$Label = '')
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        $desc = if ($Label) { $Label } else { $Path }
        throw ($desc + ' is a reparse point; refusing to operate.')
    }
}

function Assert-NoReparseAncestors {
    param([Parameter(Mandatory)][string]$Path, [string]$Label = '')
    $full = [IO.Path]::GetFullPath($Path)
    $rootAnchor = [IO.Path]::GetPathRoot($full)
    $cur = $rootAnchor.TrimEnd('\')
    if (-not $cur) { $cur = $rootAnchor }
    Assert-NotReparsePoint -Path $rootAnchor -Label ($rootAnchor)
    $rest = $full.Substring($rootAnchor.Length)
    foreach ($segment in @($rest.Split('\') | Where-Object { $_ })) {
        $cur = Join-Path $cur $segment
        if (Test-Path -LiteralPath $cur) {
            Assert-NotReparsePoint -Path $cur -Label $cur
        }
    }
}

function Assert-SafeProgramData {
    if (-not $ProgramData -or -not (Test-Path -LiteralPath $ProgramData -PathType Container)) {
        throw ('ProgramData directory not found: ' + $ProgramData)
    }
    Assert-NoReparseAncestors -Path $ProgramData -Label 'ProgramData'
}

function Get-TeamUpConfiguredDataRoot {
    try {
        $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        try {
            $sub = $hklm.OpenSubKey('SOFTWARE\TeamUp', $false)
            if ($null -eq $sub) { return '' }
            try {
                if ($sub.GetValueNames() -notcontains 'ProtectedDataRoot') { return '' }
                if ($sub.GetValueKind('ProtectedDataRoot') -ne [Microsoft.Win32.RegistryValueKind]::String) { return '' }
                $raw = $sub.GetValue('ProtectedDataRoot', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
                if ($raw -isnot [string] -or [string]::IsNullOrWhiteSpace($raw)) { return '' }
                $cand = $raw.Trim().TrimEnd('\', '/')
                if ($cand -notmatch '^[A-Za-z]:\\[^<>:"/|?*\x00-\x1f]+$' -or ($cand -split '[\\/]') -contains '..') { return '' }
                $full = [IO.Path]::GetFullPath($cand).TrimEnd('\')
                if ($full -ine $cand) { return '' }
                $drv = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($full))
                if ($drv.DriveType -ne [IO.DriveType]::Fixed -or $drv.DriveFormat -ine 'NTFS') { return '' }
                if (-not (Test-Path -LiteralPath $full -PathType Container)) { return '' }
                Assert-TrustedProtectedPath -Path $full -ExpectContainer
                return $full
            } finally { $sub.Dispose() }
        } finally { $hklm.Dispose() }
    } catch {
        return ''
    }
}

function Get-TeamUpAllowedDataRoots {
    Assert-SafeProgramData
    $roots = [System.Collections.Generic.List[string]]::new()
    $configured = Get-TeamUpConfiguredDataRoot
    if ($configured) {
        $roots.Add($configured)
    }
    $defaultRoot = [IO.Path]::GetFullPath($ProgramData).TrimEnd('\')
    if (-not ($roots | Where-Object { $_ -ieq $defaultRoot })) {
        $roots.Add($defaultRoot)
    }
    return ,@($roots.ToArray())
}

function Read-VerifiedFileBytes {
    param(
        [Parameter(Mandatory)][string]$Path,
        [string]$ExpectedSha256 = '',
        [string]$Label = ''
    )
    $desc = if ($Label) { $Label } else { $Path }
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw ('Required file not found: ' + $desc)
    }
    Assert-NoReparseAncestors -Path $Path -Label $desc
    $bytes = [IO.File]::ReadAllBytes($Path)
    $sha = Get-BytesSha256 -Bytes $bytes
    if ($ExpectedSha256) {
        if ($ExpectedSha256 -cnotmatch '^[A-Fa-f0-9]{64}$') {
            throw ('Invalid expected SHA-256 format for ' + $desc)
        }
        if ($sha -cne $ExpectedSha256.ToUpperInvariant()) {
            throw ('SHA-256 pin mismatch for ' + $desc)
        }
    }
    return [pscustomobject]@{
        Path   = [IO.Path]::GetFullPath($Path)
        Bytes  = $bytes
        Sha256 = $sha
    }
}

function Test-TrustedAclDescriptors {
    param(
        [Parameter(Mandatory)][object[]]$Descriptors,
        [string[]]$ExtraTrustedSids = @(),
        [string[]]$ReadOnlyAllowedSids = @(),
        [switch]$Private,
        [switch]$ExactTrust
    )
    if ($null -eq $Descriptors -or $Descriptors.Count -eq 0) {
        throw 'ACL descriptor chain cannot be empty.'
    }

    $trustedTarget = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($sid in @('S-1-5-32-544', 'S-1-5-18')) { [void]$trustedTarget.Add($sid) }
    foreach ($es in $ExtraTrustedSids) { if ($es) { [void]$trustedTarget.Add($es.Trim()) } }

    $trustedAncestor = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($sid in $TrustedInstallSids) { [void]$trustedAncestor.Add($sid) }
    foreach ($es in $ExtraTrustedSids) { if ($es) { [void]$trustedAncestor.Add($es.Trim()) } }

    $readOnlySet = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($rs in $ReadOnlyAllowedSids) { if ($rs) { [void]$readOnlySet.Add($rs.Trim()) } }

    # Align bitmasks with src/trisession/admin_auth.py (_MODIFY_RIGHTS / _REPLACE_CHILD_RIGHTS / _READ_RIGHTS) using 64-bit literals for PS 5.1.
    [int64]$modifyMask = 0x500D0156L
    [int64]$replaceChildMask = 0x500D0040L
    [int64]$readMask = 0x90000009L

    for ($idx = 0; $idx -lt $Descriptors.Count; $idx++) {
        $node = $Descriptors[$idx]
        $isTarget = ($idx -eq ($Descriptors.Count - 1))
        $nodePath = [string]$node.Path
        $ownerSid = [string]$node.OwnerSid
        $allowedOwners = if ($isTarget) { $trustedTarget } else { $trustedAncestor }
        if (-not $ownerSid -or -not $allowedOwners.Contains($ownerSid)) {
            throw ('Untrusted owner on protected path ' + $nodePath + ': ' + $ownerSid)
        }
        $includeInheritedTargets = if ($isTarget) { [bool]$node.IsContainer } else { $false }
        [int64]$deniedRights = if ($isTarget) {
            if ($Private) { $modifyMask -bor $readMask } else { $modifyMask }
        } else {
            $replaceChildMask
        }

        foreach ($rule in @($node.AccessRules)) {
            if ($null -eq $rule) { continue }
            $isDeny = ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Deny) -or ([string]$rule.AccessControlType -eq 'Deny')
            $isAllow = ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Allow) -or ([string]$rule.AccessControlType -eq 'Allow')
            $isInheritOnly = (([int]$rule.PropagationFlags -band [int][Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0)

            if ($isTarget) {
                if (-not $ExactTrust -and ($isDeny -or ($isInheritOnly -and -not $includeInheritedTargets))) { continue }
            } else {
                if ($isDeny -or ($isInheritOnly -and -not $includeInheritedTargets)) { continue }
            }
            if (-not $isAllow -and -not $isDeny) {
                throw ('Protected path ' + $nodePath + ' has unsupported ACE type.')
            }

            $ruleSid = if ($rule.IdentityReference -is [string]) {
                $rule.IdentityReference
            } elseif ($null -ne $rule.IdentityReference) {
                [string]$rule.IdentityReference.Value
            } else {
                ''
            }
            if (-not $ruleSid) {
                throw ('Protected path ' + $nodePath + ' has unresolved SID.')
            }
            if ($allowedOwners.Contains($ruleSid)) { continue }

            [int64]$rightsVal = ([int64]$rule.FileSystemRights) -band 0xFFFFFFFFL
            if ($isTarget -and $readOnlySet.Contains($ruleSid)) {
                if ($isDeny) {
                    throw ('Protected path ' + $nodePath + ' has deny ACE for read-only SID ' + $ruleSid)
                }
                if (($rightsVal -band $modifyMask) -ne 0L) {
                    throw ('Protected path ' + $nodePath + ' grants unsafe modify access to read-only SID ' + $ruleSid)
                }
                continue
            }
            if ($isTarget -and $ExactTrust) {
                throw ('Protected path ' + $nodePath + ' grants unexpected access to ' + $ruleSid)
            }
            if (($rightsVal -band $deniedRights) -ne 0L) {
                throw ('Protected path ' + $nodePath + ' grants unsafe access to ' + $ruleSid)
            }
        }
    }
}

function Assert-TrustedProtectedPath {
    param(
        [Parameter(Mandatory)][string]$Path,
        [string[]]$ExtraTrustedSids = @(),
        [string[]]$ReadOnlyAllowedSids = @(),
        [switch]$ExpectContainer,
        [switch]$Private,
        [switch]$ExactTrust
    )
    if (-not $Path) {
        throw 'Protected path cannot be empty.'
    }
    $full = [IO.Path]::GetFullPath($Path)
    Assert-NoReparseAncestors -Path $full -Label $full
    $item = Get-Item -LiteralPath $full -Force -ErrorAction Stop
    if ($item.FullName -ine $full) {
        throw ('Protected path is not canonical: ' + $Path)
    }
    if ($ExpectContainer -and -not $item.PSIsContainer) {
        throw ('Protected container expected: ' + $full)
    }

    $ancestors = [System.Collections.Generic.List[string]]::new()
    $cursor = $full
    while ($cursor) {
        $ancestors.Add($cursor)
        $parent = Split-Path -Parent $cursor
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
    $ancestors.Reverse()

    $descriptors = [System.Collections.Generic.List[object]]::new()
    foreach ($nodePath in $ancestors) {
        $nodeItem = Get-Item -LiteralPath $nodePath -Force -ErrorAction Stop
        if ($nodeItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw ('Protected path or ancestor is a reparse point: ' + $nodePath)
        }
        $acl = Get-Acl -LiteralPath $nodePath -ErrorAction Stop
        $ownerSidObj = $acl.GetOwner([Security.Principal.SecurityIdentifier])
        $ownerSid = if ($ownerSidObj) { $ownerSidObj.Value } else { '' }
        $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        $descriptors.Add([pscustomobject]@{
            Path        = $nodePath
            IsContainer = [bool]$nodeItem.PSIsContainer
            OwnerSid    = $ownerSid
            AccessRules = $rules
        })
    }

    Test-TrustedAclDescriptors -Descriptors $descriptors.ToArray() -ExtraTrustedSids $ExtraTrustedSids `
        -ReadOnlyAllowedSids $ReadOnlyAllowedSids -Private:$Private -ExactTrust:$ExactTrust
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function ConvertTo-PsSingleQuoted {
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Value)
    return "'" + ($Value -replace "'", "''") + "'"
}

function ConvertTo-Win32Arg {
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Value)
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

function New-ElevatedBootstrapScript {
    param(
        [Parameter(Mandatory)][string]$TargetScriptPath,
        [Parameter(Mandatory)][string]$ExpectedSha256,
        [hashtable]$ForwardParams = @{}
    )
    if ($ExpectedSha256 -cnotmatch '^[A-Fa-f0-9]{64}$') {
        throw 'New-ElevatedBootstrapScript requires a 64-hex ExpectedSha256 pin.'
    }
    $pin = $ExpectedSha256.ToUpperInvariant()
    $pairs = [System.Collections.Generic.List[string]]::new()
    $pairs.Add('Action = ' + (ConvertTo-PsSingleQuoted ([string]$ForwardParams['Action'])))
    $pairs.Add('ElevatedAttempt = $true')
    $pairs.Add('ScriptPath = $p')
    $pairs.Add('SelfSha256 = ' + (ConvertTo-PsSingleQuoted $pin))
    foreach ($name in @('Tag', 'ActiveTag', 'Bundle', 'RuntimeArchive', 'ManifestSha256', 'LauncherSha256', 'ServiceControlSha256', 'CloseoutHelperSha256', 'Root', 'DataRoot')) {
        $val = [string]$ForwardParams[$name]
        if ($val) {
            $pairs.Add(($name + ' = ' + (ConvertTo-PsSingleQuoted $val)))
        }
    }
    if ($ForwardParams['Json']) {
        $pairs.Add('Json = $true')
    }
    $paramLiteral = '@{ ' + ($pairs -join '; ') + ' }'
    return (
        '$ErrorActionPreference = ''Stop''; ' +
        '$p = ' + (ConvertTo-PsSingleQuoted $TargetScriptPath) + '; ' +
        '$s = [IO.File]::ReadAllBytes($p); ' +
        '$h = [Security.Cryptography.SHA256]::Create(); ' +
        'try { $a = [BitConverter]::ToString($h.ComputeHash($s)).Replace(''' + '-' + ''','''').ToUpperInvariant() } finally { $h.Dispose() }; ' +
        'if ($a -cne ' + (ConvertTo-PsSingleQuoted $pin) + ') { throw ''Wrapper SHA-256 mismatch'' }; ' +
        '$forward = ' + $paramLiteral + '; ' +
        '& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($s).TrimStart([char]0xFEFF))) @forward'
    )
}

function Invoke-SingleUacElevation {
    if ($ElevatedAttempt) {
        throw 'Administrator (High IL) privilege is required and single-UAC elevation did not elevate.'
    }
    if (-not $EffectiveScriptPath -or -not (Test-Path -LiteralPath $EffectiveScriptPath -PathType Leaf)) {
        throw 'Cannot locate TeamUpOps.ps1 script path for verified elevation.'
    }
    if (-not $SelfSha256) {
        try {
            Assert-TrustedProtectedPath -Path $EffectiveScriptPath
        } catch {
            throw ('External -SelfSha256 pin is required when elevating from an unprotected path: ' + $_.Exception.Message)
        }
    }
    $selfData = Read-VerifiedFileBytes -Path $EffectiveScriptPath -ExpectedSha256 $SelfSha256 -Label 'TeamUpOps.ps1'
    $forward = @{
        Action               = $Action
        Tag                  = $Tag
        ActiveTag            = $ActiveTag
        Bundle               = $Bundle
        RuntimeArchive       = $RuntimeArchive
        ManifestSha256       = $ManifestSha256
        LauncherSha256       = $LauncherSha256
        ServiceControlSha256 = $ServiceControlSha256
        CloseoutHelperSha256 = $CloseoutHelperSha256
        Root                 = $Root
        DataRoot             = $DataRoot
        Json                 = [bool]$Json
    }
    $payload = New-ElevatedBootstrapScript -TargetScriptPath $selfData.Path -ExpectedSha256 $selfData.Sha256 -ForwardParams $forward
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($payload))
    $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (-not (Test-Path -LiteralPath $psExe -PathType Leaf)) {
        $psExe = Join-Path $PSHOME 'powershell.exe'
    }
    $proc = Start-Process -FilePath $psExe -Verb RunAs -ArgumentList @('-NoProfile', '-EncodedCommand', $encoded) -Wait -PassThru
    if ($null -eq $proc) {
        throw 'Single-UAC elevation was cancelled or failed to launch.'
    }
    exit $proc.ExitCode
}

function Resolve-ActiveProductionRoot {
    param(
        [string]$RequestedRoot,
        [string]$RequestedTag,
        [string]$BaseDir = ''
    )
    $searchRoots = if ($BaseDir) {
        if ($BaseDir -ieq $ProgramData) {
            Assert-SafeProgramData
        } else {
            Assert-NoReparseAncestors -Path $BaseDir -Label 'BaseDir'
        }
        @([IO.Path]::GetFullPath($BaseDir).TrimEnd('\'))
    } else {
        Get-TeamUpAllowedDataRoots
    }
    if ($RequestedRoot) {
        $full = [IO.Path]::GetFullPath($RequestedRoot).TrimEnd('\')
        $parent = (Split-Path -Parent $full).TrimEnd('\')
        if (-not ($searchRoots | Where-Object { $_ -ieq $parent }) -or
            (Split-Path -Leaf $full) -cnotmatch '^TeamUpR9SixProd-[a-f0-9]{8}$') {
            throw ('Invalid production root path: ' + $RequestedRoot)
        }
        if (Test-Path -LiteralPath $full) {
            Assert-NotReparsePoint -Path $full -Label 'Production root'
            return $full
        }
        return ''
    }
    if ($RequestedTag) {
        if ($RequestedTag -cnotmatch '^[a-f0-9]{8}$') {
            throw 'Tag must be 8 lowercase hexadecimal characters.'
        }
        $matchedRoots = [System.Collections.Generic.List[string]]::new()
        foreach ($dirRoot in $searchRoots) {
            $candidate = Join-Path $dirRoot ('TeamUpR9SixProd-' + $RequestedTag)
            if (Test-Path -LiteralPath $candidate) {
                Assert-NotReparsePoint -Path $candidate -Label 'Production root'
                $matchedRoots.Add($candidate)
            }
        }
        if ($matchedRoots.Count -gt 1) {
            throw ('Duplicate active deployments for tag ' + $RequestedTag + '; pass -Root explicitly: ' + ($matchedRoots -join ', '))
        }
        if ($matchedRoots.Count -eq 1) {
            return $matchedRoots[0]
        }
        return ''
    }
    $found = [System.Collections.Generic.List[object]]::new()
    foreach ($dirRoot in $searchRoots) {
        foreach ($entry in @(Get-ChildItem -LiteralPath $dirRoot -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -cmatch '^TeamUpR9SixProd-[a-f0-9]{8}$' -and
                -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
            })) {
            $found.Add($entry)
        }
    }
    $ordered = @($found | Sort-Object LastWriteTimeUtc -Descending)
    if ($ordered.Count -gt 1) {
        throw ('Multiple active TeamUpR9SixProd-* deployments found; pass -ActiveTag or -Root explicitly: ' +
            (($ordered | ForEach-Object { $_.FullName }) -join ', '))
    }
    if ($ordered.Count -eq 1) {
        return $ordered[0].FullName
    }
    return ''
}

function Resolve-ActionTargets {
    param(
        [Parameter(Mandatory)][string]$ActionName,
        [string]$RequestedRoot = '',
        [string]$RequestedActiveTag = '',
        [string]$RequestedTag = '',
        [string]$BaseDir = ''
    )
    if ($ActionName -in @('Install', 'Upgrade')) {
        $active = if ($ActionName -eq 'Install') {
            Resolve-ActiveProductionRoot -BaseDir $BaseDir
        } else {
            Resolve-ActiveProductionRoot -RequestedRoot $RequestedRoot -RequestedTag $RequestedActiveTag -BaseDir $BaseDir
        }
        return [pscustomobject]@{
            ActiveRoot = $active
            NewTag     = $RequestedTag
        }
    }
    $lookupTag = if ($RequestedActiveTag) { $RequestedActiveTag } else { $RequestedTag }
    $active = Resolve-ActiveProductionRoot -RequestedRoot $RequestedRoot -RequestedTag $lookupTag -BaseDir $BaseDir
    return [pscustomobject]@{
        ActiveRoot = $active
        NewTag     = ''
    }
}

function Get-UsedPilotTags {
    param(
        [string]$BaseDir = '',
        [string[]]$ExtraDirs = @(),
        [switch]$SkipSystemProbes
    )
    $scanRoots = [System.Collections.Generic.List[string]]::new()
    if ($BaseDir) {
        if ($BaseDir -ieq $ProgramData) {
            Assert-SafeProgramData
        } elseif (Test-Path -LiteralPath $BaseDir) {
            Assert-NoReparseAncestors -Path $BaseDir -Label 'BaseDir'
        }
        $scanRoots.Add($BaseDir)
    } else {
        foreach ($r in (Get-TeamUpAllowedDataRoots)) { $scanRoots.Add($r) }
    }
    foreach ($extra in @($ExtraDirs)) {
        if (-not [string]::IsNullOrWhiteSpace($extra) -and (Test-Path -LiteralPath $extra -PathType Container)) {
            $normExtra = [IO.Path]::GetFullPath($extra).TrimEnd('\')
            Assert-NoReparseAncestors -Path $normExtra -Label 'ExtraDataRoot'
            if (-not ($scanRoots | Where-Object { $_ -ieq $normExtra })) {
                $scanRoots.Add($normExtra)
            }
        }
    }
    $used = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($scanRoot in $scanRoots) {
        $dirs = Get-ChildItem -LiteralPath $scanRoot -Directory -Force -ErrorAction SilentlyContinue
        foreach ($dir in $dirs) {
            if ($dir.Name -match '^TeamUpR9Six(?:Prod|Test)(?:Prep)?-([a-fA-F0-9]{8})(?:-retired(?:-[^-]+)*)?$') {
                [void]$used.Add($Matches[1].ToLowerInvariant())
            }
        }
    }
    if (-not $SkipSystemProbes) {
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
    }
    return ,$used
}

function New-UniquePilotTag {
    param(
        [string]$PreferredTag = '',
        [string[]]$ExcludeTags = @(),
        [string]$BaseDir = '',
        [string[]]$ExtraDirs = @(),
        [switch]$SkipSystemProbes
    )
    $rawUsed = Get-UsedPilotTags -BaseDir $BaseDir -ExtraDirs $ExtraDirs -SkipSystemProbes:$SkipSystemProbes
    $used = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    if ($null -ne $rawUsed) {
        foreach ($item in $rawUsed) {
            if ($item) { [void]$used.Add(([string]$item).Trim().ToLowerInvariant()) }
        }
    }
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
        if ($cmdLower.Contains('desktop_supervisor.py')) {
            $component = 'desktop_supervisor'
            $phase = 'stop_plugin_components'
        } elseif ($cmdLower.Contains('headless_desktop.py')) {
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
    $isAdmin = Test-IsAdministrator
    $publicDir = Join-Path $DeploymentRoot 'public'
    $preloadDir = Join-Path $publicDir 'preload'
    $coordClient = Join-Path $publicDir 'coordinator-client.json'
    $coordOk = Test-Path -LiteralPath $coordClient -PathType Leaf
    $codexOk = $false
    $codexPrivateInaccessible = $false
    $codexPilotPath = Join-Path $DeploymentRoot 'signer-package\scripts\codex_final_pilot.py'
    try {
        if (Test-Path -LiteralPath $codexPilotPath -PathType Leaf) {
            $codexOk = $true
        } elseif (-not $isAdmin) {
            $codexPrivateInaccessible = $true
        }
    } catch {
        if (-not $isAdmin) {
            $codexPrivateInaccessible = $true
        }
    }
    $hostChecks = @{
        codex       = $codexOk
        antigravity = (Test-Path -LiteralPath (Join-Path $preloadDir 'teamupagr9pilot\manifest.json') -PathType Leaf) -or
                      (Test-Path -LiteralPath (Join-Path $preloadDir 'teamupagr9pilot\plugin.json') -PathType Leaf) -or
                      (Test-Path -LiteralPath (Join-Path $preloadDir 'teamupagr9pilot\package.json') -PathType Leaf)
        opencode    = (Test-Path -LiteralPath (Join-Path $preloadDir 'opencode-config.json') -PathType Leaf) -or
                      (Test-Path -LiteralPath (Join-Path $publicDir 'opencode-config.json') -PathType Leaf)
        kimicode    = (Test-Path -LiteralPath (Join-Path $preloadDir 'kimicode\kimi.plugin.json') -PathType Leaf)
        kimiwork    = (Test-Path -LiteralPath (Join-Path $preloadDir 'kimiwork\kimi.plugin.json') -PathType Leaf)
        dsh         = (Test-Path -LiteralPath (Join-Path $publicDir 'dsh-shared-config.json') -PathType Leaf)
    }
    foreach ($h in $hosts) {
        if ($h -eq 'codex' -and -not $hostChecks[$h] -and $codexPrivateInaccessible -and $coordOk) {
            $result[$h] = @{
                status          = 'unverified'
                reason          = 'Private signer-package is not readable at Medium IL; verify TeamUpSigner service or run elevated.'
                suggestedAction = 'none'
            }
        } elseif (-not $hostChecks[$h]) {
            $result[$h] = @{
                status          = 'missing'
                reason          = ($h + ' preloaded configuration artifact not present.')
                suggestedAction = ('Re-run Install with a pinned bundle to publish ' + $h + ' configuration.')
            }
        } elseif (-not $coordOk) {
            $result[$h] = @{
                status          = 'needs_attention'
                reason          = 'Coordinator client descriptor is missing.'
                suggestedAction = 'Verify public\coordinator-client.json or re-install.'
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

function Invoke-TeamUpAntigravityPlugin {
    param([string]$DeploymentRoot, [switch]$Repair)
    if (-not $DeploymentRoot) { return 'not_installed' }
    if ($Repair -and (Test-IsAdministrator)) {
        throw 'RepairAntigravityPlugin must run in the ordinary desktop PowerShell.'
    }
    $client = Join-Path $DeploymentRoot 'public\client'
    $python = Join-Path $client 'runtime\python.exe'
    $supervisor = Join-Path $client 'scripts\desktop_supervisor.py'
    try {
        Assert-TrustedProtectedPath -Path $python
        Assert-TrustedProtectedPath -Path $supervisor
        $switch = if ($Repair) { '--sync-antigravity-plugin' } else { '--check-antigravity-plugin' }
        $value = (& $python -I -S -B $supervisor --root $DeploymentRoot $switch | Out-String) | ConvertFrom-Json
        if ($value.status -cin @('current', 'updated', 'not_installed', 'antigravity_plugin_hooks_stale')) {
            return $value.status
        }
    } catch {}
    return 'antigravity_plugin_hooks_stale'
}

function Get-TeamUpStatusCard {
    param(
        [string]$DeploymentRoot,
        [object[]]$Processes = $null,
        [hashtable]$ServiceStatesOverride = $null,
        [string]$BoardListenerOverride = ''
    )
    $services = @('TeamUpCoordinator', 'TeamUpSigner')
    $svcStates = [ordered]@{}
    $allRunning = $true
    $anyPresent = $false
    foreach ($svcName in $services) {
        if ($null -ne $ServiceStatesOverride -and $ServiceStatesOverride.ContainsKey($svcName)) {
            $st = [string]$ServiceStatesOverride[$svcName]
            $svcStates[$svcName] = $st
            if ($st -ne 'Missing') { $anyPresent = $true }
            if ($st -ne 'Running') { $allRunning = $false }
        } else {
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
    }
    if ($null -ne $ServiceStatesOverride -and $ServiceStatesOverride.ContainsKey('TeamUpVerifier')) {
        $vst = [string]$ServiceStatesOverride['TeamUpVerifier']
        $svcStates['TeamUpVerifier'] = $vst
        if ($vst -ne 'Missing') {
            $anyPresent = $true
            if ($vst -ne 'Running') { $allRunning = $false }
        }
    } else {
        $vsvc = Get-Service -Name 'TeamUpVerifier' -ErrorAction SilentlyContinue
        if ($null -ne $vsvc) {
            $anyPresent = $true
            $svcStates['TeamUpVerifier'] = [string]$vsvc.Status
            if ($vsvc.Status -ne 'Running') { $allRunning = $false }
        } else {
            $svcStates['TeamUpVerifier'] = 'Missing'
        }
    }
    $verifierMarker = if ($DeploymentRoot) { Join-Path $DeploymentRoot 'public\verifier-required' } else { '' }
    if ($verifierMarker -and (Test-Path -LiteralPath $verifierMarker)) {
        try {
            Assert-TrustedProtectedPath -Path $verifierMarker
            if ([IO.File]::ReadAllText($verifierMarker) -cne 'TeamUpVerifier') { throw 'Invalid verifier marker' }
        } catch {
            $svcStates['TeamUpVerifier'] = 'Unverified'
        }
        if ($svcStates['TeamUpVerifier'] -ne 'Running') { $allRunning = $false }
    }
    if ($DeploymentRoot -and $null -eq $ServiceStatesOverride) {
        $expectedUnits = @(
            @{ Name='TeamUpCoordinator'; Package='package'; Worker='coordinator'; Account='teamup_coord' },
            @{ Name='TeamUpSigner'; Package='signer-package'; Worker='signer'; Account='teamup_signer' },
            @{ Name='TeamUpVerifier'; Package='verifier-package'; Worker='verifier'; Account='teamup_verifier' }
        )
        foreach ($unit in $expectedUnits) {
            if ($svcStates[$unit.Name] -eq 'Missing') { continue }
            try {
                $registered = Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $unit.Name)
                $pkgDir = Join-Path $DeploymentRoot $unit.Package
                $expectedImage = '"' + (Join-Path $pkgDir 'runtime\python.exe') + '" -I -S -B "' +
                    (Join-Path $pkgDir 'scripts\shared_service.py') + '" ' + $unit.Worker + ' --root "' + $DeploymentRoot + '"'
                if ($registered.ImagePath -ine $expectedImage -or $registered.ObjectName -notin @(
                    ('.\' + $unit.Account), ($env:COMPUTERNAME + '\' + $unit.Account))) {
                    $svcStates[$unit.Name] = 'IdentityMismatch'
                    $allRunning = $false
                }
            } catch {
                $svcStates[$unit.Name] = 'Unverified'
                $allRunning = $false
            }
        }
    }
    $observed = @(if ($null -ne $Processes) {
        $Processes
    } elseif ($DeploymentRoot) {
        Get-TeamUpLockHolders -DeploymentRoot $DeploymentRoot
    })
    $boardProcs = @($observed | Where-Object { $_.Component -eq 'kimi_board' })
    $boardListener = 'unverified'
    if ($boardProcs.Count -gt 0) {
        if ($BoardListenerOverride) {
            $boardListener = $BoardListenerOverride
        } else {
            $expectedPython = Join-Path $DeploymentRoot 'public\client\runtime\python.exe'
            $boardIds = @($boardProcs | Where-Object { $_.ExecutablePath -ieq $expectedPython } |
                ForEach-Object { [int]$_.ProcessId })
            $netstat = Join-Path $env:SystemRoot 'System32\netstat.exe'
            $tcpRows = @(& $netstat -ano -p TCP)
            if ($LASTEXITCODE -eq 0) {
                $boardListener = 'missing'
                foreach ($line in $tcpRows) {
                    if ($line -match '^\s*TCP\s+127\.0\.0\.1:8766\s+0\.0\.0\.0:0\s+\S+\s+([0-9]+)\s*$') {
                        $boardListener = if ($boardIds -contains [int]$Matches[1]) { 'verified' } else { 'foreign' }
                        break
                    }
                }
            }
        }
    }
    $runnerProcs = @($observed | Where-Object { $_.Component -eq 'headless_desktop' })
    $approvalProcs = @($observed | Where-Object { $_.Component -eq 'approval_window' })
    $runnerConfigured = $DeploymentRoot -and
        (Test-Path -LiteralPath (Join-Path $DeploymentRoot 'public\headless-runner.json') -PathType Leaf)
    $hostProcs = @($observed | Where-Object { $_.Component -in @('dsh_bridge', 'dsh_mcp', 'opencode_pipe', 'opencode_cli') })
    $healthyRuntimeComponents = @('service_worker', 'desktop_supervisor', 'kimi_board', 'headless_desktop', 'approval_window', 'dsh_bridge', 'dsh_mcp', 'opencode_pipe')
    $residualLocks = @(if ($allRunning) {
        $observed | Where-Object { $_.Component -notin $healthyRuntimeComponents }
    } else {
        $observed
    })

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
    } elseif (-not $DeploymentRoot -or 'Unverified' -in $svcStates.Values) {
        'unverified'
    } elseif (-not $allRunning) {
        'degraded'
    } elseif ($residualLocks.Count -gt 0) {
        'locked'
    } elseif ($hasHostIssue -or $boardProcs.Count -eq 0 -or $boardListener -in @('missing', 'foreign') -or
        ($runnerConfigured -and $runnerProcs.Count -eq 0)) {
        'action_required'
    } elseif ($approvalProcs.Count -eq 0 -or $boardListener -ne 'verified') {
        'unverified'
    } else {
        'healthy'
    }
    return [ordered]@{
        schema         = 'teamup.ops.status.v1'
        deploymentId   = $depId
        ledgerId       = $ledgerId
        root           = $DeploymentRoot
        servicesOk     = ([bool]$DeploymentRoot -and $anyPresent -and $allRunning)
        services       = $svcStates
        board          = [ordered]@{
            status = if ($boardProcs.Count -gt 0) { 'running' } else { 'stopped' }
            listener = $boardListener
            count  = $boardProcs.Count
            pids   = @($boardProcs | ForEach-Object { [int]$_.ProcessId })
        }
        desktopRunner  = [ordered]@{
            status = if ($runnerProcs.Count -gt 0) { 'running' } elseif ($runnerConfigured) { 'stopped' } else { 'not_configured' }
            count  = $runnerProcs.Count
            pids   = @($runnerProcs | ForEach-Object { [int]$_.ProcessId })
        }
        approvalWindow = [ordered]@{
            status = if ($approvalProcs.Count -gt 0) { 'running' } else { 'unverified' }
            count  = $approvalProcs.Count
            pids   = @($approvalProcs | ForEach-Object { [int]$_.ProcessId })
        }
        antigravityPlugin = if ($null -eq $ServiceStatesOverride) {
            Invoke-TeamUpAntigravityPlugin -DeploymentRoot $DeploymentRoot
        } else { 'unverified' }
        hostProcesses  = @($hostProcs | ForEach-Object {
            [ordered]@{
                pid       = [int]$_.ProcessId
                name      = [string]$_.Name
                component = [string]$_.Component
            }
        })
        handleEvidence = [ordered]@{
            measured = $false
            status   = 'unverified'
            method   = 'win32_process_cmdline_only'
            note     = 'Medium IL Status inspects SCM services and Win32_Process command lines only; open write-handle proof requires elevated seal/closeout.'
        }
        overallStatus  = $overall
        healthEvidence = if ($DeploymentRoot) { 'scm_registration_status_processes_and_listener' } else { 'unscoped_scm_status' }
        upgrade        = [ordered]@{
            state             = 'blocked'
            reason            = 'upgrade_same_ledger_required'
            rollbackAvailable = $false
        }
        hosts          = $hostSummary
        lockHolders    = @($residualLocks | ForEach-Object {
            [ordered]@{
                pid       = [int]$_.ProcessId
                name      = [string]$_.Name
                component = [string]$_.Component
                phase     = [string]$_.Phase
            }
        })
        lockCount      = $residualLocks.Count
        redacted       = $true
        displayMode    = 'medium_il_readonly'
    }
}

function Test-TeamUpDesktopPrincipalSid {
    param(
        [Parameter(Mandatory)][object]$Task,
        [Parameter(Mandatory)][string]$ExpectedSid
    )
    if ($ExpectedSid -cnotmatch '^S-1-5-21(?:-[0-9]+){4}$') {
        return $false
    }
    $rawXml = [string]$Task.Xml
    if ([string]::IsNullOrWhiteSpace($rawXml)) {
        return $false
    }
    try {
        $xmlSettings = New-Object System.Xml.XmlReaderSettings
        $xmlSettings.DtdProcessing = [System.Xml.DtdProcessing]::Prohibit
        $xmlSettings.XmlResolver = $null
        $sr = New-Object System.IO.StringReader($rawXml)
        $xr = [System.Xml.XmlReader]::Create($sr, $xmlSettings)
        try {
            $doc = New-Object System.Xml.XmlDocument
            $doc.XmlResolver = $null
            $doc.Load($xr)
        } finally {
            $xr.Dispose()
            $sr.Dispose()
        }
        $nsm = New-Object System.Xml.XmlNamespaceManager($doc.NameTable)
        $nsm.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
        $principals = @($doc.SelectNodes('/t:Task/t:Principals/t:Principal', $nsm))
        if ($principals.Count -ne 1) {
            return $false
        }
        $pNode = $principals[0]
        $uNode = $pNode.SelectSingleNode('t:UserId', $nsm)
        $lNode = $pNode.SelectSingleNode('t:LogonType', $nsm)
        $rNode = $pNode.SelectSingleNode('t:RunLevel', $nsm)
        if ($null -eq $uNode -or $null -eq $lNode) {
            return $false
        }
        if ([string]$uNode.InnerText -cne $ExpectedSid -or
            [string]$lNode.InnerText -cne 'InteractiveToken') {
            return $false
        }
        # Windows Task Scheduler omits optional <RunLevel> when default LeastPrivilege (0).
        if ($null -ne $rNode -and [string]$rNode.InnerText -cne 'LeastPrivilege') {
            return $false
        }
    } catch {
        return $false
    }
    if ($Task.Definition.Principal.RunLevel -ne 0 -or $Task.Definition.Principal.LogonType -ne 3) {
        return $false
    }
    $comUserId = [string]$Task.Definition.Principal.UserId
    if ([string]::IsNullOrWhiteSpace($comUserId)) {
        return $false
    }
    if ($comUserId -ceq $ExpectedSid) {
        return $true
    }
    try {
        $resolvedSid = (New-Object System.Security.Principal.NTAccount($comUserId)).Translate([System.Security.Principal.SecurityIdentifier]).Value
        return ($resolvedSid -ceq $ExpectedSid)
    } catch {
        return $false
    }
}

function Assert-ProductionDeploymentIdentity {
    param(
        [Parameter(Mandatory)][string]$DeploymentRoot,
        [switch]$RequireCurrentApprover
    )
    $rootFull = [IO.Path]::GetFullPath($DeploymentRoot).TrimEnd('\')
    $parentFull = (Split-Path -Parent $rootFull).TrimEnd('\')
    $allowedDataRoots = Get-TeamUpAllowedDataRoots
    if (-not ($allowedDataRoots | Where-Object { $_ -ieq $parentFull }) -or
        (Split-Path -Leaf $rootFull) -cnotmatch '^TeamUpR9SixProd-([a-f0-9]{8})$') {
        throw 'Refusing to operate on a non-production or out-of-scope directory.'
    }
    $tagPart = $Matches[1].ToLowerInvariant()

    $packageDir = Join-Path $rootFull 'package'
    $packageRuntimeDir = Join-Path $packageDir 'runtime'
    $pythonExe = Join-Path $packageRuntimeDir 'python.exe'
    $pilotHelper = Join-Path $packageDir 'scripts\six_host_shared_pilot.py'
    $signerPkgDir = Join-Path $rootFull 'signer-package'
    $signerPython = Join-Path $signerPkgDir 'runtime\python.exe'
    $approvalPkgDir = Join-Path $rootFull 'approval-package'
    $approvalPython = Join-Path $approvalPkgDir 'runtime\python.exe'
    $privateDir = Join-Path $rootFull 'private'
    $privateDeployment = Join-Path $privateDir 'deployment.json'
    $publicDir = Join-Path $rootFull 'public'
    $clientDir = Join-Path $publicDir 'client'
    $clientPython = Join-Path $clientDir 'runtime\python.exe'
    $serviceControl = Join-Path $clientDir 'scripts\TeamUpServiceControl.ps1'

    foreach ($reqDir in @($rootFull, $packageDir, $packageRuntimeDir, $signerPkgDir, $approvalPkgDir, $privateDir, $publicDir, $clientDir)) {
        if (-not (Test-Path -LiteralPath $reqDir -PathType Container)) {
            throw ('Protected deployment directory missing; refusing unsafe operation: ' + $reqDir)
        }
        Assert-TrustedProtectedPath -Path $reqDir -ExpectContainer
    }
    foreach ($reqFile in @($pythonExe, $pilotHelper, $serviceControl)) {
        if (-not (Test-Path -LiteralPath $reqFile -PathType Leaf)) {
            throw ('Protected deployment file missing; refusing unsafe operation: ' + $reqFile)
        }
        Assert-TrustedProtectedPath -Path $reqFile
    }
    if (-not (Test-Path -LiteralPath $privateDeployment -PathType Leaf)) {
        throw ('Protected private deployment.json missing: ' + $privateDeployment)
    }
    Assert-TrustedProtectedPath -Path $privateDeployment

    $depData = Read-VerifiedFileBytes -Path $privateDeployment -Label 'private\deployment.json'
    $d = [Text.Encoding]::UTF8.GetString($depData.Bytes).TrimStart([char]0xFEFF) | ConvertFrom-Json
    $expectedDepId = 'DEP-SIX-PROD-' + $tagPart
    $expectedPipe = '\\.\pipe\teamup-r9-six-' + $tagPart
    if ($d.production_mode -ne $true -or
        $d.deployment_id -cne $expectedDepId -or
        $d.ledger_instance_id -cne ('LEDGER-SIX-PROD-' + $tagPart) -or
        $d.coordinator_pipe -cne $expectedPipe -or
        [string]$d.service_sid -notmatch '^S-1-5-21(?:-[0-9]+){4}$' -or
        [string]$d.acceptor_client_sid -notmatch '^S-1-5-21(?:-[0-9]+){4}$' -or
        [string]$d.approval_client_sid -notmatch '^S-1-5-21(?:-[0-9]+){4}$') {
        throw 'Protected deployment identity metadata failed validation.'
    }
    Assert-TrustedProtectedPath -Path $privateDir -ExpectContainer -Private -ExactTrust -ReadOnlyAllowedSids @([string]$d.service_sid)
    Assert-TrustedProtectedPath -Path $privateDeployment -Private -ExactTrust -ReadOnlyAllowedSids @([string]$d.service_sid)
    if ($RequireCurrentApprover) {
        $who = [Security.Principal.WindowsIdentity]::GetCurrent()
        if ($null -eq $who -or $null -eq $who.User -or $d.approval_client_sid -cne $who.User.Value) {
            throw 'Current administrator SID does not match deployment approval_client_sid.'
        }
    }

    $scmUnits = @(
        @{ Name='TeamUpCoordinator'; Package='package'; Worker='coordinator'; Account='teamup_coord'; Optional=$false },
        @{ Name='TeamUpSigner'; Package='signer-package'; Worker='signer'; Account='teamup_signer'; Optional=$false },
        @{ Name='TeamUpVerifier'; Package='verifier-package'; Worker='verifier'; Account='teamup_verifier'; Optional=$true }
    )
    $existingServices = @()
    foreach ($unit in $scmUnits) {
        $svc = Get-Service -Name $unit.Name -ErrorAction SilentlyContinue
        if ($svc) {
            $svc.Dispose()
            $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Services\' + $unit.Name
            $registered = Get-ItemProperty -LiteralPath $regPath -ErrorAction Stop
            $pkgPath = Join-Path $rootFull $unit.Package
            $expectedImage = '"' + (Join-Path $pkgPath 'runtime\python.exe') + '" -I -S -B "' +
                (Join-Path $pkgPath 'scripts\shared_service.py') + '" ' + $unit.Worker + ' --root "' + $rootFull + '"'
            $expectedAccounts = @(('.\' + $unit.Account), ($env:COMPUTERNAME + '\' + $unit.Account))
            if ($registered.ImagePath -ine $expectedImage -or $expectedAccounts -notcontains $registered.ObjectName) {
                throw ('SCM registration does not match protected deployment root for ' + $unit.Name)
            }
            $existingServices += $unit.Name
        }
    }

    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    $taskFolder = $scheduler.GetFolder('\')
    $approvalTask = $taskFolder.GetTasks(1) | Where-Object { $_.Name -eq 'TeamUpApproval' }
    if ($approvalTask) {
        $actions = @($approvalTask.Definition.Actions)
        $expectedExec = Join-Path $approvalPkgDir 'runtime\python.exe'
        $expectedArgs = '-I -S -B "' + (Join-Path $approvalPkgDir 'scripts\approval_window.py') +
            '" --config-dir "' + $publicDir + '" window --same-desktop-high --detach-console'
        if ($actions.Count -ne 1 -or
            [string]$actions[0].Path -ine $expectedExec -or
            [string]$actions[0].Arguments -ine $expectedArgs) {
            throw 'TeamUpApproval task does not match protected deployment root.'
        }
    }

    $desktopTask = $taskFolder.GetTasks(1) | Where-Object { $_.Name -eq 'TeamUpDesktop' }
    if ($desktopTask) {
        $dActions = @($desktopTask.Definition.Actions)
        $dPrincipal = $desktopTask.Definition.Principal
        $expectedDesktopArgs = '-I -S -B "' + (Join-Path (Join-Path $publicDir 'client') 'scripts\desktop_supervisor.py') +
            '" --root "' + $rootFull + '"'
        if ($dActions.Count -ne 1 -or
            $dPrincipal.RunLevel -ne 0 -or
            $dPrincipal.LogonType -ne 3 -or
            -not (Test-TeamUpDesktopPrincipalSid -Task $desktopTask -ExpectedSid ([string]$d.approval_client_sid)) -or
            [string]$dActions[0].Path -ine $clientPython -or
            [string]$dActions[0].Arguments -ine $expectedDesktopArgs) {
            throw 'TeamUpDesktop task does not match protected deployment root.'
        }
    }

    $acctSpecs = @(
        @{ Name='teamup_coord'; ExpectedSid=[string]$d.service_sid },
        @{ Name='teamup_signer'; ExpectedSid=[string]$d.acceptor_client_sid }
    )
    if ($d.PSObject.Properties['verifier_client_sid'] -and [string]$d.verifier_client_sid) {
        if ([string]$d.verifier_client_sid -notmatch '^S-1-5-21(?:-[0-9]+){4}$') {
            throw 'Protected deployment verifier_client_sid metadata failed validation.'
        }
        $acctSpecs += @{ Name='teamup_verifier'; ExpectedSid=[string]$d.verifier_client_sid }
    }
    $localAccounts = @()
    foreach ($spec in $acctSpecs) {
        $acct = Get-LocalUser -Name $spec.Name -ErrorAction SilentlyContinue
        if ($acct) {
            if ($acct.Sid.Value -cne $spec.ExpectedSid) {
                throw ('Local service account SID mismatch for ' + $spec.Name)
            }
            $localAccounts += $acct
        }
    }

    return [pscustomobject]@{
        RootFull           = $rootFull
        Tag                = $tagPart
        Deployment         = $d
        PackageDir         = $packageDir
        PythonExe          = $pythonExe
        PilotHelper        = $pilotHelper
        PrivateDir         = $privateDir
        PublicDir          = $publicDir
        ServiceControlPath = $serviceControl
        ExistingServices   = $existingServices
        TaskFolder         = $taskFolder
        ApprovalTask       = $approvalTask
        DesktopTask        = $desktopTask
        LocalAccounts      = $localAccounts
        AllowedExePaths    = @($clientPython, $pythonExe, $signerPython, $approvalPython)
        AllowedOwnerSids   = @([string]$d.approval_client_sid, [string]$d.service_sid, [string]$d.acceptor_client_sid)
    }
}

function Stop-VerifiedDeploymentProcesses {
    param(
        [Parameter(Mandatory)][object]$Identity,
        [Parameter(Mandatory)][string[]]$AllowedPhases,
        [switch]$IgnoreMissing
    )
    $exeAllow = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($ep in $Identity.AllowedExePaths) {
        if ($ep) { [void]$exeAllow.Add([IO.Path]::GetFullPath($ep)) }
    }
    $sidAllow = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($s in $Identity.AllowedOwnerSids) {
        if ($s) { [void]$sidAllow.Add($s) }
    }

    if (-not ('TeamUpRetireProcess' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class TeamUpRetireProcess {
    [DllImport("kernel32", SetLastError=true)]
    private static extern bool TerminateProcess(IntPtr process, uint status);
    [DllImport("kernel32", SetLastError=true)]
    private static extern uint WaitForSingleObject(IntPtr process, uint milliseconds);
    public static void Stop(IntPtr process) {
        if (WaitForSingleObject(process, 0) == 0) return;
        if (!TerminateProcess(process, 1)) {
            int error = Marshal.GetLastWin32Error();
            if (WaitForSingleObject(process, 0) != 0) throw new Win32Exception(error);
        }
        if (WaitForSingleObject(process, 5000) != 0)
            throw new InvalidOperationException("Deployment process exit is unconfirmed.");
    }
}
'@
    }
    $holders = @(Get-TeamUpLockHolders -DeploymentRoot $Identity.RootFull | Where-Object { $AllowedPhases -contains $_.Phase })
    if ($holders.Count -eq 0) { return }
    $cimByPid = @{}
    foreach ($cim in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        if ($null -ne $cim) { $cimByPid[[int]$cim.ProcessId] = $cim }
    }
    foreach ($holder in $holders) {
        if ($holder.ProcessId -eq $PID) { continue }
        $cim = $cimByPid[[int]$holder.ProcessId]
        if ($null -eq $cim) { continue }
        $exe = [string]$cim.ExecutablePath
        if (-not $exe -or -not $exeAllow.Contains([IO.Path]::GetFullPath($exe))) {
            throw ('Refusing to terminate process outside protected deployment executables: PID ' + $holder.ProcessId)
        }
        $ownerResult = Invoke-CimMethod -InputObject $cim -MethodName GetOwnerSid -ErrorAction Stop
        $ownerSid = [string]$ownerResult.Sid
        if ($ownerResult.ReturnValue -ne 0 -or -not $sidAllow.Contains($ownerSid)) {
            throw ('Process owner SID does not belong to deployment: PID ' + $holder.ProcessId)
        }
        $proc = Get-Process -Id $holder.ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $proc) { continue }
        try {
            $openedHandle = $proc.Handle
            if ($proc.Path -ine $exe -or
                $proc.SessionId -ne [int]$cim.SessionId -or
                [Math]::Abs(($proc.StartTime - $cim.CreationDate).TotalMilliseconds) -gt 1) {
                throw ('Live process identity drift detected for PID ' + $holder.ProcessId)
            }
            if ($SystemExcludedNames -contains ($proc.ProcessName + '.exe').ToLowerInvariant()) { continue }
            [TeamUpRetireProcess]::Stop($openedHandle)
        } catch {
            if (-not $IgnoreMissing) { throw }
            Write-Warning ('Process cleanup warning: ' + $_.Exception.Message)
        } finally {
            $proc.Dispose()
        }
    }
}

function Invoke-TeamUpRetire {
    param([Parameter(Mandatory)][string]$DeploymentRoot)
    if (-not (Test-IsAdministrator)) {
        throw 'Retire requires Administrator (High IL) privilege.'
    }
    $id = Assert-ProductionDeploymentIdentity -DeploymentRoot $DeploymentRoot -RequireCurrentApprover
    $rootFull = $id.RootFull
    $publicDir = $id.PublicDir
    $privateDir = $id.PrivateDir
    $d = $id.Deployment
    function Assert-RetirementQueueClear {
        $queueRaw = (& $id.PythonExe -I -S -B $id.PilotHelper retire-check --config-dir $privateDir | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Retirement blocked by active work, approved queued drafts, or unverified ledger.' }
        $queue = $queueRaw | ConvertFrom-Json
        if ($queue.ok -ne $true -or $queue.state.retirementQueueClear -ne $true) {
            throw 'The protected ledger did not confirm the retirement queue is clear.'
        }
    }
    if ($CloseoutHelperSha256) {
        $null = Read-VerifiedFileBytes -Path $id.PilotHelper -ExpectedSha256 $CloseoutHelperSha256 -Label 'six_host_shared_pilot.py'
    }
    Assert-RetirementQueueClear

    $dshConfigPath = Join-Path $publicDir 'dsh-shared-config.json'
    if (Test-Path -LiteralPath $dshConfigPath -PathType Leaf) {
        Assert-TrustedProtectedPath -Path $dshConfigPath
        $bridgeCfgData = Read-VerifiedFileBytes -Path $dshConfigPath -Label 'public\dsh-shared-config.json'
        $bridgeCfg = [Text.Encoding]::UTF8.GetString($bridgeCfgData.Bytes).TrimStart([char]0xFEFF) | ConvertFrom-Json
        $oldPort = $bridgeCfg.bridge.port -as [int]
        if ($oldPort -ge 1 -and $oldPort -le 65535) {
            $netstat = Join-Path $env:SystemRoot 'System32\netstat.exe'
            $listener = '^\s*TCP\s+127\.0\.0\.1:' + $oldPort + '\s+0\.0\.0\.0:0\s+\S+\s+\d+\s*$'
            $listeners = @(& $netstat -ano -p TCP)
            if ($LASTEXITCODE -ne 0) {
                throw 'Unable to inspect DSH bridge listener state.'
            }
            if ($listeners | Where-Object { $_ -match $listener }) {
                throw ('Disable trisession-dsh-shared-' + $id.Tag + ' in DSH before retiring.')
            }
        }
    }

    # Phase 1: stop desktop supervisor/task first so children cannot respawn, then stop plugin/desktop components
    $supScript = Join-Path (Join-Path $publicDir 'client') 'scripts\desktop_supervisor.py'
    $cliPy = Join-Path (Join-Path $publicDir 'client') 'runtime\python.exe'
    if ((Test-Path -LiteralPath $supScript -PathType Leaf) -and (Test-Path -LiteralPath $cliPy -PathType Leaf)) {
        try { & $cliPy -I -S -B $supScript --root $rootFull --signal-stop | Out-Null } catch {}
        $global:LASTEXITCODE = 0
    }
    if ($id.DesktopTask -and $id.DesktopTask.State -in @(2, 4)) {
        try { $id.DesktopTask.Stop(0) } catch {}
    }
    $bridgeRuntimeDir = Join-Path $publicDir 'dsh-runtime'
    $bridgeStopSignal = Join-Path $bridgeRuntimeDir 'stop'
    Assert-NotReparsePoint -Path $bridgeRuntimeDir -Label 'public\dsh-runtime'
    Assert-NotReparsePoint -Path $bridgeStopSignal -Label 'public\dsh-runtime\stop'
    if (Test-Path -LiteralPath $bridgeRuntimeDir -PathType Container) {
        if (-not (Test-Path -LiteralPath $bridgeStopSignal)) {
            [IO.File]::WriteAllText($bridgeStopSignal, '')
        }
    }
    Stop-VerifiedDeploymentProcesses -Identity $id -AllowedPhases @('stop_plugin_components')

    # Phase 2: stop_services via single-read verified-bytes TeamUpServiceControl (CleanStop enforced)
    $ctlData = Read-VerifiedFileBytes -Path $id.ServiceControlPath -ExpectedSha256 $ServiceControlSha256 -Label 'TeamUpServiceControl.ps1'
    if ($id.ExistingServices.Count -gt 0) {
        & ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($ctlData.Bytes).TrimStart([char]0xFEFF))) -Action Stop -Root $rootFull
        if ($LASTEXITCODE -ne 0) {
            throw ('TeamUpServiceControl Stop failed with exit code ' + $LASTEXITCODE)
        }
    }
    if ([IO.Directory]::GetFiles('\\.\pipe\') -contains $d.coordinator_pipe) {
        throw 'Coordinator named pipe is still present after stopping services.'
    }

    # Phase 3: stop remaining verified child processes & confirm zero remaining deployment lock holders
    Stop-VerifiedDeploymentProcesses -Identity $id -AllowedPhases @('stop_plugin_components', 'stop_child_pids')
    $postStopLocks = @(Get-TeamUpLockHolders -DeploymentRoot $rootFull | Where-Object { $_.ProcessId -ne $PID })
    if ($postStopLocks.Count -gt 0) {
        throw ('Deployment still has active lock holders after stop phases: ' + (($postStopLocks | ForEach-Object { $_.ProcessId }) -join ','))
    }

    # Phase 4: seal_worktrees — verify helper hash if pinned, require explicit ok=true + writeAccessRevoked=true + zero open write handles
    if ($CloseoutHelperSha256) {
        $null = Read-VerifiedFileBytes -Path $id.PilotHelper -ExpectedSha256 $CloseoutHelperSha256 -Label 'six_host_shared_pilot.py'
    }
    $sealRaw = (& $id.PythonExe -I -S -B $id.PilotHelper closeout-seal --config-dir $privateDir | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw ('Protected worktree closeout-seal failed with exit code ' + $LASTEXITCODE)
    }
    $sealObj = $sealRaw | ConvertFrom-Json
    $unrevokedWorktrees = @()
    if ($null -ne $sealObj -and $null -ne $sealObj.state -and $null -ne $sealObj.state.worktrees) {
        $unrevokedWorktrees = @($sealObj.state.worktrees | Where-Object {
            $_.newWritesRevoked -ne $true -or $_.noOpenWriteHandles -ne $true
        })
    }
    if ($null -eq $sealObj -or $sealObj.ok -ne $true -or
        $null -eq $sealObj.state -or $sealObj.state.writeAccessRevoked -ne $true -or
        $unrevokedWorktrees.Count -ne 0) {
        throw 'Protected closeout-seal did not confirm writeAccessRevoked=true; aborting retire.'
    }
    if ([IO.Directory]::GetFiles('\\.\pipe\') -contains $d.coordinator_pipe) {
        throw 'Coordinator named pipe remains active after closeout-seal.'
    }

    Assert-RetirementQueueClear
    # Phase 5: unregister task, delete verified SCM services, delete accounts strictly by SID, and archive root
    if ($id.ApprovalTask) {
        $id.TaskFolder.DeleteTask('TeamUpApproval', 0)
    }
    if ($id.DesktopTask) {
        try { $id.DesktopTask.Stop(0) } catch {}
        $id.TaskFolder.DeleteTask('TeamUpDesktop', 0)
    }
    $sc = Join-Path $env:SystemRoot 'System32\sc.exe'
    foreach ($svcName in @('TeamUpVerifier', 'TeamUpSigner', 'TeamUpCoordinator')) {
        $svcCheck = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($svcCheck) {
            try {
                if ($svcCheck.Status -ne 'Stopped') {
                    throw ('Refusing to delete active SCM service: ' + $svcName)
                }
            } finally {
                $svcCheck.Dispose()
            }
            & $sc delete $svcName | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw ('Failed to delete SCM service ' + $svcName + ' (exit ' + $LASTEXITCODE + ')')
            }
        }
    }
    $usersDir = Join-Path $env:SystemDrive 'Users'
    foreach ($acct in $id.LocalAccounts) {
        Disable-LocalUser -SID $acct.Sid -ErrorAction Stop
        Remove-LocalUser -SID $acct.Sid -ErrorAction Stop
        try {
            $prof = Get-CimInstance -ClassName Win32_UserProfile -Filter ("SID='" + $acct.Sid + "'") -ErrorAction SilentlyContinue
            if ($prof -and -not $prof.Special -and $prof.LocalPath -and
                ((Split-Path -Parent $prof.LocalPath) -ieq $usersDir) -and
                ((Split-Path -Leaf $prof.LocalPath) -imatch '^teamup_(coord|signer|verifier)(\.|$)')) {
                if ($prof.Loaded) {
                    Write-Warning ('Retired service profile for ' + $acct.Sid + ' is still loaded by ProfSvc and will be swept on the next retire after reboot.')
                } else {
                    Assert-NotReparsePoint -Path $prof.LocalPath -Label $prof.LocalPath
                    Remove-CimInstance -InputObject $prof -ErrorAction Stop
                }
            }
        } catch {
            Write-Warning ('Retired service profile cleanup skipped for ' + $acct.Sid + ': ' + $_.Exception.Message)
        }
    }
    try {
        $liveLocalSids = @((Get-LocalUser -ErrorAction SilentlyContinue) | ForEach-Object { $_.SID.Value })
        $orphanProfiles = @(Get-CimInstance -ClassName Win32_UserProfile -ErrorAction SilentlyContinue | Where-Object {
            -not $_.Special -and -not $_.Loaded -and $_.LocalPath -and
            ((Split-Path -Parent $_.LocalPath) -ieq $usersDir) -and
            ((Split-Path -Leaf $_.LocalPath) -imatch '^teamup_(coord|signer|verifier)(\.|$)') -and
            ($liveLocalSids -notcontains $_.SID)
        })
        foreach ($orphan in $orphanProfiles) {
            try {
                Assert-NotReparsePoint -Path $orphan.LocalPath -Label $orphan.LocalPath
                Remove-CimInstance -InputObject $orphan -ErrorAction Stop
            } catch {
                Write-Warning ('Orphaned service profile cleanup skipped for ' + $orphan.LocalPath + ': ' + $_.Exception.Message)
            }
        }
    } catch {
        Write-Warning ('Orphaned service profile sweep skipped: ' + $_.Exception.Message)
    }

    Assert-NotReparsePoint -Path $rootFull -Label $rootFull
    $parentDir = Split-Path -Parent $rootFull
    $retiredName = (Split-Path -Leaf $rootFull) + '-retired'
    $retiredPath = Join-Path $parentDir $retiredName
    if (Test-Path -LiteralPath $retiredPath) {
        $stamp = [DateTime]::UtcNow.ToString('yyyyMMddHHmmss')
        $retiredName = (Split-Path -Leaf $rootFull) + '-retired-' + $stamp
        $retiredPath = Join-Path $parentDir $retiredName
    }
    # Desktop-local Antigravity launchers degrade safely when these target paths disappear.
    Rename-Item -LiteralPath $rootFull -NewName $retiredName -ErrorAction Stop
    Write-Output ('Retired deployment ' + $rootFull + ' -> ' + $retiredPath)
}

function Test-TeamUpInstallPrerequisites {
    param(
        [string]$BundlePath,
        [string]$RuntimeArchivePath,
        [string]$ExpectedManifestSha256,
        [string]$ExpectedLauncherSha256
    )
    if ($ExpectedManifestSha256 -cnotmatch '^[A-Fa-f0-9]{64}$' -or
        $ExpectedLauncherSha256 -cnotmatch '^[A-Fa-f0-9]{64}$') {
        throw 'External -ManifestSha256 and -LauncherSha256 pins are required.'
    }
    if (-not $BundlePath -or -not (Test-Path -LiteralPath $BundlePath -PathType Container)) {
        throw 'Valid -Bundle directory is required for Install/Upgrade.'
    }
    Assert-NoReparseAncestors -Path $BundlePath -Label 'Bundle'
    $manifestPath = Join-Path $BundlePath 'manifest.json'
    $launcher = Join-Path $BundlePath 'Start-SixHostSharedPilot.ps1'
    if (-not $RuntimeArchivePath -or -not (Test-Path -LiteralPath $RuntimeArchivePath -PathType Leaf)) {
        throw ('Runtime archive not found: ' + $RuntimeArchivePath)
    }
    Assert-NoReparseAncestors -Path $RuntimeArchivePath -Label 'RuntimeArchive'

    $manifestData = Read-VerifiedFileBytes -Path $manifestPath -ExpectedSha256 $ExpectedManifestSha256 -Label 'manifest.json'
    $launcherData = Read-VerifiedFileBytes -Path $launcher -ExpectedSha256 $ExpectedLauncherSha256 -Label 'Start-SixHostSharedPilot.ps1'
    $manifestText = [Text.Encoding]::UTF8.GetString($manifestData.Bytes).TrimStart([char]0xFEFF)
    $launcherText = [Text.Encoding]::UTF8.GetString($launcherData.Bytes).TrimStart([char]0xFEFF)
    $manifestObj = $manifestText | ConvertFrom-Json
    if ($manifestObj.production -ne $true -or [string]$manifestObj.tag -cnotmatch '^[a-f0-9]{8}$') {
        throw 'Production manifest must set production=true and an 8-hex lowercase tag.'
    }
    return [pscustomobject]@{
        ManifestPath = $manifestData.Path
        ManifestHash = $manifestData.Sha256
        LauncherHash = $launcherData.Sha256
        ManifestObj  = $manifestObj
        Launcher     = $launcherData.Path
        LauncherText = $launcherText
    }
}

function Invoke-TeamUpInstall {
    param(
        [string]$RequestedTag,
        [string]$BundlePath,
        [string]$ExpectedManifestSha256,
        [string]$ExpectedLauncherSha256,
        [string[]]$ExcludeTags = @()
    )
    if (-not (Test-IsAdministrator)) {
        throw 'Install requires Administrator (High IL) privilege.'
    }
    $prereq = Test-TeamUpInstallPrerequisites -BundlePath $BundlePath -RuntimeArchivePath $RuntimeArchive `
        -ExpectedManifestSha256 $ExpectedManifestSha256 -ExpectedLauncherSha256 $ExpectedLauncherSha256
    $manifestTag = ([string]$prereq.ManifestObj.tag).Trim().ToLowerInvariant()
    if ($RequestedTag -and $RequestedTag.Trim().ToLowerInvariant() -cne $manifestTag) {
        throw 'Requested -Tag does not match pinned manifest tag.'
    }
    if ($ExcludeTags -contains $manifestTag) {
        throw ('Pinned manifest tag ' + $manifestTag + ' collides with retired deployment; provide a fresh bundle.')
    }
    $extraTagDirs = if ($DataRoot) { @($DataRoot) } else { @() }
    $allocated = New-UniquePilotTag -PreferredTag $manifestTag -ExcludeTags $ExcludeTags -ExtraDirs $extraTagDirs
    if ($allocated -cne $manifestTag) {
        throw ('Pinned manifest tag ' + $manifestTag + ' is already in use; supply a fresh candidate bundle.')
    }
    $installParams = @{
        Tag               = $manifestTag
        Bundle            = $BundlePath
        ManifestSha256    = $prereq.ManifestHash
        RuntimeArchive    = $RuntimeArchive
        InstallProduction = $true
    }
    if ($DataRoot) {
        $installParams['DataRoot'] = $DataRoot
    }
    & ([scriptblock]::Create($prereq.LauncherText)) @installParams
    if ($LASTEXITCODE -ne 0) {
        throw ('Start-SixHostSharedPilot.ps1 failed with exit code ' + $LASTEXITCODE)
    }
}

function Invoke-TeamUpHeal {
    param([string]$DeploymentRoot)
    if (-not $DeploymentRoot) { throw 'Heal requires an active TeamUpR9SixProd-* deployment.' }
    if (-not (Test-IsAdministrator)) { throw 'Heal requires Administrator (High IL) privilege.' }
    Assert-SafeProgramData
    Assert-NoReparseAncestors -Path $DeploymentRoot -Label $DeploymentRoot
    $identity = Assert-ProductionDeploymentIdentity -DeploymentRoot $DeploymentRoot
    $required = @('TeamUpCoordinator', 'TeamUpSigner')
    if ($identity.Deployment.verifier_client_sid) { $required += 'TeamUpVerifier' }
    foreach ($name in $required) {
        if ($identity.ExistingServices -notcontains $name) {
            throw ('Heal cannot verify a required SCM registration for ' + $name)
        }
    }
    $restarted = [System.Collections.Generic.List[string]]::new()
    $scExe = Join-Path $env:SystemRoot 'System32\sc.exe'
    foreach ($svcName in $identity.ExistingServices) {
        $svc = Get-Service -Name $svcName
        try {
            if ($svc.Status -eq 'Stopped') {
                & $scExe start $svcName | Out-Null
                if ($LASTEXITCODE -ne 0) { throw ("Heal failed to start service $svcName (exit $LASTEXITCODE)") }
                $svc.WaitForStatus([System.ServiceProcess.ServiceControllerStatus]::Running, [TimeSpan]::FromSeconds(45))
                $restarted.Add($svcName)
            } elseif ($svc.Status -ne 'Running') {
                throw ('Heal found an SCM state change in progress for ' + $svcName)
            }
        } finally { $svc.Dispose() }
    }
    $null = Assert-ProductionDeploymentIdentity -DeploymentRoot $DeploymentRoot
    $card = Get-TeamUpStatusCard -DeploymentRoot $DeploymentRoot
    if (-not $card.servicesOk) { throw 'Heal SCM readback did not confirm the required services are running.' }
    [ordered]@{
        scmRunning = $true
        restarted = @($restarted.ToArray())
        overallStatus = $card.overallStatus
        desktopBoard = $card.board.status
        boardListener = $card.board.listener
        desktopRunner = $card.desktopRunner.status
        approvalWindow = $card.approvalWindow.status
        healthEvidence = $card.healthEvidence
        handleEvidence = $card.handleEvidence
    } | ConvertTo-Json -Depth 5
}

$targets = Resolve-ActionTargets -ActionName $Action -RequestedRoot $Root -RequestedActiveTag $ActiveTag -RequestedTag $Tag
$activeRoot = $targets.ActiveRoot
$newTagArg = $targets.NewTag

if ($Action -eq 'Install') {
    if ($activeRoot) {
        throw ('Active production deployment already exists at ' + $activeRoot + '. Install applies only to a fresh host.')
    }
    $null = Test-TeamUpInstallPrerequisites -BundlePath $Bundle -RuntimeArchivePath $RuntimeArchive `
        -ExpectedManifestSha256 $ManifestSha256 -ExpectedLauncherSha256 $LauncherSha256
}
if ($Action -in @('Retire', 'Heal', 'RepairAntigravityPlugin') -and -not $activeRoot) {
    throw ($Action + ' requires an active TeamUpR9SixProd-* deployment.')
}
$adminRequiredActions = @('Install', 'Retire', 'Heal')
if (($adminRequiredActions -contains $Action) -and -not (Test-IsAdministrator)) {
    Invoke-SingleUacElevation
}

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
        $svcCtrl = Join-Path $activeRoot 'public\client\scripts\TeamUpServiceControl.ps1'
        Assert-TrustedProtectedPath -Path $svcCtrl
        $ctlData = Read-VerifiedFileBytes -Path $svcCtrl -ExpectedSha256 $ServiceControlSha256 -Label 'TeamUpServiceControl.ps1'
        & ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($ctlData.Bytes).TrimStart([char]0xFEFF))) -Action Start -Root $activeRoot
    }
    'Stop' {
        if (-not $activeRoot) { throw 'No active TeamUpR9SixProd-* deployment found.' }
        $svcCtrl = Join-Path $activeRoot 'public\client\scripts\TeamUpServiceControl.ps1'
        Assert-TrustedProtectedPath -Path $svcCtrl
        $ctlData = Read-VerifiedFileBytes -Path $svcCtrl -ExpectedSha256 $ServiceControlSha256 -Label 'TeamUpServiceControl.ps1'
        & ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($ctlData.Bytes).TrimStart([char]0xFEFF))) -Action Stop -Root $activeRoot
    }
    'Retire' {
        Invoke-TeamUpRetire -DeploymentRoot $activeRoot
    }
    'Install' {
        Invoke-TeamUpInstall -RequestedTag $newTagArg -BundlePath $Bundle `
            -ExpectedManifestSha256 $ManifestSha256 -ExpectedLauncherSha256 $LauncherSha256
    }
    'Heal' {
        Invoke-TeamUpHeal -DeploymentRoot $activeRoot
    }
    'RepairAntigravityPlugin' {
        $state = Invoke-TeamUpAntigravityPlugin -DeploymentRoot $activeRoot -Repair
        [pscustomobject]@{status=$state} | ConvertTo-Json -Compress
        if ($state -eq 'antigravity_plugin_hooks_stale') { exit 1 }
    }
}
