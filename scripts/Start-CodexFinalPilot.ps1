# Start the final-only pilot on the current Windows desktop.
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{8}$')][string]$Tag,
    [Parameter(Mandatory)][string]$Bundle,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ManifestSha256,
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
    throw 'Run elevated once from the original desktop account.'
}
$data = [Environment]::GetFolderPath('CommonApplicationData')
if ((Get-Item -LiteralPath $data -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'ProgramData must not be a reparse point.'
}
$root = Join-Path $data ('TeamUpR9CodexFinal-' + $Tag)
$public = Join-Path $data ('TeamUpR9CodexFinalPublic-' + $Tag)
$coordinatorName = 'tu9fc' + $Tag
$signerName = 'tu9fs' + $Tag
$pipe = '\\.\pipe\teamup-r9-codex-final-' + $Tag
if ((Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath $public) -or
    (Get-LocalUser -Name $coordinatorName -ErrorAction SilentlyContinue) -or
    (Get-LocalUser -Name $signerName -ErrorAction SilentlyContinue) -or
    ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe)) { throw 'Pilot tag is already in use.' }

$manifest = Join-Path $Bundle 'manifest.json'
if ((Get-FileHash -LiteralPath $manifest).Hash -ne $ManifestSha256) {throw 'Unpinned manifest'}
$pins = Get-Content -LiteralPath $manifest -Raw -Encoding UTF8 | ConvertFrom-Json
if ($pins.tag -ne $Tag -or $pins.desktopSid -ne $desktopSid -or $pins.desktopSession -ne $desktopSession) {
    throw 'Pilot must run under the enrolled interactive identity'
}
function New-PilotAccount([string]$Name) {
    $password = ConvertTo-SecureString ('Cdx9!' + [guid]::NewGuid().ToString('N') + 'aZ!') -AsPlainText -Force
    $account = New-LocalUser -Name $Name -Password $password -AccountExpires ((Get-Date).AddMinutes(26))
    $users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
    if (-not (Get-LocalGroupMember -SID $users | Where-Object {$_.SID.Value -eq $account.Sid.Value})) {
        Add-LocalGroupMember -SID $users -Member $account
    }
    [pscustomobject]@{ Account = $account; Credential = [PSCredential]::new($Name,$password) }
}
function Allow-RootTraversal($account) {
    $acl=Get-Acl -LiteralPath $root
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $account.Sid,'ReadAndExecute','None','None','Allow'))
    Set-Acl -LiteralPath $root -AclObject $acl
}
function Start-PilotWorker($context,[string]$Action,[string]$Area,[string]$Install) {
    [TeamUpR9PilotLauncher]::Init(('TeamUpR9Final_' + $Area + '_' + $Tag), $context.Account.Sid.Value)
    $args = '-I -S -B "' + (Join-Path $Install 'scripts/codex_final_pilot.py') + '" ' +
        $Action + ' "' + $root + '" "' + $public + '"'
    return [TeamUpR9PilotLauncher]::Start($context.Account.Name, $env:COMPUTERNAME,
        $context.Credential.GetNetworkCredential().Password,(Join-Path $Install 'runtime/python.exe'),$args,$Install)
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

PilotDirectory $root
foreach($n in @('candidate.zip','LabLauncher.R9.dll','machine_key_probe.py','target.json')){
    Copy-Pinned (Join-Path $Bundle $n) (Join-Path $root $n) $pins.files.$n
}
$runtime=Join-Path $root 'runtime.zip'
Copy-Pinned $RuntimeArchive $runtime '53E11437B29D1852B73B9E39D7839C4E0A915E7B0BD96AAD04396027C6241669'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$coordinator = $null
$acceptor = $null
$service = $null
$signer = $null
$window = $null
$keyCreated = $false
$key = 'teamup-codex-receipt-lab-' + [guid]::NewGuid().ToString('N')
try {
    $coordinator = New-PilotAccount $coordinatorName
    $acceptor = New-PilotAccount $signerName
    $sid = $coordinator.Account.Sid.Value
    $signerSid = $acceptor.Account.Sid.Value
    Allow-RootTraversal $coordinator.Account
    Allow-RootTraversal $acceptor.Account
    $approval=Join-Path $root 'approval'
    $package=Join-Path $root 'package'
    PilotDirectory $approval
    PilotDirectory $package @{$sid='ReadAndExecute';$signerSid='ReadAndExecute'}
    PilotDirectory $public @{$desktopSid='ReadAndExecute';$sid='ReadAndExecute';$signerSid='ReadAndExecute'}
    PilotDirectory (Join-Path $public 'ready') @{$desktopSid='ReadAndExecute';$sid='Modify';$signerSid='ReadAndExecute'}
    PilotDirectory (Join-Path $root 'private') @{$sid='ReadAndExecute'}
    foreach($folder in @('state','state\real','work')){
        PilotDirectory (Join-Path $root $folder) @{$sid='FullControl'}
    }
    PilotDirectory (Join-Path $root 'decisions') @{$signerSid='ReadAndExecute'}
    PilotDirectory (Join-Path $root 'signer-output') @{$signerSid='Modify'}
    foreach($install in @($approval,$package)){
        [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $root 'candidate.zip'),$install)
        Expand-PinnedPython $runtime $install
    }
    $python=Join-Path $approval 'runtime\python.exe'
    $helper=Join-Path $approval 'scripts\codex_final_pilot.py'
    $keyTool=Join-Path $approval 'machine_key_probe.py'
    Copy-Item -LiteralPath (Join-Path $root 'machine_key_probe.py') -Destination $keyTool
    $pub = (Invoke-PilotPython @($keyTool,'provision',$key,'--sid',$signerSid) | ConvertFrom-Json).public
    $keyCreated=$true
    if($pub -notmatch '^[a-f0-9]{128}$'){throw 'Invalid public key'}
    Invoke-PilotPython @($helper,'prepare',$root,$public,(Join-Path $root 'target.json'),$Tag,$sid,$signerSid,$desktopSid,$key,$pub)
    $icacls=Join-Path $env:SystemRoot 'System32\icacls.exe'
    foreach($folder in @($root,$public)){
        & $icacls (Join-Path $folder '*') /setowner ('*' + $admin) /T /Q | Out-Null
        if($LASTEXITCODE -ne 0){throw 'Could not pin the pilot owner'}
    }
    $uiArgs=@('-I','-S','-B',('"' + $helper + '"'),'window',('"' + $root + '"'))
    $window=Start-Process -FilePath $python -ArgumentList $uiArgs -WorkingDirectory $approval -WindowStyle Hidden -PassThru
    $null=[Reflection.Assembly]::Load([IO.File]::ReadAllBytes((Join-Path $root 'LabLauncher.R9.dll')))
    $service=Start-PilotWorker $coordinator 'serve' 'coordinator' $package
    $deadline=[DateTime]::UtcNow.AddSeconds(55)
    while(-not $service.HasExited -and -not $window.HasExited -and -not ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe) -and
          [DateTime]::UtcNow -lt $deadline){Start-Sleep -Milliseconds 250}
    if($service.HasExited -or $window.HasExited -or -not ([IO.Directory]::GetFiles('\\.\pipe\') -contains $pipe)){
        if(Test-Path -LiteralPath (Join-Path $root 'state\serve.log')){
            Copy-Item -LiteralPath (Join-Path $root 'state\serve.log') -Destination (Join-Path $Bundle 'bootstrap-diagnostic.log')
        }
        if(Test-Path -LiteralPath (Join-Path $root 'window.log')){
            Copy-Item -LiteralPath (Join-Path $root 'window.log') -Destination (Join-Path $Bundle 'window-diagnostic.log')
        }
        throw 'Protected coordinator or confirmation window unavailable'
    }
    Invoke-PilotPython @($helper,'enroll',$root,$public)
    [IO.File]::WriteAllText((Join-Path $Bundle 'stage.txt'),'ready-for-exact-original-request')
    $request=Join-Path $Bundle 'original-request.json'
    $deadline=[DateTime]::UtcNow.AddMinutes(12)
    while(-not $service.HasExited -and -not $window.HasExited -and -not (Test-Path -LiteralPath $request) -and
          [DateTime]::UtcNow -lt $deadline){Start-Sleep -Milliseconds 400}
    if($service.HasExited -or $window.HasExited -or -not (Test-Path -LiteralPath $request)){throw 'No verified original request'}
    Invoke-PilotPython @($helper,'stage',$root,$public,$request)
    [IO.File]::WriteAllText((Join-Path $Bundle 'stage.txt'),'approval-card-ready')
    $decision=Join-Path $root 'decisions\decision.json'
    $deadline=[DateTime]::UtcNow.AddSeconds(136)
    while(-not $service.HasExited -and -not $window.HasExited -and -not (Test-Path -LiteralPath $decision) -and
          [DateTime]::UtcNow -lt $deadline){Start-Sleep -Milliseconds 400}
    if($service.HasExited -or $window.HasExited -or -not (Test-Path -LiteralPath $decision) -or
       (Get-Content -LiteralPath $decision -Raw -Encoding UTF8 | ConvertFrom-Json).state -ne 'approved'){
        throw 'No explicit approval for this original request'
    }
    $signer=Start-PilotWorker $acceptor 'sign' 'acceptor' $package
    if(-not $signer.WaitForExit(48000) -or $signer.ExitCode -ne 0){
        if(Test-Path -LiteralPath (Join-Path $root 'signer-output\signer.log')){
            Copy-Item -LiteralPath (Join-Path $root 'signer-output\signer.log') -Destination (Join-Path $Bundle 'signer-diagnostic.log')
        }
        throw 'Independent signer did not close'
    }
    Invoke-PilotPython @($helper,'verify',$root,$public,(Join-Path $Bundle 'final-evidence.json'))
} finally {
    try {
        foreach($proc in @($signer,$service,$window)){
            if($proc -and -not $proc.HasExited){$proc.Kill();$proc.WaitForExit(5000) | Out-Null}
        }
    } finally {
        try {
            if($keyCreated){Invoke-PilotPython @($keyTool,'cleanup',$key)}
        } finally {
            foreach($entry in @($coordinator,$acceptor)){
                if($entry){Disable-LocalUser -SID $entry.Account.Sid}
            }
        }
    }
}
