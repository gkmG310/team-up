# Run in Windows PowerShell elevated from the original desktop.
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{8}$')][string]$Tag,
    [Parameter(Mandatory)][string]$Target,
    [Parameter(Mandatory)][string]$Bundle,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ManifestSha256,
    [ValidateSet('KimiWork','KimiCode','Antigravity')][string]$PilotHost = 'KimiWork',
    [string]$RuntimeArchive = 'C:\ProgramData\TeamUpR9Pilot-7e8d3a41\runtime.zip'
)
$ErrorActionPreference = 'Stop'
$admin = 'S-1-5-32-544'
$system = 'S-1-5-18'
$desktop = [Security.Principal.WindowsIdentity]::GetCurrent()
$desktopSid = $desktop.User.Value
$desktopSession = [Diagnostics.Process]::GetCurrentProcess().SessionId
if ($desktopSession -lt 1 -or -not ([Security.Principal.WindowsPrincipal]::new($desktop)).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run once elevated from the original interactive desktop account.'
}
$data = [Environment]::GetFolderPath('CommonApplicationData')
if ((Get-Item -LiteralPath $data -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'ProgramData must not be a reparse point.'
}
$codePilot = $PilotHost -eq 'KimiCode'
$agPilot = $PilotHost -eq 'Antigravity'
$short = if ($agPilot) {'ag'} elseif ($codePilot) {'kc'} else {'kw'}
$role = $PilotHost.ToLowerInvariant()
$root = Join-Path $data ("TeamUpR9" + $PilotHost + '-' + $Tag)
$public = Join-Path $data ("TeamUpR9" + $PilotHost + 'Public-' + $Tag)
$name = 'tu9' + $short + $Tag
$pipe = '\\.\pipe\teamup-r9-' + $short + '-' + $Tag
if ((Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath $public) -or
    (Get-LocalUser -Name $name -ErrorAction SilentlyContinue) -or
    ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe)) {
    throw 'Pilot tag is already in use.'
}

function PilotDirectory([string]$Path, [hashtable]$Extra = @{}) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($admin))
    $rules = @{$admin='FullControl'; $system='FullControl'}
    foreach ($who in $Extra.Keys) { $rules[$who] = $Extra[$who] }
    foreach ($who in $rules.Keys) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($who), $rules[$who],
            'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    $item = [IO.Directory]::CreateDirectory($Path, $acl)
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-Acl -LiteralPath $Path).GetSecurityDescriptorSddlForm('Owner,Access') -ne
        $acl.GetSecurityDescriptorSddlForm('Owner,Access')) { throw 'Pilot ACL did not match.' }
}

function Copy-Pinned([string]$Source, [string]$Dest, [string]$Sha) {
    Copy-Item -LiteralPath $Source -Destination $Dest
    if ($Sha -notmatch '^[a-fA-F0-9]{64}$' -or (Get-FileHash -LiteralPath $Dest).Hash -ne $Sha) {
        throw ('SHA-256 mismatch for ' + (Split-Path -Leaf $Dest))
    }
}

function Invoke-PilotPython([string[]]$Arguments) {
    $result = & $python -I -S -B @Arguments
    if ($LASTEXITCODE -ne 0) { throw ('Protected Python failed, exit ' + $LASTEXITCODE) }
    return $result
}

function Expand-PinnedPython([string]$Archive, [string]$Destination) {
    $runtimeRoot = [IO.Path]::GetFullPath((Join-Path $Destination 'runtime')) + '\'
    $zip = [IO.Compression.ZipFile]::OpenRead($Archive)
    try {
        foreach ($entry in $zip.Entries) {
            $name = $entry.FullName.Replace('\', '/')
            if (-not $name.StartsWith('runtime/', [StringComparison]::Ordinal) -or -not $entry.Name) {continue}
            $path = [IO.Path]::GetFullPath((Join-Path $Destination $name))
            if (-not $path.StartsWith($runtimeRoot, [StringComparison]::OrdinalIgnoreCase)) {
                throw 'Invalid runtime archive path.'
            }
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $path, $false)
        }
    } finally {
        $zip.Dispose()
    }
    if (-not (Test-Path -LiteralPath (Join-Path $runtimeRoot 'python.exe') -PathType Leaf)) {
        throw 'Pinned Python executable is missing.'
    }
}

function Assert-KimiBaseline($HostPins, [int]$SessionId) {
    $processName = if ($agPilot) {'Antigravity'} elseif ($codePilot) {'Kimi Code'} else {'Kimi'}
    $main = @(Get-Process -Name $processName -ErrorAction SilentlyContinue | Where-Object {
        $_.SessionId -eq $SessionId -and $_.MainWindowHandle -ne 0
    })
    if ($main.Count -ne 1 -or $main[0].Path -ne $HostPins.exe.path -or
        $main[0].MainModule.FileVersionInfo.ProductVersion -ne $HostPins.version) {
        throw 'The visible app process does not match the enrolled pilot desktop.'
    }
    $files = @($HostPins.exe, $HostPins.asar)
    if ($agPilot) {$files += $HostPins.languageServer}
    elseif (-not $codePilot) {$files += $HostPins.kernel}
    foreach ($file in $files) {
        if ($file.sha256 -notmatch '^[a-fA-F0-9]{64}$' -or
            (Get-FileHash -LiteralPath $file.path).Hash -ne $file.sha256) {
            throw 'An installation file does not match the pilot baseline.'
        }
    }
}

