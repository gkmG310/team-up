# Start one isolated shared pilot from the original elevated desktop.
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{8}\z')][string]$Tag,
    [Parameter(Mandatory)][string]$Bundle,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}\z')][string]$ManifestSha256,
    [string]$RuntimeArchive = 'C:\ProgramData\TeamUpR9Pilot-7e8d3a41\runtime.zip',
    [string]$DataRoot = '',
    [switch]$ValidateOnly,
    [switch]$InstallProduction
)

$ErrorActionPreference = 'Stop'
$adminSid = 'S-1-5-32-544'
$systemSid = 'S-1-5-18'
$trustedInstallerSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$desktopSid = $identity.User.Value
$desktopSession = [Diagnostics.Process]::GetCurrentProcess().SessionId
$commonData = [IO.Path]::GetFullPath([Environment]::GetFolderPath('CommonApplicationData')).TrimEnd('\')

function Get-CanonicalFinalDirectoryPath([string]$Path) {
    if (-not ('TeamUpPathCanonV1' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class TeamUpPathCanonV1 {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateFileW(string name, uint access, uint share, IntPtr sa, uint disp, uint flags, IntPtr tmpl);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFinalPathNameByHandleW(IntPtr handle, StringBuilder buf, uint len, uint flags);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr handle);
    public static string Resolve(string path) {
        IntPtr h = CreateFileW(path, 0, 7, IntPtr.Zero, 3, 0x02000000, IntPtr.Zero);
        if (h == IntPtr.Zero || h == new IntPtr(-1)) return null;
        try {
            var sb = new StringBuilder(32768);
            uint n = GetFinalPathNameByHandleW(h, sb, (uint)sb.Capacity, 0);
            if (n == 0 || n >= sb.Capacity) return null;
            string s = sb.ToString();
            if (s.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) return null;
            if (s.StartsWith(@"\\?\", StringComparison.Ordinal)) s = s.Substring(4);
            return s.TrimEnd('\\');
        } finally { CloseHandle(h); }
    }
}
'@
    }
    return [TeamUpPathCanonV1]::Resolve($Path)
}

function Test-ProtectedDataRootCandidate([string]$Candidate) {
    if ([string]::IsNullOrWhiteSpace($Candidate)) { return $null }
    $trimmed = $Candidate.Trim().TrimEnd('\', '/')
    if ($trimmed -notmatch '^[A-Za-z]:\\[^<>:"/|?*\x00-\x1f]+$' -or ($trimmed -split '[\\/]') -contains '..') {
        return $null
    }
    $full = [IO.Path]::GetFullPath($trimmed).TrimEnd('\')
    if ($full -ine $trimmed) { return $null }
    $anchor = [IO.Path]::GetPathRoot($full)
    try {
        $drv = [IO.DriveInfo]::new($anchor)
        if ($drv.DriveType -ne [IO.DriveType]::Fixed -or $drv.DriveFormat -ine 'NTFS') { return $null }
    } catch { return $null }
    if (-not (Test-Path -LiteralPath $full -PathType Container)) { return $null }
    # Resolve via GetFinalPathNameByHandleW to reject subst/8.3/reparse and capture exact NTFS casing.
    $canon = Get-CanonicalFinalDirectoryPath $full
    if (-not $canon -or $canon -ine $full) { return $null }
    $ancestors = [System.Collections.Generic.List[string]]::new()
    $cursor = $canon
    while ($cursor) {
        $ancestors.Add($cursor)
        $parent = Split-Path -Parent $cursor
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
    $modifyMask = [int64]0x500D0156
    $replaceChildMask = [int64]0x500D0040
    $usersReadMask = [int64]0x200A0
    $usersSids = @('S-1-5-32-545', 'S-1-5-11', 'S-1-1-0')
    $sidType = [Security.Principal.SecurityIdentifier]
    for ($i = 0; $i -lt $ancestors.Count; $i++) {
        $node = $ancestors[$i]
        $item = Get-Item -LiteralPath $node -Force -ErrorAction SilentlyContinue
        if ($null -eq $item -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $null }
        $acl = Get-Acl -LiteralPath $node -ErrorAction SilentlyContinue
        if ($null -eq $acl) { return $null }
        $rawSd = [Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
        if ($null -eq $rawSd.DiscretionaryAcl) { return $null }
        foreach ($rawAce in $rawSd.DiscretionaryAcl) {
            if ($rawAce.AceType -ne [Security.AccessControl.AceType]::AccessAllowed -and
                $rawAce.AceType -ne [Security.AccessControl.AceType]::AccessDenied) {
                return $null
            }
        }
        $ownerSid = $acl.GetOwner($sidType).Value
        $isTarget = ($i -eq 0)
        $trusted = if ($isTarget) { @($systemSid, $adminSid) } else { @($systemSid, $adminSid, $trustedInstallerSid) }
        if ($trusted -notcontains $ownerSid) { return $null }
        $deniedMask = if ($isTarget) { $modifyMask } else { $replaceChildMask }
        $usersGranted = [int64]0
        foreach ($rule in @($acl.GetAccessRules($true, $true, $sidType))) {
            $inheritOnly = ([int]$rule.PropagationFlags -band [int][Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0
            $ruleSid = $rule.IdentityReference.Value
            $rights = ([int64]$rule.FileSystemRights) -band [int64]0xFFFFFFFF
            if ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Deny) {
                if (-not $inheritOnly -and $usersSids -contains $ruleSid -and (($rights -band $usersReadMask) -ne 0)) {
                    return $null
                }
                continue
            }
            if (-not $inheritOnly -and $usersSids -contains $ruleSid) {
                $usersGranted = $usersGranted -bor $rights
            }
            if (-not $isTarget -and $inheritOnly) { continue }
            if ($trusted -contains $ruleSid) { continue }
            if (($rights -band $deniedMask) -ne 0) { return $null }
        }
        if (($usersGranted -band $usersReadMask) -ne $usersReadMask) { return $null }
    }
    return $canon
}

function Get-ConfiguredProtectedDataRootState {
    $state = [ordered]@{ Exists=$false; Raw=''; Kind=$null; Valid='' }
    try {
        $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        try {
            $sub = $hklm.OpenSubKey('SOFTWARE\TeamUp', $false)
            if ($null -eq $sub) { return [pscustomobject]$state }
            try {
                if ($sub.GetValueNames() -notcontains 'ProtectedDataRoot') { return [pscustomobject]$state }
                $state.Exists = $true
                $state.Kind = $sub.GetValueKind('ProtectedDataRoot')
                $raw = $sub.GetValue('ProtectedDataRoot', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
                $state.Raw = $raw
                if ($state.Kind -eq [Microsoft.Win32.RegistryValueKind]::String -and $raw -is [string] -and -not [string]::IsNullOrWhiteSpace($raw)) {
                    $valid = Test-ProtectedDataRootCandidate $raw
                    if ($null -ne $valid) { $state.Valid = $valid }
                }
                return [pscustomobject]$state
            } finally { $sub.Dispose() }
        } finally { $hklm.Dispose() }
    } catch { return [pscustomobject]$state }
}

$priorDataRootState = Get-ConfiguredProtectedDataRootState
$explicitDataRoot = ''
$resetDataRootToCommon = $false
if (-not [string]::IsNullOrWhiteSpace($DataRoot)) {
    $trimmedArg = $DataRoot.Trim().TrimEnd('\', '/')
    if ($trimmedArg -ieq $commonData) {
        $resetDataRootToCommon = $true
        $data = $commonData
    } elseif ($ValidateOnly) {
        if ($trimmedArg -notmatch '^[A-Za-z]:\\[^<>:"/|?*\x00-\x1f]+$' -or ($trimmedArg -split '[\\/]') -contains '..' -or
            ([IO.Path]::GetFullPath($trimmedArg).TrimEnd('\') -ine $trimmedArg)) {
            throw ('Invalid -DataRoot path format: ' + $DataRoot)
        }
        $data = $commonData
    } else {
        $validated = Test-ProtectedDataRootCandidate $DataRoot
        if ($null -eq $validated) {
            throw ('Protected -DataRoot failed NTFS/canonical/non-reparse/ACL verification (ensure drive root and target directory restrict non-admin write/delete and grant BUILTIN\Users Read&Execute): ' + $DataRoot)
        }
        $explicitDataRoot = $validated
        $data = $validated
    }
} else {
    if ($priorDataRootState.Exists -and -not [string]::IsNullOrWhiteSpace([string]$priorDataRootState.Raw)) {
        if (-not $priorDataRootState.Valid) {
            if ($ValidateOnly) {
                $data = $commonData
            } else {
                throw ('HKLM\SOFTWARE\TeamUp\ProtectedDataRoot is set but failed protected path/ACL verification: ' + [string]$priorDataRootState.Raw)
            }
        } else {
            $data = $priorDataRootState.Valid
        }
    } else {
        $data = $commonData
    }
}
if ((Get-Item -LiteralPath $data -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw ('Protected data root is a reparse point: ' + $data)
}
$deploymentProfile = if ($InstallProduction) {'Prod'} else {'Test'}
$root = Join-Path $data ('TeamUpR9Six' + $deploymentProfile + '-' + $Tag)
$prep = Join-Path $data ('TeamUpR9Six' + $deploymentProfile + 'Prep-' + $Tag)
$stateName = 'six-' + $deploymentProfile.ToLowerInvariant() + '-' + $Tag
$serviceName = if ($InstallProduction) {'teamup_coord'} else {'tu9sc' + $Tag}
$signerName = if ($InstallProduction) {'teamup_signer'} else {'tu9ss' + $Tag}
$verifierName = if ($InstallProduction) {'teamup_verifier'} else {'tu9sv' + $Tag}
$pipe = '\\.\pipe\teamup-r9-six-' + $Tag

function New-ProtectedDirectory([string]$Path, [hashtable]$Extra = @{}) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($adminSid))
    $rules = @{$adminSid='FullControl'; $systemSid='FullControl'}
    foreach ($sid in $Extra.Keys) { $rules[$sid] = $Extra[$sid] }
    foreach ($sid in $rules.Keys) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($sid), $rules[$sid],
            'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    $item = [IO.Directory]::CreateDirectory($Path, $acl)
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-Acl -LiteralPath $Path).GetSecurityDescriptorSddlForm('Owner,Access') -ne
        $acl.GetSecurityDescriptorSddlForm('Owner,Access')) { throw 'Protected directory ACL differs.' }
}

function Copy-Pinned([string]$Source, [string]$Destination, [string]$Hash) {
    if ($Hash -notmatch '^[a-fA-F0-9]{64}$') { throw 'Missing file pin.' }
    Copy-Item -LiteralPath $Source -Destination $Destination -ErrorAction Stop
    if ((Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash -ne $Hash) {
        throw ('File pin mismatch: ' + (Split-Path -Leaf $Destination))
    }
}

function Set-TrustedOwner([string]$Path) {
    & (Join-Path $env:SystemRoot 'System32\icacls.exe') $Path /setowner ('*' + $adminSid) /T /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Protected tree owner could not be fixed.' }
}

function Set-InheritedZCodeCredentialAcl([string]$zcodeProfile, [string]$desktopSid,
                                        [string]$adminSid, [string]$systemSid) {
    foreach ($relative in @('.zcode', '.zcode\v2', '.zcode\v2\provider_config.json', 'host-credentials-status.json')) {
        $target = Join-Path $zcodeProfile $relative
        $item = Get-Item -LiteralPath $target -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Inherited credential path is a reparse point.' }
        $isStatus = $relative -eq 'host-credentials-status.json'
        $flags = if ($item.PSIsContainer) {'ContainerInherit,ObjectInherit'} else {'None'}
        $acl = if ($item.PSIsContainer) {
            [Security.AccessControl.DirectorySecurity]::new()
        } else {
            [Security.AccessControl.FileSecurity]::new()
        }
        $acl.SetAccessRuleProtection($true, $false)
        $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($desktopSid))
        $rights = @{$systemSid='FullControl'; $desktopSid='FullControl'}
        if ($isStatus) {
            $rights[$adminSid] = 'FullControl'
            $rights[$desktopSid] = 'Modify'
        }
        foreach ($sid in $rights.Keys) {
            $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                [Security.Principal.SecurityIdentifier]::new($sid), $rights[$sid], $flags, 'None', 'Allow'))
        }
        Set-Acl -LiteralPath $target -AclObject $acl
        $actual = Get-Acl -LiteralPath $target
        $sidType = [Security.Principal.SecurityIdentifier]
        $expectedRules = $acl.GetAccessRules($true, $true, $sidType) |
            ForEach-Object { '{0}:{1}:{2}:{3}:{4}' -f $_.IdentityReference, [int]$_.FileSystemRights, $_.InheritanceFlags, $_.PropagationFlags, $_.AccessControlType } |
            Sort-Object
        $actualRules = $actual.GetAccessRules($true, $true, $sidType) |
            ForEach-Object { '{0}:{1}:{2}:{3}:{4}' -f $_.IdentityReference, [int]$_.FileSystemRights, $_.InheritanceFlags, $_.PropagationFlags, $_.AccessControlType } |
            Sort-Object
        if (-not $actual.AreAccessRulesProtected -or $actual.GetOwner($sidType).Value -cne $desktopSid -or
            ($actualRules -join '|') -cne ($expectedRules -join '|')) {
            throw 'Inherited credential ACL differs.'
        }
    }
}

function Expand-SafeArchive([string]$Archive, [string]$Destination, [string]$Prefix = '') {
    $destinationRoot = [IO.Path]::GetFullPath($Destination).TrimEnd('\') + '\'
    $zip = [IO.Compression.ZipFile]::OpenRead($Archive)
    try {
        foreach ($entry in $zip.Entries) {
            $name = $entry.FullName.Replace('\', '/')
            if ($Prefix -and -not $name.StartsWith($Prefix, [StringComparison]::Ordinal)) { continue }
            if (-not $entry.Name) { continue }
            $path = [IO.Path]::GetFullPath((Join-Path $Destination $name))
            if (-not $path.StartsWith($destinationRoot, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Archive entry escapes the protected destination.'
            }
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $path, $false)
        }
    } finally { $zip.Dispose() }
}

function New-PilotAccount([string]$Name) {
    $password = ConvertTo-SecureString ('Tu9!' + [guid]::NewGuid().ToString('N') + 'aZ!') -AsPlainText -Force
    $account = if ($InstallProduction) {
        New-LocalUser -Name $Name -Password $password -Disabled -AccountNeverExpires -PasswordNeverExpires -UserMayNotChangePassword
    } else {
        New-LocalUser -Name $Name -Password $password -Disabled -AccountExpires ((Get-Date).AddMinutes(240))
    }
    try {
        $users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
        if (-not (Get-LocalGroupMember -SID $users | Where-Object {$_.SID.Value -eq $account.Sid.Value})) {
            Add-LocalGroupMember -SID $users -Member $account
        }
    } catch {
        if ($InstallProduction) {
            try { Remove-LocalUser -SID $account.Sid }
            catch { Write-Warning ('New production account remains disabled and needs cleanup: ' + $account.Name) }
        } else {
            try { Disable-LocalUser -SID $account.Sid } catch { Write-Warning 'New pilot account disable failed.' }
        }
        throw
    }
    return [pscustomobject]@{Account=$account; Credential=[PSCredential]::new($Name,$password)}
}

function Add-Traversal([string]$Path, [string]$Sid, [string]$Rights = 'ReadAndExecute') {
    $acl = Get-Acl -LiteralPath $Path
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        [Security.Principal.SecurityIdentifier]::new($Sid), $Rights, 'None', 'None', 'Allow'))
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function New-ProtectedStateRoot([string]$Path, [string]$Sid) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($adminSid))
    foreach ($owner in @($adminSid, $systemSid)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($owner), 'FullControl',
            'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    $sidObject = [Security.Principal.SecurityIdentifier]::new($Sid)
    $rootRights = if ($InstallProduction) {'ReadAndExecute,CreateFiles'} else {'ReadAndExecute,Write'}
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $sidObject, $rootRights, 'None', 'None', 'Allow'))
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $sidObject, 'Modify', 'ContainerInherit,ObjectInherit', 'InheritOnly', 'Allow'))
    $item = [IO.Directory]::CreateDirectory($Path, $acl)
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-Acl -LiteralPath $Path).GetSecurityDescriptorSddlForm('Owner,Access') -ne
        $acl.GetSecurityDescriptorSddlForm('Owner,Access')) { throw 'State root ACL differs.' }
}

function Write-HighRequest([string]$Path, $Value) {
    if (-not [IO.Path]::GetFullPath($Path).StartsWith(
            [IO.Path]::GetFullPath($prep).TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Request path is outside the protected preparation directory.'
    }
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($Value | ConvertTo-Json -Depth 30 -Compress))
    $file = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $file.Write($bytes, 0, $bytes.Length); $file.Flush($true) } finally { $file.Dispose() }
    & (Join-Path $env:SystemRoot 'System32\icacls.exe') $Path /setowner ('*' + $adminSid) /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Request owner could not be fixed.' }
}

