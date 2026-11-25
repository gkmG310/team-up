param([Parameter(Mandatory=$true)][ValidatePattern('^[a-f0-9]{8}$')][string]$Tag,
      [Parameter(Mandatory=$true)][string]$Archive,
      [Parameter(Mandatory=$true)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ExpectedSha)
$ErrorActionPreference='Stop'
$BA='S-1-5-32-544'
$SY='S-1-5-18'
$root=Join-Path $env:ProgramData ('TeamUpR9HighWindow-'+$Tag)
if(Test-Path -LiteralPath $root){throw 'Fixture already exists.'}
$null=New-Item -ItemType Directory -Path $root
$acl=Get-Acl -LiteralPath $root
$acl.SetAccessRuleProtection($true,$false)
@($acl.Access) | ForEach-Object {$acl.RemoveAccessRuleSpecific($_)}
$acl.SetOwner([Security.Principal.SecurityIdentifier]::new($BA))
foreach($sid in @($BA,$SY)){
  $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new($sid),'FullControl',
    'ContainerInherit,ObjectInherit','None','Allow'))
}
Set-Acl -LiteralPath $root -AclObject $acl
$reportDir=Join-Path $root 'evidence'
$null=New-Item -ItemType Directory -Path $reportDir
$reportAcl=Get-Acl -LiteralPath $reportDir
$reportAcl.SetOwner([Security.Principal.SecurityIdentifier]::new($BA))
$reportAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
  [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545'),'ReadAndExecute',
  'ContainerInherit,ObjectInherit','None','Allow'))
Set-Acl -LiteralPath $reportDir -AclObject $reportAcl
$Report=Join-Path $reportDir 'ready.json'
$python=Join-Path $root 'runtime'
try{
  $staged=Join-Path $root 'fixture.zip'
  Copy-Item -LiteralPath $Archive -Destination $staged
  if((Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash -ne $ExpectedSha){throw 'Fixture SHA-256 mismatch'}
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  [IO.Compression.ZipFile]::ExtractToDirectory($staged,$root)
  & "$env:SystemRoot\System32\icacls.exe" (Join-Path $root '*') /setowner ('*'+$BA) /T /Q | Out-Null
  if($LASTEXITCODE -ne 0){throw 'Cannot assign fixture owner to Administrators group'}
  Set-Location -LiteralPath $root
  $env:PATH=Join-Path $env:SystemRoot 'System32'
  & (Join-Path $python 'python.exe') -I -S -B (Join-Path $root 'tests/high_approval_window_fixture.py') $Report
  if($LASTEXITCODE -ne 0){throw ('High IL fixture exited '+$LASTEXITCODE)}
}catch{
  $_.Exception.Message | Set-Content -LiteralPath ($Report+'.error') -Encoding UTF8
  throw
}