$manifestBytes = [IO.File]::ReadAllBytes((Join-Path $Bundle 'manifest.json'))
$manifestHasher = [Security.Cryptography.SHA256]::Create()
try {
    $actualManifestSha = [BitConverter]::ToString($manifestHasher.ComputeHash($manifestBytes)).Replace('-', '')
} finally {
    $manifestHasher.Dispose()
}
if ($actualManifestSha -ne $ManifestSha256) { throw 'SHA-256 mismatch for manifest.json' }
$pins = [Text.Encoding]::UTF8.GetString($manifestBytes) | ConvertFrom-Json
if ($pins.desktopSid -ne $desktopSid -or $pins.desktopSession -ne $desktopSession -or $pins.tag -ne $Tag) {
    throw 'The elevation identity, Windows session or pilot tag does not match the manifest.'
}
$hostPins = if ($agPilot) {$pins.antigravity} elseif ($codePilot) {$pins.kimiCode} else {$pins.kimiWork}
Assert-KimiBaseline $hostPins $desktopSession
PilotDirectory $root
[IO.File]::WriteAllBytes((Join-Path $root 'manifest.json'), $manifestBytes)
foreach ($file in @('candidate.zip','LabLauncher.R9.dll','machine_key_probe.py')) {
    Copy-Pinned (Join-Path $Bundle $file) (Join-Path $root $file) $pins.files.$file
}
$runtime = Join-Path $root 'runtime.zip'
Copy-Pinned $RuntimeArchive $runtime '53E11437B29D1852B73B9E39D7839C4E0A915E7B0BD96AAD04396027C6241669'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$candidate = Join-Path $root 'candidate.zip'
$package = Join-Path $root 'package'
$approval = Join-Path $root 'approval'
[IO.Compression.ZipFile]::ExtractToDirectory($candidate, $approval)
Expand-PinnedPython $runtime $approval
$python = Join-Path $approval 'runtime\python.exe'
$helper = Join-Path $approval 'scripts/kimiwork_pilot.py'
$metadata = Join-Path $root 'target.json'
if ($codePilot -or $agPilot) { Copy-Pinned $Target $metadata $pins.files.'target.json' }
else { Copy-Item -LiteralPath $Target -Destination $metadata }
Invoke-PilotPython @($helper, 'target', $metadata)
$hostVersion = (Get-Content -LiteralPath $metadata -Raw -Encoding UTF8 | ConvertFrom-Json).hostVersion