function Invoke-Helper([string[]]$Arguments) {
    $value = & $python -I -S -B @Arguments
    if ($LASTEXITCODE -ne 0) { throw ('Protected helper failed, exit ' + $LASTEXITCODE) }
    return ($value | ConvertFrom-Json)
}

function Start-ProtectedWorker($Account, [string]$Area, [string]$Arguments) {
    [TeamUpR9PilotLauncher]::Init(('TeamUpSix_' + $Area + '_' + $Tag), $Account.Account.Sid.Value)
    $location = if ($Area -eq 'signer') {$signerPackage} else {$package}
    $binary = Join-Path $location 'runtime\python.exe'
    return [TeamUpR9PilotLauncher]::Start($Account.Account.Name, $env:COMPUTERNAME,
        $Account.Credential.GetNetworkCredential().Password, $binary, $Arguments, $location)
}

function Wait-Pipe([bool]$Present, [int]$TimeoutSeconds = 30, $Coordinator = $null) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        if ($Present -and $Coordinator -and $Coordinator.HasExited) {
            throw "$servicePhase coordinator exited before opening the pipe (exit $($Coordinator.ExitCode))."
        }
        $found = [IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe
        if ($found -eq $Present) { return }
        Start-Sleep -Milliseconds 200
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'Shared coordinator pipe did not reach the required state.'
}

