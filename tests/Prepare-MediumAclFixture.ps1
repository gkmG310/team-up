param([Parameter(Mandatory=$true)][ValidatePattern('^[a-f0-9]{8}$')][string]$Tag,
      [Parameter(Mandatory=$true)][string]$Report)
$ErrorActionPreference='Stop'
$BA='S-1-5-32-544'
$SY='S-1-5-18'
$service='S-1-5-19'
$current=[Security.Principal.WindowsIdentity]::GetCurrent()
if(-not ([Security.Principal.WindowsPrincipal]::new($current)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){
  throw 'Fixture setup requires the Windows elevated setup token.'
}
$root=Join-Path $env:ProgramData ('TeamUpR9MediumAcl-'+$Tag)
if(Test-Path -LiteralPath $root){throw 'Isolated fixture already exists.'}
$desktop='TeamUpR9ApproveFixture_'+$Tag
function Lock-Target([string]$Path,[bool]$Container) {
  $acl=Get-Acl -LiteralPath $Path
  $acl.SetAccessRuleProtection($true,$false)
  @($acl.Access) | ForEach-Object {$acl.RemoveAccessRuleSpecific($_)}
  $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($BA))
  $inherit=if($Container){[Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'}else{[Security.AccessControl.InheritanceFlags]::None}
  foreach($sid in @($BA,$SY,$service)) {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
      [Security.Principal.SecurityIdentifier]::new($sid),'FullControl',$inherit,'None','Allow'))
  }
  Set-Acl -LiteralPath $Path -AclObject $acl
}
$null=New-Item -ItemType Directory -Path $root
Lock-Target $root $true
$paths=@($root)
foreach($name in @('state','state\real','private','deployment')){
  $p=Join-Path $root $name
  $null=New-Item -ItemType Directory -Path $p
  Lock-Target $p $true
  $paths+=@($p)
}
foreach($name in @('state\real\hub.sqlite3','state\proofs.sqlite3','private\deployment.json')){
  $p=Join-Path $root $name
  [IO.File]::WriteAllText($p,'Team up ACL test fixture, no credentials.')
  Lock-Target $p $false
  $paths+=@($p)
}
$aclRows=@(foreach($p in $paths){
  $a=Get-Acl -LiteralPath $p
  $owner=$a.GetOwner([Security.Principal.SecurityIdentifier]).Value
  $ids=@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | ForEach-Object {$_.IdentityReference.Value} | Sort-Object -Unique)
  [pscustomobject]@{path=$p;ownerAllowed=($owner -in @($BA,$SY,$service));
    trusteeCount=$ids.Count;onlyAllowed=(0 -eq @($ids|Where-Object {$_ -notin @($BA,$SY,$service)}).Count);
    concreteDesktopUserPresent=($owner -eq $current.User.Value -or $ids -contains $current.User.Value)}
})
Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class TeamUpDesktopFixture {
 [StructLayout(LayoutKind.Sequential)] struct SA { public int Length; public IntPtr Descriptor; public int Inherit; }
 [DllImport("advapi32", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(string s, int r, out IntPtr sd, out int size);
 [DllImport("user32", CharSet=CharSet.Unicode, SetLastError=true)] static extern IntPtr CreateDesktop(string n, IntPtr a, IntPtr b, uint f, uint access, ref SA sa);
 [DllImport("user32", SetLastError=true)] public static extern bool CloseDesktop(IntPtr d);
 [DllImport("kernel32")] static extern IntPtr LocalFree(IntPtr h);
 public static IntPtr Create(string name) {
   IntPtr sd; int len;
   if(!ConvertStringSecurityDescriptorToSecurityDescriptor("O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)",1,out sd,out len)) throw new Win32Exception();
   try {
     SA sa = new SA {Length=Marshal.SizeOf(typeof(SA)), Descriptor=sd, Inherit=0};
     IntPtr d=CreateDesktop(name,IntPtr.Zero,IntPtr.Zero,0,0x10000000,ref sa);
     if(d==IntPtr.Zero) throw new Win32Exception();
     return d;
   } finally { LocalFree(sd); }
 }
}
"@
$h=[TeamUpDesktopFixture]::Create($desktop)
try {
  [ordered]@{tag=$Tag;root=$root;approverDesktopFixture=$desktop;
    actualApprovalWindow=$false;serviceAclTrustee='LocalService fixture';acl=$aclRows;
    realDshOperations=0;changedDshToken=$false;productionOperations=0} |
    ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Report -Encoding UTF8
  $deadline=(Get-Date).AddMinutes(4)
  while (!(Test-Path -LiteralPath ($Report+'.done')) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 250
  }
} finally { [void][TeamUpDesktopFixture]::CloseDesktop($h) }
