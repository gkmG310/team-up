# Sourced only by the pinned, elevated shared launcher.
function Confirm-TeamUpProductionPolicy([string]$PrivateConfig) {
    $policy = [IO.File]::ReadAllText((Join-Path $PrivateConfig 'deployment.shared.input.json'),
        [Text.Encoding]::UTF8) | ConvertFrom-Json
    if ($policy.production_mode -isnot [bool] -or -not $policy.production_mode -or
        $policy.production_task_preauth -isnot [bool] -or -not $policy.production_task_preauth -or
        $policy.approval_desktop_mode -cne 'same_desktop_high' -or
        $policy.approval_client_sid -cne $desktopSid) {
        throw 'Protected production task-start policy is missing or invalid.'
    }
}

function Grant-TeamUpServiceLogon([Security.Principal.SecurityIdentifier]$Sid) {
    if (-not ('TeamUpServiceAccountRights' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class TeamUpServiceAccountRights {
    [StructLayout(LayoutKind.Sequential)]
    private struct ObjectAttributes {
        public uint Length;
        public IntPtr RootDirectory, ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor, SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct UnicodeString {
        public ushort Length, MaximumLength;
        [MarshalAs(UnmanagedType.LPWStr)] public string Text;
    }
    [DllImport("advapi32")] private static extern uint LsaOpenPolicy(
        IntPtr name, ref ObjectAttributes attributes, uint access, out IntPtr policy);
    [DllImport("advapi32")] private static extern uint LsaAddAccountRights(
        IntPtr policy, byte[] sid, UnicodeString[] rights, uint count);
    [DllImport("advapi32")] private static extern uint LsaNtStatusToWinError(uint status);
    [DllImport("advapi32")] private static extern uint LsaClose(IntPtr policy);

    private static void Check(uint status) {
        if (status != 0) throw new Win32Exception((int)LsaNtStatusToWinError(status));
    }
    public static void Apply(byte[] sid) {
        var attributes = new ObjectAttributes { Length = (uint)Marshal.SizeOf(typeof(ObjectAttributes)) };
        IntPtr policy;
        Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x810, out policy));
        try {
            string[] names = { "SeServiceLogonRight", "SeDenyInteractiveLogonRight",
                               "SeDenyRemoteInteractiveLogonRight", "SeDenyBatchLogonRight" };
            var rights = Array.ConvertAll(names, name => new UnicodeString {
                Length = (ushort)(name.Length * 2), MaximumLength = (ushort)((name.Length + 1) * 2), Text = name
            });
            Check(LsaAddAccountRights(policy, sid, rights, (uint)rights.Length));
        } finally { LsaClose(policy); }
    }
}
'@
    }
    $binary = New-Object byte[] $Sid.BinaryLength
    $Sid.GetBinaryForm($binary, 0)
    [TeamUpServiceAccountRights]::Apply($binary)
}

function Invoke-TeamUpSc([string[]]$Arguments) {
    & (Join-Path $env:SystemRoot 'System32\sc.exe') @Arguments
    if ($LASTEXITCODE -ne 0) { throw ('Team up SCM operation failed with Win32 code ' + $LASTEXITCODE) }
}