$account = $null
$service = $null
$window = $null
$keyCreated = $false
$key = 'teamup-' + $role + '-receipt-lab-' + [guid]::NewGuid().ToString('N')
try {
    $password = ConvertTo-SecureString ('Kw9!' + [guid]::NewGuid().ToString('N') + 'aZ!') -AsPlainText -Force
    $account = New-LocalUser -Name $name -Password $password -AccountExpires ((Get-Date).AddMinutes(35))
    $sid = $account.Sid.Value
    $users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
    if (-not (Get-LocalGroupMember -SID $users | Where-Object {$_.SID.Value -eq $sid})) {
        Add-LocalGroupMember -SID $users -Member $account
    }
    # The approval install remains a separate administrator/SYSTEM-only tree.
    $parentAcl = Get-Acl -LiteralPath $root
    $parentAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $account.Sid, 'ReadAndExecute', 'None', 'None', 'Allow'))
    Set-Acl -LiteralPath $root -AclObject $parentAcl
    PilotDirectory $package @{$sid='ReadAndExecute'}
    PilotDirectory $public @{$desktopSid='ReadAndExecute'; $sid='ReadAndExecute'}
    foreach ($folder in @('private','private\mcp')) {
        PilotDirectory (Join-Path $root $folder) @{$sid='ReadAndExecute'}
    }
    foreach ($folder in @('state','state\real','diagnostics','worktree-main','staging.git','attempts')) {
        PilotDirectory (Join-Path $root $folder) @{$sid='FullControl'}
    }
    [IO.Compression.ZipFile]::ExtractToDirectory($candidate, $package)
    Expand-PinnedPython $runtime $package
    $client = Join-Path $public 'client'
    [IO.Compression.ZipFile]::ExtractToDirectory($candidate, $client)
    Expand-PinnedPython $runtime $client
    $keyTool = Join-Path $approval 'machine_key_probe.py'
    Copy-Item -LiteralPath (Join-Path $root 'machine_key_probe.py') -Destination $keyTool
    $created = Invoke-PilotPython @($keyTool, 'provision', $key, '--sid', $sid)
    $keyCreated = $true
    $publicKey = ($created | ConvertFrom-Json).public
    if ($publicKey -notmatch '^[a-f0-9]{128}$') { throw 'Pilot signer public key is invalid.' }
    Invoke-PilotPython @($helper, 'prepare', $root, $public, $metadata,
        $Tag, $sid, $desktopSid, [string]$desktopSession, $key, $publicKey)
    $icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'
    foreach ($folder in @($root,$public)) {
        & $icacls (Join-Path $folder '*') /setowner ('*' + $admin) /T /Q | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Pilot owner check failed.' }
    }
    $uiArgs = @('-I','-S','-B', ('"' + (Join-Path $approval 'scripts/approval_window.py') + '"'),
        '--config-dir', ('"' + $public + '"'), 'window', '--same-desktop-high')
    $window = Start-Process -FilePath $python -ArgumentList $uiArgs -WorkingDirectory $approval -WindowStyle Hidden -PassThru
    $null = [Reflection.Assembly]::Load([IO.File]::ReadAllBytes((Join-Path $root 'LabLauncher.R9.dll')))
    [TeamUpR9PilotLauncher]::Init(('TeamUpR9' + $short.ToUpperInvariant() + '_' + $Tag), $sid)
    $credential = [PSCredential]::new($name, $password)
    $serviceArgs = '-I -S -B "' + (Join-Path $package 'scripts/kimiwork_pilot.py') + '" serve "' +
        $root + '" ' + $Tag + ' ' + $hostVersion
    $service = [TeamUpR9PilotLauncher]::Start($name, $env:COMPUTERNAME,
        $credential.GetNetworkCredential().Password, (Join-Path $package 'runtime/python.exe'), $serviceArgs, $package)
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while (-not $service.HasExited -and -not $window.HasExited -and
           -not ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe) -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 250
    }
    if ($service.HasExited -or $window.HasExited -or -not ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe)) {
        throw 'Coordinator or High IL approval window is not ready.'
    }
    Invoke-PilotPython @($helper, 'ready', $public)
    $ready = Get-Content -LiteralPath (Join-Path $root 'diagnostics\ready.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $ready | Add-Member -NotePropertyName plugin -NotePropertyValue (Join-Path $public ('teamup-' + $short + '-r9.zip'))
    $pluginFolder = if ($agPilot) {'pilot-plugin\teamupagr9pilot'} else {'pilot-plugin'}
    $ready | Add-Member -NotePropertyName pluginDirectory -NotePropertyValue (Join-Path $public $pluginFolder)
    [IO.File]::WriteAllText((Join-Path $public 'pilot-ready.json'), ($ready | ConvertTo-Json))
    $ready
    $deadline = [DateTime]::UtcNow.AddMinutes(25)
    while (-not $service.HasExited -and -not $window.HasExited -and [DateTime]::UtcNow -lt $deadline) {
        if ($codePilot -or $agPilot) {
            $status = Join-Path $Bundle 'status.json'
            try {
                Invoke-PilotPython @($helper,'observe-code',$root,$public,$status,$role)
                $observed = Get-Content -LiteralPath $status -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($observed.state -eq 'handed_back' -and $observed.signedTools.Count -eq 2 -and
                    (Test-Path -LiteralPath (Join-Path $Bundle 'finish-signal'))) { break }
            } catch {
                Write-Warning 'Pilot observation is temporarily unavailable.'
            }
        }
        Start-Sleep -Seconds 1
    }
} finally {
    try {
        try {
            if ($service -and -not $service.HasExited) { $service.Kill() }
            if ($service -and -not $service.WaitForExit(5000)) { throw 'Coordinator exit is unconfirmed.' }
        } finally {
            try { if ($window -and -not $window.HasExited) { $window.Kill() } }
            catch { Write-Warning 'Approval window exit could not be confirmed.' }
        }
        if (Test-Path -LiteralPath (Join-Path $root 'diagnostics\ready.json')) {
            Invoke-PilotPython @($helper, 'stop', $root, $role)
            if ($codePilot -or $agPilot) {
                Invoke-PilotPython @($helper,'export-code',$root,(Join-Path $Bundle 'final-evidence.json'),$role)
            }
        }
    } finally {
        try {
            if ($keyCreated) { Invoke-PilotPython @($keyTool, 'cleanup', $key) }
        } finally {
            if ($account) { Disable-LocalUser -SID $account.Sid }
        }
    }
}

if ($codePilot -or $agPilot) {
    $proof = Get-Content -LiteralPath (Join-Path $Bundle 'final-evidence.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($proof.state -ne 'handed_back' -or $proof.signedTools.Count -ne 2 -or $proof.humanApprovalsUsed -ne 2 -or
        $proof.receiptCounts.claim -ne 1 -or $proof.receiptCounts.handback -ne 1 -or
        -not $proof.writeAccessRevoked -or -not $proof.artifactSha256 -or $proof.attempt -ne 1) {
        throw 'The desktop pilot closed with incomplete proof.'
    }
}