function Stop-Coordinator($Process, [string]$Phase) {
    if (-not $Process -or $Process.HasExited) { return }
    $stop = Join-Path $private ($Phase + '.stop')
    $file = [IO.File]::Open($stop, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $file.Flush($true) } finally { $file.Dispose() }
    Set-TrustedOwner $stop
    if (-not $Process.WaitForExit(3000)) { $Process.Kill() }
    if (-not $Process.WaitForExit(5000)) { throw 'Coordinator exit was not confirmed.' }
}

function Stop-Bridge([int]$Port) {
    $signalPath = Join-Path $root 'public\dsh-runtime\stop'
    $file = [IO.File]::Open($signalPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $file.Flush($true) } finally { $file.Dispose() }
    Set-TrustedOwner $signalPath
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    do {
        $tcp = [Net.Sockets.TcpClient]::new()
        try {
            $connection = $tcp.BeginConnect([Net.IPAddress]::Loopback, $Port, $null, $null)
            if (-not $connection.AsyncWaitHandle.WaitOne(3000)) { throw 'Bridge port could not be checked.' }
            try { $tcp.EndConnect($connection) }
            catch {
                if ($_.Exception.GetBaseException().SocketErrorCode -eq [Net.Sockets.SocketError]::ConnectionRefused) { return }
                throw
            }
        } finally { $tcp.Dispose() }
        Start-Sleep -Milliseconds 200
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'Pilot bridge listener is still reachable.'
}

function Invoke-SharedStep([string]$TaskId, [string]$Action, [hashtable]$Payload) {
    if ([DateTime]::UtcNow -ge $pilotDeadline) { throw 'Pilot execution window expired.' }
    $id = 'step-' + [guid]::NewGuid().ToString('N')
    $path = Join-Path $prep ($id + '.json')
    Write-HighRequest $path @{op='shared_pilot_step';step_id=$id;task_id=$TaskId;action=$Action;payload=$Payload}
    return (Invoke-Helper @($helper,'pilot-step','--config-dir',$private,'--step-file',$path)).state
}

function Test-PilotConfirmation([string]$Prompt, [string]$Expected, [DateTime]$Deadline = $pilotDeadline) {
    Write-Host $Prompt
    if ([Console]::IsInputRedirected) { throw 'A local interactive desktop console is required.' }
    $inputText = ''
    while ([DateTime]::UtcNow -lt $Deadline -and (-not $service -or -not $service.HasExited) -and
           (-not $window -or -not $window.HasExited)) {
        if (-not [Console]::KeyAvailable) { Start-Sleep -Milliseconds 200; continue }
        $key = [Console]::ReadKey($true)
        if ($key.Key -eq [ConsoleKey]::Enter) {
            Write-Host ''
            if ($inputText -ceq $Expected) { return $true }
            $inputText = ''
            Write-Host $Prompt
            continue
        }
        if ($key.Key -eq [ConsoleKey]::Escape) { Write-Host ''; return $false }
        if ($key.Key -eq [ConsoleKey]::Backspace -and $inputText.Length) {
            $inputText = $inputText.Substring(0, $inputText.Length - 1)
            continue
        }
        if ($key.KeyChar -match '^[A-Za-z]$' -and $inputText.Length -lt 16) {
            $inputText += $key.KeyChar
            Write-Host -NoNewline $key.KeyChar
        }
    }
    return $false
}

function Publish-PreloadClients {
    $entry = Join-Path $install 'preload-clients.py'
    [IO.File]::WriteAllText($entry, @'
import json
from pathlib import Path
import sys

install = Path(__file__).resolve().parent
sys.path[:0] = [str(install), str(install / "src")]
from scripts.six_host_shared_pilot import (
    _read_initial_phase_input, _strict_phase_json, make_dsh_shared_plugin,
    make_kimi_plugin_manifests, make_opencode_client_config, shared_targets_digest,
)
from trisession.antigravity_bridge import desktop_plugin_directory, enrolled_desktop_profile, plugin_files

root, targets_file = map(Path, sys.argv[1:3])
targets_sha, service_sid, desktop_sid = sys.argv[3:6]
targets = _strict_phase_json(_read_initial_phase_input(targets_file))
if shared_targets_digest(targets) != targets_sha:
    raise ValueError("preload target snapshot differs")
tag = root.name.rsplit("-", 1)[-1]
production = root.name.startswith("TeamUpR9SixProd-")
profile = "PROD" if production else "TEST"
pipe = "teamup-r9-six-" + tag
public = root / "public"
client = public / "client"
preload = public / "preload"
shared = {
    "deployment_id": f"DEP-SIX-{profile}-" + tag,
    "state_root": str(root / (f"six-{profile.lower()}-" + tag)),
    "coordinator_pipe": r"\\.\pipe" + "\\" + pipe,
    "service_sid": service_sid,
    "service_sid_mode": "token_user",
    "pipe_io_timeout_sec": 5,
    "shared_ledger_test": True,
    "production_mode": production,
}

def write(relative, value):
    data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    with (preload / relative).open("xb") as stream:
        stream.write(data)

target = targets["opencode"]
endpoint = {field: target[field] for field in ("host", "sessionId", "workspace", "account")}
endpoint["endpointId"] = "opencode"
write("opencode-config.json", make_opencode_client_config(shared, endpoint, target, root=root))
docs = make_kimi_plugin_manifests(shared, root=root)
write("kimicode/kimi.plugin.json", docs["kimicode"])
# The native personal market registers this raw manifest. GUI ZIP conversion
# rewrites the stdio launcher and drops the tasks service from registration.
write("kimiwork/kimi.plugin.json", docs["kimiwork"])
ag_directory = desktop_plugin_directory(enrolled_desktop_profile(desktop_sid)) if production else None
for name, value in plugin_files(client, client / "runtime/python.exe", pipe, service_sid, shared=True,
                                plugin_directory=ag_directory).items():
    write("teamupagr9pilot/" + name, value)
write("dsh-shared-plugin.tgz", make_dsh_shared_plugin(tag=tag,
    config_path=public / "dsh-shared-config.json", install=install))
print('{"ok": true}')
'@, [Text.UTF8Encoding]::new($false))
    Set-TrustedOwner $entry
    $published = Invoke-Helper @($entry,$root,$preflightTargetFile,$preflight.targetsSha256,$serviceSid,$desktopSid)
    if (-not $published.ok) { throw 'The five preload artifacts were not generated.' }
    Set-TrustedOwner (Join-Path $root 'public\preload')
}

function New-BridgeCertificate([string]$Destination) {
    $bin = 'C:\Program Files\Git\usr\bin'
    $expected = @{
        'openssl.exe'='78340FB01DEA2DF5CAAB73DCF28833B31329226A4C9E02F717F1D399592265B9'
        'msys-2.0.dll'='E55BE2D89F2756F540A8F2ACF18CD14BF275D1187A32D5189946EE5C896BCF03'
        'msys-crypto-3.dll'='01E77BDD11CAAEF53315B98295A0A3CFD439B103D5832BA48146A58B389F0995'
        'msys-ssl-3.dll'='7BA4DCB3F52404D9E4F38239DC77F273DB853A95DDDDAA3FA040E8DB653022FF'
    }
    foreach ($entry in $expected.GetEnumerator()) {
        $source = Join-Path $bin $entry.Key
        if ((Get-Item -LiteralPath $source).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'OpenSSL dependency is a reparse point.'
        }
        if ((Get-FileHash -LiteralPath $source).Hash -ne $entry.Value) { throw 'OpenSSL dependency pin differs.' }
    }
    $null = Invoke-Helper @($helper,'verify-openssl','--config-dir',$prep)
    New-ProtectedDirectory $Destination
    $opensslConfig = Join-Path $Destination 'req.cnf'
    [IO.File]::WriteAllText($opensslConfig, "[req]`ndistinguished_name=subject`n[subject]`n", [Text.Encoding]::ASCII)
    Set-TrustedOwner $opensslConfig
    $envBefore = @{}
    foreach ($name in @('PATH','OPENSSL_CONF','OPENSSL_CONF_INCLUDE','OPENSSL_MODULES','OPENSSL_ENGINES')) {
        $envBefore[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    Push-Location -LiteralPath $Destination
    try {
        $env:PATH = $bin
        $env:OPENSSL_CONF = 'req.cnf'
        $now = [DateTime]::UtcNow
        $before = $now.AddMinutes(-2).ToString('yyyyMMddHHmmss', [Globalization.CultureInfo]::InvariantCulture) + 'Z'
        $expiry = if ($InstallProduction) {$now.AddDays(365)} else {$now.AddMinutes(180)}
        $after = $expiry.ToString('yyyyMMddHHmmss', [Globalization.CultureInfo]::InvariantCulture) + 'Z'
        & (Join-Path $bin 'openssl.exe') req -config 'req.cnf' -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc `
            -not_before $before -not_after $after -subj '/CN=127.0.0.1' `
            -addext 'basicConstraints=critical,CA:FALSE' -addext 'keyUsage=critical,digitalSignature' `
            -addext 'extendedKeyUsage=serverAuth' -addext 'subjectAltName=IP:127.0.0.1' `
            -keyout 'dsh-bridge.key' -out 'dsh-bridge.crt'
        if ($LASTEXITCODE -ne 0) { throw 'Pinned OpenSSL could not generate the pilot certificate.' }
    } finally {
        Pop-Location
        foreach ($name in $envBefore.Keys) { [Environment]::SetEnvironmentVariable($name, $envBefore[$name], 'Process') }
    }
    Set-TrustedOwner $Destination
}

$manifestBytes = [IO.File]::ReadAllBytes((Join-Path $Bundle 'manifest.json'))
$hasher = [Security.Cryptography.SHA256]::Create()
try { $manifestHash = [BitConverter]::ToString($hasher.ComputeHash($manifestBytes)).Replace('-','') }
finally { $hasher.Dispose() }
if ($manifestHash -ne $ManifestSha256) {
    throw 'Manifest pin does not match.'
}
$pins = [Text.Encoding]::UTF8.GetString($manifestBytes) | ConvertFrom-Json
if ($pins.tag -ne $Tag -or $pins.desktopSid -ne $desktopSid -or
    ($InstallProduction.IsPresent -ne ($pins.production -eq $true))) {
    throw 'Manifest does not match this desktop and Windows session.'
}
$runtimeSha = '53E11437B29D1852B73B9E39D7839C4E0A915E7B0BD96AAD04396027C6241669'
$bundleFiles = @('candidate.zip','LabLauncher.R9.dll','Start-SixHostSharedPilot.ps1')
if ($InstallProduction) {
    if ($pins.projectCommit -cnotmatch '^([a-f0-9]{40}|[a-f0-9]{64})$' -or
        -not [IO.Path]::IsPathRooted([string]$pins.projectRepository) -or
        $pins.files.'project.bundle' -notmatch '^[a-fA-F0-9]{64}$') {
        throw 'The production manifest must pin a project repository, commit and Git bundle.'
    }
    $bundleFiles += 'project.bundle'
    $headlessPaths = @{
        antigravity='AppData\Local\agy\bin\agy.exe'
        kimicode='.kimi-code\bin\kimi.exe'
    }
    function Assert-NoReparseAncestor([string]$TargetPath) {
        $probe = $TargetPath
        while ($probe) {
            $item = Get-Item -LiteralPath $probe -Force -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw ('Pinned desktop CLI path uses an untrusted reparse point: ' + $probe)
            }
            $probe = Split-Path -Parent $probe
        }
    }
    $profilePath = [Environment]::GetFolderPath('UserProfile')
    $headlessCli = @{}
    foreach ($role in $headlessPaths.Keys) {
        $path = Join-Path $profilePath $headlessPaths[$role]
        $entry = $pins.headlessCli.$role
        if ($entry.path -ne $path -or $entry.sha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            $entry.version -notmatch '^[A-Za-z0-9._+ -]{1,64}\z' -or
            -not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw ('Pinned desktop CLI is missing or differs for ' + $role)
        }
        Assert-NoReparseAncestor -TargetPath $path
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $entry.sha256) {
            throw ('Pinned desktop CLI is missing or differs for ' + $role)
        }
        $headlessCli[$role] = @{path=$path; sha256=$entry.sha256; version=$entry.version}
    }
    if ($null -ne $pins.headlessCli.PSObject.Properties['dsh']) {
        $dshEntry = $pins.headlessCli.dsh
        $dshPath = $dshEntry.path
        if ($dshPath -isnot [string] -or $dshEntry.sha256 -isnot [string] -or
            $dshEntry.asarSha256 -isnot [string] -or $dshEntry.version -isnot [string] -or
            $dshPath -notmatch '^[A-Za-z]:\\' -or
            ([IO.Path]::GetFileName($dshPath) -ine 'DeepSeek Harness.exe') -or
            $dshEntry.sha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            $dshEntry.asarSha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            $dshEntry.version -notmatch '^[A-Za-z0-9._+ -]{1,64}\z') {
            throw 'Pinned desktop CLI definition is invalid for dsh'
        }
        $dshParent = Split-Path -Parent $dshPath
        $dshResDir = Join-Path $dshParent 'resources'
        $dshAsar = Join-Path $dshResDir 'app.asar'
        if (-not (Test-Path -LiteralPath $dshPath -PathType Leaf) -or
            -not (Test-Path -LiteralPath $dshAsar -PathType Leaf)) {
            throw 'Pinned desktop CLI is missing for dsh'
        }
        foreach ($chk in @($dshParent, $dshResDir, $dshPath, $dshAsar)) {
            if ((Get-Item -LiteralPath $chk -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Pinned desktop CLI path uses an untrusted reparse point for dsh'
            }
        }
        if ((Get-FileHash -LiteralPath $dshPath -Algorithm SHA256).Hash -ne $dshEntry.sha256 -or
            (Get-FileHash -LiteralPath $dshAsar -Algorithm SHA256).Hash -ne $dshEntry.asarSha256) {
            throw 'Pinned desktop CLI hash mismatch for dsh'
        }
        $headlessCli['dsh'] = @{path=$dshPath; sha256=$dshEntry.sha256; asarSha256=$dshEntry.asarSha256; version=$dshEntry.version}
    }
    foreach ($optRole in @('opencode', 'codex')) {
        if ($null -ne $pins.headlessCli.PSObject.Properties[$optRole]) {
            $optEntry = $pins.headlessCli.$optRole
            $optPath = $optEntry.path
            if ($optPath -isnot [string] -or $optEntry.sha256 -isnot [string] -or $optEntry.version -isnot [string] -or
                $optPath -notmatch '^[A-Za-z]:\\' -or
                $optEntry.sha256 -cnotmatch '^[a-f0-9]{64}\z' -or
                $optEntry.version -notmatch '^[A-Za-z0-9._+ -]{1,64}\z' -or
                -not (Test-Path -LiteralPath $optPath -PathType Leaf)) {
                throw ('Pinned desktop CLI definition is invalid or missing for ' + $optRole)
            }
            if ($optRole -eq 'opencode') {
                $ocAllowed = @(
                    (Join-Path $profilePath '.opencode\bin\opencode.exe'),
                    (Join-Path $profilePath 'AppData\Local\Programs\ai.opencode.desktop\resources\opencode-cli.exe')
                )
                if ($ocAllowed -notcontains $optPath) {
                    throw 'Pinned desktop CLI path is invalid for opencode'
                }
                Assert-NoReparseAncestor -TargetPath $optPath
            } else {
                $winAppsRoot = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'WindowsApps'
                $codexPattern = '^' + [regex]::Escape($winAppsRoot) + '\\OpenAI\.Codex_[A-Za-z0-9._+-]+\\app\\resources\\codex\.exe$'
                if ($optPath -inotmatch $codexPattern) {
                    throw 'Pinned desktop CLI path for codex must be an official WindowsApps OpenAI.Codex package binary'
                }
                Assert-NoReparseAncestor -TargetPath $optPath
            }
            if ((Get-FileHash -LiteralPath $optPath -Algorithm SHA256).Hash -ne $optEntry.sha256) {
                throw ('Pinned desktop CLI hash mismatch for ' + $optRole)
            }
            $headlessCli[$optRole] = @{path=$optPath; sha256=$optEntry.sha256; version=$optEntry.version}
        }
    }
    if ($null -ne $pins.headlessCli.PSObject.Properties['zcode']) {
        $zEntry = $pins.headlessCli.zcode
        $zPath = $zEntry.path
        if ($null -eq $zEntry.PSObject.Properties['providerSha256']) {
            throw 'Legacy Z-Code manifest lacks providerSha256. Pin the bundled vendor config before enrolling Z-Code.'
        }
        if ($zPath -isnot [string] -or $zEntry.sha256 -isnot [string] -or
            $zEntry.entrySha256 -isnot [string] -or $zEntry.version -isnot [string] -or
            $zEntry.providerSha256 -isnot [string] -or $zEntry.providerSha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            ($zPath -ine 'D:\Zcode\ZCode.exe') -or
            $zEntry.sha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            $zEntry.entrySha256 -cnotmatch '^[a-f0-9]{64}\z' -or
            $zEntry.version -notmatch '^[A-Za-z0-9._+ -]{1,64}\z') {
            throw 'Pinned desktop CLI definition is invalid for zcode'
        }
        $zParent = Split-Path -Parent $zPath
        $zGlmDir = Join-Path $zParent 'resources\glm'
        $zCjs = Join-Path $zGlmDir 'zcode.cjs'
        $zProvider = Join-Path $zParent 'resources\config\provider\zcode-builtin.json'
        if (-not (Test-Path -LiteralPath $zPath -PathType Leaf) -or
            -not (Test-Path -LiteralPath $zCjs -PathType Leaf) -or
            -not (Test-Path -LiteralPath $zProvider -PathType Leaf)) {
            throw 'Pinned desktop CLI is missing for zcode'
        }
        Assert-NoReparseAncestor -TargetPath $zPath
        Assert-NoReparseAncestor -TargetPath $zCjs
        Assert-NoReparseAncestor -TargetPath $zProvider
        if ((Get-FileHash -LiteralPath $zPath -Algorithm SHA256).Hash -ne $zEntry.sha256 -or
            (Get-FileHash -LiteralPath $zCjs -Algorithm SHA256).Hash -ne $zEntry.entrySha256 -or
            (Get-FileHash -LiteralPath $zProvider -Algorithm SHA256).Hash -ne $zEntry.providerSha256) {
            throw 'Pinned desktop CLI hash mismatch for zcode'
        }
        $headlessCli['zcode'] = @{path=$zPath; sha256=$zEntry.sha256; entrySha256=$zEntry.entrySha256; providerSha256=$zEntry.providerSha256; version=$zEntry.version}
    }
}
$verifierNodeSource = $null
if ($InstallProduction -and $null -ne $pins.PSObject.Properties['verifierNodeSha256']) {
    if ($pins.verifierNodeSha256 -isnot [string] -or $pins.verifierNodeSha256 -cnotmatch '^[a-f0-9]{64}\z') {
        throw 'Verifier Node runtime pin is invalid.'
    }
    $verifierNodeSource = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'nodejs\node.exe'
    Assert-NoReparseAncestor -TargetPath $verifierNodeSource
    $signature = Get-AuthenticodeSignature -LiteralPath $verifierNodeSource
    if ($signature.Status -ne 'Valid' -or $null -eq $signature.SignerCertificate -or
        $signature.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false) -cne 'OpenJS Foundation' -or
        (Get-FileHash -LiteralPath $verifierNodeSource -Algorithm SHA256).Hash -ine $pins.verifierNodeSha256) {
        throw 'Verifier Node runtime failed OpenJS signature or hash verification.'
    }
}
if ($ValidateOnly) {
    foreach ($name in $bundleFiles) {
        if ((Get-FileHash -LiteralPath (Join-Path $Bundle $name)).Hash -ne $pins.files.$name) {
            throw ('Bundle pin mismatch: ' + $name)
        }
    }
    if ((Get-FileHash -LiteralPath $RuntimeArchive).Hash -ne $runtimeSha) { throw 'Runtime pin mismatch.' }
    foreach ($role in @('codex','dsh','kimiwork','kimicode','opencode','antigravity')) {
        if ((Get-FileHash -LiteralPath $pins.targetPaths.$role).Hash -ne $pins.targetSha256.$role) {
            throw ('Target pin mismatch: ' + $role)
        }
    }
    if ((Get-FileHash -LiteralPath $pins.codexEvidence).Hash -ne $pins.codexEvidenceSha256) { throw 'Codex evidence pin mismatch.' }
    Write-Output 'PASS shared pilot bundle pins'
    return
}
if ($desktopSession -lt 1 -or -not ([Security.Principal.WindowsPrincipal]::new($identity)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run once as the original elevated interactive desktop user.'
}
if (-not $InstallProduction -and ($explicitDataRoot -or $resetDataRootToCommon) -and
    $priorDataRootState.Valid -and $priorDataRootState.Valid -ine $data) {
    throw ('Refusing to overwrite existing HKLM ProtectedDataRoot (' + $priorDataRootState.Valid + ') during a non-production test pilot.')
}
if ($InstallProduction) {
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    if ((Get-Service | Where-Object { $_.Name -in @('TeamUpCoordinator', 'TeamUpSigner', 'TeamUpVerifier') }) -or
        ($scheduler.GetFolder('\').GetTasks(1) | Where-Object { $_.Name -in @('TeamUpApproval', 'TeamUpDesktop') })) {
        throw 'Production installation already exists (TeamUpCoordinator, TeamUpSigner, TeamUpVerifier, TeamUpApproval or TeamUpDesktop).'
    }
}
$tagScanRoots = @($data, $commonData)
if ($priorDataRootState.Valid -and $tagScanRoots -notcontains $priorDataRootState.Valid) {
    $tagScanRoots += $priorDataRootState.Valid
}
$tagCollision = $false
foreach ($scanDir in ($tagScanRoots | Select-Object -Unique)) {
    if (-not (Test-Path -LiteralPath $scanDir -PathType Container)) { continue }
    $hit = Get-ChildItem -LiteralPath $scanDir -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -imatch ('^TeamUpR9Six(?:Prod|Test)(?:Prep)?-' + [regex]::Escape($Tag) + '(?:-retired(?:-[^-]+)*)?$') } |
        Select-Object -First 1
    if ($hit) { $tagCollision = $true; break }
}
if ($tagCollision -or (Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath $prep) -or
    (Get-LocalUser -Name $serviceName -ErrorAction SilentlyContinue) -or
    (Get-LocalUser -Name $signerName -ErrorAction SilentlyContinue) -or
    (Get-LocalUser -Name $verifierName -ErrorAction SilentlyContinue) -or
    ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe)) { throw 'Pilot tag is already in use.' }
$dataRootRegistryMutated = $false
$serviceAccount = $null
$signerAccount = $null
$verifierAccount = $null
$service = $null
$window = $null
$signer = $null
$keyNames = @(
    ('teamup-kimiwork-receipt-' + $Tag), ('teamup-kimicode-receipt-' + $Tag),
    ('teamup-antigravity-receipt-' + $Tag), ('teamup-codex-acceptor-' + $Tag))
$keysKnownAbsent = $false
$deploymentPublished = $false
$servicePhase = ''
$signedAccepted = $false
$productionInstalled = $false
$productionServices = [System.Collections.Generic.List[string]]::new()
$registeredTasks = [System.Collections.Generic.List[string]]::new()
$bridgeStopped = $false
$startupError = $null
$cleanupErrors = [System.Collections.Generic.List[string]]::new()
try {
    if ($InstallProduction -and ($explicitDataRoot -or $resetDataRootToCommon)) {
        $hklmWrite = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        try {
            $regSub = $hklmWrite.CreateSubKey('SOFTWARE\TeamUp', $true)
            try {
                if ($resetDataRootToCommon) {
                    if ($regSub.GetValueNames() -contains 'ProtectedDataRoot') {
                        $regSub.DeleteValue('ProtectedDataRoot', $false)
                        $dataRootRegistryMutated = $true
                    }
                } else {
                    $regSub.SetValue('ProtectedDataRoot', $explicitDataRoot, [Microsoft.Win32.RegistryValueKind]::String)
                    $dataRootRegistryMutated = $true
                }
            } finally { $regSub.Dispose() }
        } finally { $hklmWrite.Dispose() }
    }
    New-ProtectedDirectory $prep
    Copy-Pinned (Join-Path $Bundle 'candidate.zip') (Join-Path $prep 'candidate.zip') $pins.files.'candidate.zip'
    Copy-Pinned (Join-Path $Bundle 'LabLauncher.R9.dll') (Join-Path $prep 'LabLauncher.R9.dll') $pins.files.'LabLauncher.R9.dll'
    if ($InstallProduction) {
        Copy-Pinned (Join-Path $Bundle 'project.bundle') (Join-Path $prep 'project.bundle') $pins.files.'project.bundle'
    }
    Copy-Pinned $RuntimeArchive (Join-Path $prep 'runtime.zip') $runtimeSha
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $install = Join-Path $prep 'install'
    New-ProtectedDirectory $install
    Expand-SafeArchive (Join-Path $prep 'candidate.zip') $install
    Expand-SafeArchive (Join-Path $prep 'runtime.zip') $install 'runtime/'
    Set-TrustedOwner $prep
    $python = Join-Path $install 'runtime\python.exe'
    $helper = Join-Path $install 'scripts\six_host_shared_pilot.py'
    $keyTool = Join-Path $install 'scripts\shared_machine_key.py'
    if (-not ((Test-Path -LiteralPath $python -PathType Leaf) -and
               (Test-Path -LiteralPath $helper -PathType Leaf) -and
               (Test-Path -LiteralPath $keyTool -PathType Leaf))) { throw 'Pinned candidate dependencies are missing.' }
    $preflightRequest = Join-Path $prep 'preflight-request.json'
    $preflightTargetFile = Join-Path $prep 'preflight-targets.json'
    Write-HighRequest $preflightRequest @{
        paths=$pins.targetPaths; test_root=$root; codex_workspace=$pins.codexWorkspace; codex_evidence=$pins.codexEvidence
    }
    $preflight = Invoke-Helper @($helper,'preflight-targets','--config-dir',$prep,'--step-file',$preflightRequest)
    if (-not $preflight.ok -or $preflight.targetsSha256 -notmatch '^[a-f0-9]{64}$') {
        throw 'Pinned desktop target preflight failed.'
    }
    New-ProtectedDirectory $root
    $serviceAccount = New-PilotAccount $serviceName
    $signerAccount = New-PilotAccount $signerName
    $serviceSid = $serviceAccount.Account.Sid.Value
    $signerSid = $signerAccount.Account.Sid.Value
    Add-Traversal $root $serviceSid
    Add-Traversal $root $signerSid
    $verifierSid = ''
    if ($InstallProduction) {
        $verifierAccount = New-PilotAccount $verifierName
        $verifierSid = $verifierAccount.Account.Sid.Value
        Add-Traversal $root $verifierSid
        Add-Traversal $root 'S-1-15-2-1' 'ReadAttributes,ReadPermissions,Traverse'
    }
    # Public clients verify the owner/DACL of each ancestor in their descriptor path.
    $desktopTraversal = 'ReadAttributes,ReadPermissions,Traverse'
    Add-Traversal $root $desktopSid $desktopTraversal
    foreach ($folder in @('private','private\mcp','worktree-main','staging.git','projects','attempts')) {
        $rights = if ($folder -in @('worktree-main','staging.git','projects','attempts')) {'Modify'} else {'ReadAndExecute'}
        New-ProtectedDirectory (Join-Path $root $folder) @{$serviceSid=$rights}
    }
    if ($InstallProduction) {
        New-ProtectedDirectory (Join-Path $root 'readonly_mounts') @{$serviceSid='Modify'}
        Add-Traversal (Join-Path $root 'readonly_mounts') $desktopSid $desktopTraversal
        Add-Traversal (Join-Path $root 'readonly_mounts') $verifierSid $desktopTraversal
        Add-Traversal (Join-Path $root 'readonly_mounts') 'S-1-15-2-1' $desktopTraversal
        Add-Traversal (Join-Path $root 'attempts') $desktopSid $desktopTraversal
        Add-Traversal (Join-Path $root 'attempts') $verifierSid $desktopTraversal
        Add-Traversal (Join-Path $root 'attempts') 'S-1-15-2-1' $desktopTraversal
    }
    if ($InstallProduction -and $headlessCli.ContainsKey('zcode')) {
        $zcodeProfile = Join-Path $root 'zcode-profile'
        New-ProtectedDirectory $zcodeProfile
        $inherited = Invoke-Helper @($helper,'inherit-zcode-profile','--config-dir',(Join-Path $root 'private'))
        if ($inherited.inherited -eq $true) {
            Set-InheritedZCodeCredentialAcl $zcodeProfile $desktopSid $adminSid $systemSid
        }
        # Keep the root under Administrators while granting its registered desktop access.
        $profileAcl = Get-Acl -LiteralPath $zcodeProfile
        $profileAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($desktopSid), 'Modify',
            'ContainerInherit,ObjectInherit', 'None', 'Allow'))
        Set-Acl -LiteralPath $zcodeProfile -AclObject $profileAcl
    }
    New-ProtectedDirectory (Join-Path $root 'package') @{$serviceSid='ReadAndExecute'}
    New-ProtectedDirectory (Join-Path $root 'signer-package') @{$signerSid='ReadAndExecute'}
    New-ProtectedStateRoot (Join-Path $root $stateName) $serviceSid
    # The bootstrap coordinator verifies the real namespace ACL before creating its database.
    New-ProtectedDirectory (Join-Path $root ($stateName + '\real')) @{$serviceSid='Modify'}
    New-ProtectedDirectory (Join-Path $root ($stateName + '\codex-summary')) @{$serviceSid='Modify'}
    New-ProtectedDirectory (Join-Path $root 'signer-config') @{$signerSid='ReadAndExecute'}
    New-ProtectedDirectory (Join-Path $root 'signer-output') @{$signerSid='Modify'}
    if ($InstallProduction) {
        $workerPackage = Join-Path $root 'verifier-package'
        New-ProtectedDirectory $workerPackage @{$verifierSid='ReadAndExecute'}
        Add-Traversal $workerPackage 'S-1-15-2-1' 'ReadAttributes,ReadPermissions,Traverse'
        # Code and credentials stay private. A no-capability AppContainer
        # can load only the interpreter payload under the broker's token.
        New-ProtectedDirectory (Join-Path $workerPackage 'runtime') @{
            $verifierSid='ReadAndExecute';'S-1-15-2-1'='ReadAndExecute'
        }
        New-ProtectedDirectory (Join-Path $root 'verifier-config') @{$verifierSid='ReadAndExecute'}
        New-ProtectedDirectory (Join-Path $root 'verifier-runtime') @{$verifierSid='Modify'}
    }
    New-ProtectedDirectory (Join-Path $root 'diagnostics') @{$serviceSid='ReadAndExecute';$signerSid='ReadAndExecute'}
    foreach ($folder in @('public','public\mcp','public\plugins','public\plugins\kimiwork',
                          'public\plugins\kimicode','public\plugins\antigravity',
                          'public\plugins\antigravity\teamupagr9pilot','public\client','public\preload',
                          'public\preload\kimicode','public\preload\kimiwork','public\preload\teamupagr9pilot')) {
        New-ProtectedDirectory (Join-Path $root $folder) @{
            $serviceSid='ReadAndExecute';$signerSid='ReadAndExecute';$desktopSid='ReadAndExecute'
        }
    }
    New-ProtectedDirectory (Join-Path $root 'public\dsh-runtime') @{$desktopSid='ReadAndExecute'}
    New-ProtectedDirectory (Join-Path $root 'public\dsh-runtime\bridge-state') @{$desktopSid='Modify'}
    $package = Join-Path $root 'package'
    $signerPackage = Join-Path $root 'signer-package'
    $client = Join-Path $root 'public\client'
    $packages = @($package,$signerPackage,$client)
    if ($InstallProduction) {
        $verifierPackage = Join-Path $root 'verifier-package'
        $approvalPackage = Join-Path $root 'approval-package'
        New-ProtectedDirectory $approvalPackage
        $packages += @($verifierPackage, $approvalPackage)
    }
    foreach ($destination in $packages) {
        Expand-SafeArchive (Join-Path $prep 'candidate.zip') $destination
        Expand-SafeArchive (Join-Path $prep 'runtime.zip') $destination 'runtime/'
        Set-TrustedOwner $destination
    }
    if ($verifierNodeSource) {
        $nodeRoot = Join-Path $root 'verifier-node'
        New-ProtectedDirectory $nodeRoot @{$verifierSid='ReadAndExecute';'S-1-15-2-1'='ReadAndExecute'}
        Copy-Pinned $verifierNodeSource (Join-Path $nodeRoot 'node.exe') $pins.verifierNodeSha256
        $bridge = Join-Path $verifierPackage 'src\trisession\verifier_vite_bridge.cjs'
        $bridgeHash = (Get-FileHash -LiteralPath $bridge -Algorithm SHA256).Hash.ToLowerInvariant()
        Copy-Pinned $bridge (Join-Path $nodeRoot 'verifier_vite_bridge.cjs') $bridgeHash
        $nodePins = @{'node.exe'=$pins.verifierNodeSha256;'verifier_vite_bridge.cjs'=$bridgeHash}
        $nodePinsPath = Join-Path $root 'verifier-config\node-pins.json'
        [IO.File]::WriteAllText($nodePinsPath, ($nodePins | ConvertTo-Json -Compress), [Text.Encoding]::ASCII)
        Set-TrustedOwner $nodePinsPath
        Set-TrustedOwner $nodeRoot
    }
    Publish-PreloadClients
    Write-Host ('Preload five host configurations from ' + (Join-Path $root 'public\preload'))
    Write-Host 'Install DSH disabled and import Antigravity. Register the raw Kimi Work manifest with the official personal-market command.'
    Write-Host 'OpenCode and Kimi Code are prepared separately.'
    if (-not $InstallProduction) {
        $preloadDeadline = [DateTime]::UtcNow.AddMinutes(180)
        if (-not (Test-PilotConfirmation 'Type START after host preparation is complete (Esc to stop).' 'START' $preloadDeadline)) {
            throw 'Pilot stopped before live startup.'
        }
    }
    foreach ($account in @($serviceAccount,$signerAccount,$verifierAccount)) {
        if (-not $account) { continue }
        if (-not $InstallProduction) {
            Set-LocalUser -SID $account.Account.Sid -AccountExpires ((Get-Date).AddMinutes(180))
        }
        Enable-LocalUser -SID $account.Account.Sid
    }
    $pilotDeadline = [DateTime]::UtcNow.AddMinutes(150)
    foreach ($name in $keyNames) {
        $exists = Invoke-Helper @($keyTool,'absent',$name)
        if ($exists.exists -ne $false) { throw 'A pilot key already exists; tag must not be reused.' }
    }
    $keysKnownAbsent = $true
    $publicKeys = @{}
    foreach ($role in @('kimiwork','kimicode','antigravity','codex')) {
        $name = if ($role -eq 'codex') {'teamup-codex-acceptor-' + $Tag} else {'teamup-' + $role + '-receipt-' + $Tag}
        $sid = if ($role -eq 'codex') {$signerSid} else {$serviceSid}
        $created = Invoke-Helper @($keyTool,'provision',$name,'--sid',$sid)
        if ($created.public -notmatch '^[a-f0-9]{128}$') { throw 'Pilot public key is invalid.' }
        $publicKeys[$role] = $created.public
    }
    $private = Join-Path $root 'private'
    $seedArgs = @($helper,'seed-base','--config-dir',$private,'--service-sid',$serviceSid)
    if ($InstallProduction) {
        $seedArgs += @('--project-bundle',(Join-Path $prep 'project.bundle'),'--project-commit',$pins.projectCommit)
    }
    $base = Invoke-Helper $seedArgs
    if (-not $base.ok -or $base.pilotBase -notmatch '^([a-f0-9]{40}|[a-f0-9]{64})$') {
        throw 'Protected Git baseline did not verify.'
    }
    Set-TrustedOwner (Join-Path $root 'worktree-main')
    Set-TrustedOwner (Join-Path $root 'staging.git')
    $state = Join-Path $root $stateName
    $proofRoles = @('dsh','opencode','kimiwork','kimicode','antigravity')
    if ($InstallProduction -and $headlessCli.ContainsKey('codex')) { $proofRoles += 'codex' }
    if ($InstallProduction -and $headlessCli.ContainsKey('zcode')) { $proofRoles += 'zcode' }
    foreach ($role in $proofRoles) {
        $file = [IO.File]::Open((Join-Path $state ('proof-' + $role + '.sqlite3')),
            [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $file.Flush($true) } finally { $file.Dispose() }
        Set-TrustedOwner (Join-Path $state ('proof-' + $role + '.sqlite3'))
    }
    New-BridgeCertificate (Join-Path $prep 'tls')
    $tlsRequest = Join-Path $prep 'tls-request.json'
    Write-HighRequest $tlsRequest @{prep=$prep; desktop_sid=$desktopSid; service_sid=$serviceSid}
    $tls = Invoke-Helper @($helper,'publish-tls','--config-dir',$private,'--step-file',$tlsRequest)
    $socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try { $socket.Start(); $bridgePort = $socket.LocalEndpoint.Port } finally { $socket.Stop() }
    $request = Join-Path $prep 'deployment-request.json'
    $publicationRequest = @{
        targets_file=$preflightTargetFile; targets_sha256=$preflight.targetsSha256
        service_sid=$serviceSid; signer_sid=$signerSid; desktop_sid=$desktopSid; desktop_session=$desktopSession
        codex_public_key=$publicKeys.codex; pilot_base=$base.pilotBase; dsh_port=$bridgePort
        dsh_cert_sha256=$tls.certificateSha256
        manual_public_keys=@{kimiwork=$publicKeys.kimiwork; kimicode=$publicKeys.kimicode; antigravity=$publicKeys.antigravity}
    }
    if ($InstallProduction) {
        $publicationRequest.headless_cli = $headlessCli
        if ($verifierSid) { $publicationRequest.verifier_sid = $verifierSid }
    }
    Write-HighRequest $request $publicationRequest
    $published = Invoke-Helper @($helper,'publish-deployment','--config-dir',$private,'--step-file',$request)
    $deploymentPublished = $published.ok -eq $true
    if (-not $deploymentPublished) { throw 'Shared configuration did not publish.' }
    $public = Join-Path $root 'public'
    if ($InstallProduction) {
        $installHelper = [IO.File]::ReadAllText(
            (Join-Path $install 'scripts\TeamUpProductionInstall.ps1'), [Text.Encoding]::UTF8)
        . ([scriptblock]::Create($installHelper))
        Confirm-TeamUpProductionPolicy $private
        New-TeamUpWindowsService 'TeamUpCoordinator' $package 'coordinator' $serviceAccount
        New-TeamUpWindowsService 'TeamUpSigner' $signerPackage 'signer' $signerAccount
        New-TeamUpWindowsService 'TeamUpVerifier' $verifierPackage 'verifier' $verifierAccount
        $verifierMarker = Join-Path $public 'verifier-required'
        [IO.File]::WriteAllText($verifierMarker, 'TeamUpVerifier', [Text.Encoding]::ASCII)
        Set-TrustedOwner $verifierMarker
        $null = Invoke-TeamUpSc @('start','TeamUpCoordinator')
        Wait-TeamUpWindowsService 'TeamUpCoordinator' 'Running'
        Wait-Pipe $true
        $null = Invoke-Helper @($helper,'enroll-bootstrap','--config-dir',$private)
        $null = Invoke-TeamUpSc @('stop','TeamUpCoordinator')
        Wait-TeamUpWindowsService 'TeamUpCoordinator' 'Stopped'
        Wait-Pipe $false
        $null = Invoke-Helper @($helper,'stage-transition','--config-dir',$private)
        $null = Invoke-Helper @($helper,'switch-transition','--config-dir',$private)
        $prepKey = Join-Path $prep 'tls\dsh-bridge.key'
        if (Test-Path -LiteralPath $prepKey) { throw 'Staged TLS key remains' }
        New-TeamUpApprovalTask $approvalPackage $public
        $registeredTasks.Add('TeamUpApproval')
        New-TeamUpDesktopTask $root $public
        $registeredTasks.Add('TeamUpDesktop')
        $productionInstalled = $true
        $pluginState = 'antigravity_plugin_hooks_stale'
        try {
            # Let the enrolled LeastPrivilege desktop update its own existing Antigravity plugin.
            # The installer never writes into the user's profile with its High IL token.
            $desktopScheduler = New-Object -ComObject 'Schedule.Service'
            $desktopScheduler.Connect()
            $null = $desktopScheduler.GetFolder('\').GetTask('TeamUpDesktop').Run($null)
            $desktopPython = Join-Path $client 'runtime\python.exe'
            $desktopSupervisor = Join-Path $client 'scripts\desktop_supervisor.py'
            $pluginDeadline = [DateTime]::UtcNow.AddSeconds(8)
            do {
                $check = & $desktopPython -I -S -B $desktopSupervisor --root $root --check-antigravity-plugin
                $pluginState = ($check | ConvertFrom-Json).status
                if ($pluginState -cin @('current','not_installed')) { break }
                Start-Sleep -Milliseconds 500
            } while ([DateTime]::UtcNow -lt $pluginDeadline)
        } catch {}
        if ($pluginState -cnotin @('current','not_installed')) {
            Write-Warning 'antigravity_plugin_hooks_stale: run TeamUpOps -Action RepairAntigravityPlugin from the ordinary desktop.'
        }
        $global:LASTEXITCODE = 0
        Write-Host "Team up installed at $root. Start TeamUpCoordinator and TeamUpSigner after the five clients are installed."
        return
    }
    $ui = Join-Path $install 'scripts\approval_window.py'
    $window = Start-Process -FilePath $python -ArgumentList @('-I','-S','-B', ('"' + $ui + '"'),
        '--config-dir', ('"' + $public + '"'),'window','--same-desktop-high') -WorkingDirectory $install -WindowStyle Hidden -PassThru
    $null = [Reflection.Assembly]::Load([IO.File]::ReadAllBytes((Join-Path $prep 'LabLauncher.R9.dll')))
    $worker = Join-Path $package 'scripts\six_host_shared_pilot.py'
    $workerArgs = '-I -S -B "' + $worker + '"'
    $service = Start-ProtectedWorker $serviceAccount 'bootstrap' ($workerArgs + ' bootstrap --config-dir "' + $private + '"')
    $servicePhase = 'bootstrap'
    Wait-Pipe $true -Coordinator $service
    $null = Invoke-Helper @($helper,'enroll-bootstrap','--config-dir',$private)
    Stop-Coordinator $service 'bootstrap'
    Wait-Pipe $false
    $null = Invoke-Helper @($helper,'stage-transition','--config-dir',$private)
    $null = Invoke-Helper @($helper,'switch-transition','--config-dir',$private)
    $service = Start-ProtectedWorker $serviceAccount 'shared' ($workerArgs + ' shared --config-dir "' + $private + '"')
    $servicePhase = 'shared'
    Wait-Pipe $true -Coordinator $service
    if ($service.HasExited -or $window.HasExited) { throw 'Shared coordinator or approval window exited.' }
    $taskId = (Invoke-SharedStep '' 'discover_task' @{}).taskId
    if ($taskId -notmatch '^T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}$') { throw 'Shared task was not confirmed.' }
    $regs = Get-Content -LiteralPath (Join-Path $private 'native-registrations.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $null = Invoke-SharedStep $taskId 'register_opencode' @{connection_id=$regs.opencode.id;credential_sha=$regs.opencode.sha256}
    $null = Invoke-SharedStep $taskId 'confirm_plan' @{expected_version=1}
    Write-Host "Task $taskId. Coordinator is live. Enable the DSH pilot component, refresh the preloaded hosts, and open the original test sessions."
    if (-not (Test-PilotConfirmation 'Type READY after DSH and OpenCode are connected (Esc to stop).' 'READY')) {
        throw 'Pilot stopped before host verification.'
    }
    $null = Invoke-SharedStep $taskId 'verify_binding' @{role='dsh'}
    $null = Invoke-SharedStep $taskId 'register_dsh' @{connection_id=$regs.dsh.id;credential_sha=$regs.dsh.sha256}
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do {
        $observed = Invoke-SharedStep $taskId 'binding_status' @{role='opencode'}
        if ($observed.verified) { break }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline -and -not $service.HasExited)
    if (-not $observed.verified) { throw 'OpenCode original session health did not verify.' }
    foreach ($role in @('kimiwork','kimicode','antigravity')) {
        $prompt = "Type READY when the original $role session has loaded the Team up tools."
        for ($round = 0; $round -lt 2; $round++) {
            if (-not (Test-PilotConfirmation $prompt 'READY')) {
                throw 'Pilot stopped before host verification.'
            }
            $observed = Invoke-SharedStep $taskId 'binding_status' @{role=$role}
            if ($observed.verified) { break }
            $binding = (Invoke-SharedStep $taskId 'issue_binding_challenge' @{role=$role}).result
            Write-Host "In $role call trisession_list_tasks once with {""teamup_binding_challenge"":""$($binding.challenge)""}."
            $expires = [DateTimeOffset]::FromUnixTimeSeconds([long][Math]::Ceiling($binding.expiresAt)).UtcDateTime
            $deadline = if ($expires -lt $pilotDeadline) { $expires } else { $pilotDeadline }
            do {
                $observed = Invoke-SharedStep $taskId 'binding_status' @{role=$role}
                if ($observed.verified) { break }
                Start-Sleep -Seconds 2
            } while ([DateTime]::UtcNow -lt $deadline -and -not $service.HasExited)
            if ($observed.verified) { break }
            $prompt = "$role challenge expired. Reload its tools, then type READY for one fresh challenge on this task (Esc to stop)."
        }
        if (-not $observed.verified) { throw "$role original session did not verify before the challenge expired." }
    }
    $null = Invoke-SharedStep $taskId 'dispatch' @{roles=@('codex')}
    foreach ($role in @('dsh','opencode','kimiwork','kimicode','antigravity')) {
        $retry = @{expected_attempt=0;base=$base.pilotBase}
        if ($role -in @('kimiwork','kimicode','antigravity')) { $retry.manual_wake = $true }
        $null = Invoke-SharedStep $taskId 'dispatch' @{roles=@($role);isolated_retry=$retry}
    }
    Write-Host "Task $taskId is reserved. Complete the pilot claim, worktree write, message exchange and handbacks in the test sessions."
    if (-not (Test-PilotConfirmation 'Type REVIEW after inspecting five handbacks and the message exchange.' 'REVIEW')) {
        throw 'Pilot stopped before review.'
    }
    $view = Invoke-SharedStep $taskId 'task_status' @{}
    if ($view.deliveredExchangeCount -lt 1) { throw 'At least one delivered cross-host question and answer is required.' }
    $executors = @($view.branches | Where-Object {$_.role -ne 'codex'})
    if ($executors.Count -ne 5 -or @($executors | Where-Object {$_.handback -ne 'final' -or -not $_.handbackId}).Count) {
        throw 'Five current final handbacks are required before review.'
    }
    foreach ($branch in $executors) {
        $null = Invoke-SharedStep $taskId 'review' @{
            role=$branch.role;decision='accept';attempt_no=[int]$branch.attempt;handback_id=$branch.handbackId
        }
    }
    $codex = @($view.branches | Where-Object {$_.role -eq 'codex'})[0]
    $null = Invoke-SharedStep $taskId 'codex_handback' @{attempt_no=[int]$codex.attempt}
    $view = Invoke-SharedStep $taskId 'task_status' @{}
    $codex = @($view.branches | Where-Object {$_.role -eq 'codex'})[0]
    $null = Invoke-SharedStep $taskId 'review' @{
        role='codex';decision='accept';attempt_no=[int]$codex.attempt;handback_id=$codex.handbackId
    }
    $signScript = Join-Path $signerPackage 'scripts\codex_final_pilot.py'
    Write-Host 'Inspect the six-branch final card in the existing approval window.'
    if ([DateTime]::UtcNow -ge $pilotDeadline) { throw 'Pilot execution window expired.' }
    $signer = Start-ProtectedWorker $signerAccount 'signer' ('-I -S -B "' + $signScript + '" shared-sign-wait "' + $root + '" "' + $taskId + '"')
    $signWaitMs = [int][Math]::Max(0, [Math]::Min(600000, ($pilotDeadline - [DateTime]::UtcNow).TotalMilliseconds))
    if (-not $signer.WaitForExit($signWaitMs)) {
        # Leave startup and the final response a bounded exit allowance without extending approval expiry.
        $exitWaitMs = [int][Math]::Max(0, [Math]::Min(5000, ($pilotDeadline - [DateTime]::UtcNow).TotalMilliseconds))
        if (-not $signer.WaitForExit($exitWaitMs)) { throw 'Independent acceptance did not exit within the trial window.' }
    }
    if ($signer.ExitCode -ne 0) { throw 'Independent acceptance did not commit.' }
    $signedAccepted = $true
} catch {
    $startupError = $_
} finally {
    if (-not $productionInstalled) {
    if ($registeredTasks) {
        try {
            $rbSched = New-Object -ComObject 'Schedule.Service'
            $rbSched.Connect()
            $rbFolder = $rbSched.GetFolder('\')
            foreach ($tName in $registeredTasks) {
                try { $rbFolder.DeleteTask($tName, 0) } catch { $cleanupErrors.Add("Scheduled task rollback requires review: $tName") }
            }
        } catch { $cleanupErrors.Add('Scheduled task rollback requires review.') }
    }
    for ($svcIdx = $productionServices.Count - 1; $svcIdx -ge 0; $svcIdx--) {
        $name = $productionServices[$svcIdx]
        try {
            $controller = Get-Service -Name $name
            try { $running = $controller.Status -ne 'Stopped' }
            finally { $controller.Dispose() }
            if ($running) {
                $null = Invoke-TeamUpSc @('stop',$name)
                Wait-TeamUpWindowsService $name 'Stopped'
            }
            $null = Invoke-TeamUpSc @('delete',$name)
        } catch { $cleanupErrors.Add("Team up production service cleanup needs verification: $name") }
    }
    if ($deploymentPublished) {
        try { Stop-Bridge $bridgePort; $bridgeStopped = $true }
        catch { $cleanupErrors.Add('DSH bridge shutdown requires review. Disable the pilot component in DSH.') }
    }
    if ($service) {
        try { Stop-Coordinator $service $servicePhase } catch { $cleanupErrors.Add('Graceful coordinator stop needs review.') }
    }
    foreach ($proc in @($signer,$service,$window)) {
        if ($proc) {
            try {
                if (-not $proc.HasExited) { $proc.Kill() }
                if (-not $proc.WaitForExit(5000)) { throw 'WaitForExit expired.' }
            } catch { $cleanupErrors.Add('Pilot process exit unconfirmed.') }
        }
    }
    if ($servicePhase -eq 'shared' -and $deploymentPublished) {
        try {
            Wait-Pipe $false 6
            $report = Invoke-Helper @($helper,'closeout-seal','--config-dir',$private)
            $closePath = Join-Path $root 'diagnostics\close.json'
            $report.state | Add-Member -NotePropertyName bridgeStopped -NotePropertyValue $bridgeStopped
            $report.state | Add-Member -NotePropertyName coordinatorPipeGone -NotePropertyValue $true
            [IO.File]::WriteAllText($closePath, ($report.state | ConvertTo-Json -Depth 30), [Text.UTF8Encoding]::new($false))
            Set-TrustedOwner $closePath
            if (-not $report.state.writeAccessRevoked) { $cleanupErrors.Add('Worktree closeout needs verification.') }
            if ($report.state.ledgerEvidenceError -or ($signedAccepted -and -not $report.state.ledgerEvidence.finalAcceptance)) {
                $cleanupErrors.Add('Persisted closeout evidence did not verify.')
            }
        } catch { $cleanupErrors.Add('Protected closeout failed.') }
    }
    foreach ($keyPath in @((Join-Path $prep 'tls\dsh-bridge.key'),(Join-Path $root 'public\dsh-runtime\dsh-bridge.key'))) {
        try {
            if (Test-Path -LiteralPath $keyPath -PathType Leaf) { Remove-Item -LiteralPath $keyPath -Force }
            if (Test-Path -LiteralPath $keyPath) { throw 'TLS key remains.' }
        } catch { $cleanupErrors.Add('DSH TLS key cleanup failed.') }
    }
    if ($keysKnownAbsent -and $python -and $keyTool) {
        foreach ($name in $keyNames) {
            try {
                if ((Invoke-Helper @($keyTool,'cleanup',$name)).exists -ne $false) { throw 'Key remains.' }
            } catch { $cleanupErrors.Add('Pilot key cleanup failed: ' + $name) }
        }
    }
    $productionServicesRemoved = $false
    if ($InstallProduction) {
        try {
            $productionServicesRemoved = -not (Get-Service | Where-Object { $_.Name -in $productionServices })
        } catch { $cleanupErrors.Add('Production service removal could not be confirmed.') }
    }
    foreach ($entry in @($serviceAccount,$signerAccount,$verifierAccount)) {
        if ($entry) {
            try {
                Disable-LocalUser -SID $entry.Account.Sid
                if ((Get-LocalUser -SID $entry.Account.Sid).Enabled) { throw 'Pilot account remains enabled.' }
                if ($InstallProduction) {
                    if (-not $productionServicesRemoved) { throw 'Production services still present or unverified.' }
                    Remove-LocalUser -SID $entry.Account.Sid
                    if (Get-LocalUser | Where-Object { $_.SID -eq $entry.Account.Sid }) {
                        throw 'Production account remains.'
                    }
                }
            } catch { $cleanupErrors.Add("Account rollback requires review: $($entry.Account.Name)") }
        }
    }
    if ($dataRootRegistryMutated) {
        try {
            $hklmRb = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
            try {
                $rbSub = $hklmRb.OpenSubKey('SOFTWARE\TeamUp', $true)
                if ($null -ne $rbSub) {
                    try {
                        if ($priorDataRootState.Exists -and $null -ne $priorDataRootState.Kind) {
                            $rbSub.SetValue('ProtectedDataRoot', $priorDataRootState.Raw, $priorDataRootState.Kind)
                        } elseif ($rbSub.GetValueNames() -contains 'ProtectedDataRoot') {
                            $rbSub.DeleteValue('ProtectedDataRoot', $false)
                        }
                    } finally { $rbSub.Dispose() }
                }
            } finally { $hklmRb.Dispose() }
        } catch { $cleanupErrors.Add('ProtectedDataRoot registry rollback requires review.') }
    }
    if ($InstallProduction) {
        foreach ($path in @($root, $prep)) {
            if (Test-Path -LiteralPath $path) {
                Write-Warning ('Incomplete production directory preserved for diagnostics: ' + $path +
                    '. Remove the verified failed directory before retrying this tag, or use a new frozen bundle.')
            }
        }
    }
    foreach ($failure in $cleanupErrors) { Write-Warning $failure }
    }
}
if ($startupError) { throw $startupError }
if ($cleanupErrors.Count -gt 0) { throw 'Pilot cleanup requires review. The protected test root is preserved.' }
if ($signedAccepted) { Write-Host "Shared pilot acceptance committed. Evidence is under $root\diagnostics." }