function New-TeamUpWindowsService([string]$Name, [string]$PackagePath, [string]$Worker, $Account) {
    $null = Grant-TeamUpServiceLogon $Account.Account.Sid
    $pythonExe = Join-Path $PackagePath 'runtime\python.exe'
    $workerScript = Join-Path $PackagePath 'scripts\shared_service.py'
    $image = '"' + $pythonExe + '" -I -S -B "' + $workerScript + '" ' + $Worker + ' --root "' + $root + '"'
    $qualified = [PSCredential]::new(('.\' + $Account.Account.Name), $Account.Credential.Password)
    $serviceParams = @{
        Name = $Name
        DisplayName = $Name
        BinaryPathName = $image
        Credential = $qualified
        StartupType = 'Automatic'
    }
    if ($Worker -ne 'coordinator') {
        $serviceParams.DependsOn = @('TeamUpCoordinator')
    }
    $null = New-Service @serviceParams
    $productionServices.Add($Name)
    # LC = query status, RP = start, WP = stop. Only the fixed service is delegated.
    $dacl = 'O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;LCRPWP;;;' + $desktopSid + ')'
    $null = Invoke-TeamUpSc @('sdset', $Name, $dacl)
}

function Wait-TeamUpWindowsService([string]$Name, [string]$ExpectedState) {
    $controller = Get-Service -Name $Name
    try {
        $state = [ServiceProcess.ServiceControllerStatus]$ExpectedState
        if ($state -eq [ServiceProcess.ServiceControllerStatus]::Running) {
            $deadline = [Diagnostics.Stopwatch]::StartNew()
            while ($controller.Status -ne $state -and $deadline.Elapsed.TotalSeconds -lt 45) {
                if ($controller.Status -eq 'Stopped') {
                    $status = Invoke-TeamUpSc @('query', $Name)
                    throw ("Team up service stopped during startup: " + $Name + "`n" + ($status -join "`n"))
                }
                Start-Sleep -Milliseconds 200
                $controller.Refresh()
            }
        } else {
            $controller.WaitForStatus($state, [TimeSpan]::FromSeconds(45))
        }
        $controller.Refresh()
        if ($controller.Status -ne $state) { throw 'Team up service state differs' }
    } finally { $controller.Dispose() }
}

function New-TeamUpApprovalTask([string]$InstallRoot, [string]$Public) {
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    $folder = $scheduler.GetFolder('\')
    $definition = $scheduler.NewTask(0)
    $definition.Principal.UserId = $desktopSid
    $definition.Principal.LogonType = 3
    $definition.Principal.RunLevel = 1
    $definition.Settings.MultipleInstances = 2
    $definition.Settings.ExecutionTimeLimit = 'PT0S'
    $definition.Settings.DisallowStartIfOnBatteries = $false
    $definition.Settings.StopIfGoingOnBatteries = $false
    $definition.Settings.AllowDemandStart = $true
    $trigger = $definition.Triggers.Create(9)
    $trigger.UserId = $desktopSid
    $action = $definition.Actions.Create(0)
    $action.Path = Join-Path $InstallRoot 'runtime\python.exe'
    if (-not (Test-Path -LiteralPath $action.Path -PathType Leaf)) { throw 'Protected window runtime is missing' }
    $action.WorkingDirectory = $InstallRoot
    $action.Arguments = '-I -S -B "' + (Join-Path $InstallRoot 'scripts\approval_window.py') +
        '" --config-dir "' + $Public + '" window --same-desktop-high --detach-console'
    $dacl = 'O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGX;;;' + $desktopSid + ')'
    # TASK_CREATE and TASK_DONT_ADD_PRINCIPAL_ACE. The desktop cannot change the action.
    $null = $folder.RegisterTaskDefinition('TeamUpApproval', $definition, 18, $desktopSid, $null, 3, $dacl)
}

function New-TeamUpDesktopTask([string]$InstallRoot, [string]$Public) {
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    $folder = $scheduler.GetFolder('\')
    $definition = $scheduler.NewTask(0)
    $definition.Principal.UserId = $desktopSid
    $definition.Principal.LogonType = 3
    # Medium-IL strictly: desktop board and headless runner never run elevated.
    $definition.Principal.RunLevel = 0
    $definition.Settings.MultipleInstances = 2
    $definition.Settings.ExecutionTimeLimit = 'PT0S'
    $definition.Settings.DisallowStartIfOnBatteries = $false
    $definition.Settings.StopIfGoingOnBatteries = $false
    $definition.Settings.AllowDemandStart = $true
    $definition.Settings.RestartCount = 3
    $definition.Settings.RestartInterval = 'PT1M'
    $trigger = $definition.Triggers.Create(9)
    $trigger.UserId = $desktopSid
    $trigger.Delay = 'PT5S'
    $clientRoot = Join-Path $Public 'client'
    $action = $definition.Actions.Create(0)
    $action.Path = Join-Path $clientRoot 'runtime\python.exe'
    $supervisor = Join-Path $clientRoot 'scripts\desktop_supervisor.py'
    if (-not (Test-Path -LiteralPath $action.Path -PathType Leaf)) { throw 'Desktop client runtime is missing' }
    if (-not (Test-Path -LiteralPath $supervisor -PathType Leaf)) { throw 'Desktop supervisor script is missing' }
    $action.WorkingDirectory = $clientRoot
    $action.Arguments = '-I -S -B "' + $supervisor + '" --root "' + $InstallRoot + '"'
    $dacl = 'O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGX;;;' + $desktopSid + ')'
    # TASK_CREATE and TASK_DONT_ADD_PRINCIPAL_ACE. The desktop can start it but cannot alter the action.
    $null = $folder.RegisterTaskDefinition('TeamUpDesktop', $definition, 18, $desktopSid, $null, 3, $dacl)
}
