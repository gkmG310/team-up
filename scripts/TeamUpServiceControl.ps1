param(
    [Parameter(Mandatory)][ValidateSet('Start','Stop','Status')][string]$Action,
    [Parameter(Mandatory)][string]$Root
)
$ErrorActionPreference = 'Stop'
$common = [Environment]::GetFolderPath('CommonApplicationData')
$full = [IO.Path]::GetFullPath($Root)
if ((Split-Path -Parent $full) -cne $common -or
    (Split-Path -Leaf $full) -cnotmatch '^TeamUpR9SixProd-[a-f0-9]{8}$' -or
    ((Get-Item -LiteralPath $full -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Installed Team up production root is required.'
}
$units = @(
    @{ Name='TeamUpCoordinator'; Package='package'; Worker='coordinator'; Account='teamup_coord' },
    @{ Name='TeamUpSigner'; Package='signer-package'; Worker='signer'; Account='teamup_signer' }
)
foreach ($unit in $units) {
    $packagePath = Join-Path $full $unit.Package
    $image = '"' + (Join-Path $packagePath 'runtime\python.exe') + '" -I -S -B "' +
        (Join-Path $packagePath 'scripts\shared_service.py') + '" ' + $unit.Worker + ' --root "' + $full + '"'
    $registered = Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $unit.Name)
    if ($registered.ImagePath -ne $image -or $registered.ObjectName -notin @(
            ('.\' + $unit.Account), ($env:COMPUTERNAME + '\' + $unit.Account))) {
        throw ('Unexpected SCM configuration for ' + $unit.Name)
    }
}
$sc = Join-Path $env:SystemRoot 'System32\sc.exe'
function Set-TeamUpState([string]$Verb, [string]$Name, [ServiceProcess.ServiceControllerStatus]$State) {
    $instance = Get-Service -Name $Name
    try {
        if ($instance.Status -ne $State) {
            & $sc $Verb $Name
            if ($LASTEXITCODE -ne 0) { throw ('SCM rejected ' + $Verb + ' with Win32 code ' + $LASTEXITCODE) }
            $instance.WaitForStatus($State, [TimeSpan]::FromSeconds(45))
        }
    } finally { $instance.Dispose() }
}
function Confirm-TeamUpStopped([string]$Name) {
    if (-not ('TeamUpServiceStatus' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class TeamUpServiceStatus {
    [StructLayout(LayoutKind.Sequential)]
    private struct Status {
        public uint Type, State, Controls, ExitCode, ServiceExitCode, CheckPoint, WaitHint;
    }
    [DllImport("advapi32", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern IntPtr OpenSCManager(string machine, string database, uint access);
    [DllImport("advapi32", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern IntPtr OpenService(IntPtr manager, string name, uint access);
    [DllImport("advapi32", SetLastError=true)]
    private static extern bool QueryServiceStatus(IntPtr service, out Status status);
    [DllImport("advapi32")]
    private static extern bool CloseServiceHandle(IntPtr handle);
    public static bool CleanStop(string name) {
        IntPtr manager = OpenSCManager(null, null, 1);
        if (manager == IntPtr.Zero) throw new Win32Exception();
        try {
            IntPtr service = OpenService(manager, name, 4);
            if (service == IntPtr.Zero) throw new Win32Exception();
            try {
                Status status;
                if (!QueryServiceStatus(service, out status)) throw new Win32Exception();
                return status.State == 1 && status.ExitCode == 0 && status.ServiceExitCode == 0;
            } finally { CloseServiceHandle(service); }
        } finally { CloseServiceHandle(manager); }
    }
}
'@
    }
    if (-not [TeamUpServiceStatus]::CleanStop($Name)) {
        throw ('Shutdown or worktree revocation is unverified for ' + $Name)
    }
}
if ($Action -eq 'Start') {
    $startedHere = @()
    try {
        foreach ($unit in $units) {
            if ((Get-Service -Name $unit.Name).Status -eq 'Stopped') {
                $startedHere = @($unit.Name) + $startedHere
                Set-TeamUpState 'start' $unit.Name 'Running'
            } elseif ((Get-Service -Name $unit.Name).Status -ne 'Running') {
                throw ('An SCM state change is already in progress for ' + $unit.Name)
            }
        }
        $scheduler = New-Object -ComObject 'Schedule.Service'
        $scheduler.Connect()
        $approval = $scheduler.GetFolder('\').GetTask('TeamUpApproval')
        $null = $approval.Run($null)
    } catch {
        foreach ($name in $startedHere) {
            try {
                Set-TeamUpState 'stop' $name 'Stopped'
                Confirm-TeamUpStopped $name
            } catch { Write-Warning $_.Exception.Message }
        }
        throw
    }
} elseif ($Action -eq 'Stop') {
    $failures = @()
    foreach ($name in @('TeamUpSigner','TeamUpCoordinator')) {
        try {
            Set-TeamUpState 'stop' $name 'Stopped'
            Confirm-TeamUpStopped $name
        } catch { $failures += $_.Exception.Message }
    }
    if ($failures.Count) { throw ($failures -join [Environment]::NewLine) }
} else {
    foreach ($unit in $units) {
        if ((Get-Service -Name $unit.Name).Status -eq 'Stopped') { Confirm-TeamUpStopped $unit.Name }
    }
}
Get-Service -Name 'TeamUpCoordinator','TeamUpSigner' | Select-Object Name,Status
