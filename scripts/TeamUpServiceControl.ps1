param(
    [Parameter(Mandatory)][ValidateSet('Start','Stop','Status','Board')][string]$Action,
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
    @{ Name='TeamUpCoordinator'; Package='package'; Worker='coordinator'; Account='teamup_coord'; Optional=$false },
    @{ Name='TeamUpSigner'; Package='signer-package'; Worker='signer'; Account='teamup_signer'; Optional=$false },
    @{ Name='TeamUpVerifier'; Package='verifier-package'; Worker='verifier'; Account='teamup_verifier'; Optional=$false }
)
$activeUnits = @()
foreach ($unit in $units) {
    $svcObj = Get-Service -Name $unit.Name -ErrorAction SilentlyContinue
    if ($null -eq $svcObj) {
        if ($unit.Optional) { continue }
        throw ('Missing required SCM service: ' + $unit.Name)
    }
    $activeUnits += $unit
    $packagePath = Join-Path $full $unit.Package
    $image = '"' + (Join-Path $packagePath 'runtime\python.exe') + '" -I -S -B "' +
        (Join-Path $packagePath 'scripts\shared_service.py') + '" ' + $unit.Worker + ' --root "' + $full + '"'
    $registered = Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\' + $unit.Name)
    if ($registered.ImagePath -ne $image -or $registered.ObjectName -notin @(
            ('.\' + $unit.Account), ($env:COMPUTERNAME + '\' + $unit.Account))) {
        throw ('Unexpected SCM configuration for ' + $unit.Name)
    }
}
$units = $activeUnits
$sc = Join-Path $env:SystemRoot 'System32\sc.exe'
function Ensure-TeamUpServiceStatusType {
    if (-not ('TeamUpServiceStatusV2' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class TeamUpServiceStatusV2 {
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
    public static uint[] Query(string name) {
        IntPtr manager = OpenSCManager(null, null, 1);
        if (manager == IntPtr.Zero) throw new Win32Exception();
        try {
            IntPtr service = OpenService(manager, name, 4);
            if (service == IntPtr.Zero) throw new Win32Exception();
            try {
                Status status;
                if (!QueryServiceStatus(service, out status)) throw new Win32Exception();
                return new uint[] { status.State, status.ExitCode, status.ServiceExitCode };
            } finally { CloseServiceHandle(service); }
        } finally { CloseServiceHandle(manager); }
    }
    public static bool CleanStop(string name) {
        uint[] st = Query(name);
        return st[0] == 1 && st[1] == 0 && st[2] == 0;
    }
}
'@
    }
}
function Set-TeamUpState([string]$Verb, [string]$Name, [ServiceProcess.ServiceControllerStatus]$State) {
    $instance = Get-Service -Name $Name
    try {
        if ($instance.Status -ne $State) {
            & $sc $Verb $Name
            if ($LASTEXITCODE -ne 0) { throw ('SCM rejected ' + $Verb + ' with Win32 code ' + $LASTEXITCODE) }
            if ($Verb -eq 'start' -and $State -eq [ServiceProcess.ServiceControllerStatus]::Running) {
                Ensure-TeamUpServiceStatusType
                $watch = [Diagnostics.Stopwatch]::StartNew()
                $sawPending = $false
                while ($watch.Elapsed.TotalSeconds -lt 45) {
                    $st = [TeamUpServiceStatusV2]::Query($Name)
                    if ($st[0] -eq 4) { return }
                    if ($st[0] -eq 2) { $sawPending = $true }
                    if ($st[0] -eq 1 -and ($st[1] -ne 0 -or $st[2] -ne 0 -or $sawPending -or $watch.Elapsed.TotalSeconds -ge 2)) {
                        throw ($Name + ' exited during startup (Win32ExitCode=' + $st[1] + ', ServiceExitCode=' + $st[2] + ').')
                    }
                    Start-Sleep -Milliseconds 250
                }
                throw ('Timed out waiting for ' + $Name + ' to reach Running.')
            } else {
                $instance.WaitForStatus($State, [TimeSpan]::FromSeconds(45))
            }
        }
    } finally { $instance.Dispose() }
}
function Confirm-TeamUpStopped([string]$Name) {
    Ensure-TeamUpServiceStatusType
    if (-not [TeamUpServiceStatusV2]::CleanStop($Name)) {
        throw ('Shutdown or worktree revocation is unverified for ' + $Name)
    }
}
$boardRoot = Join-Path $full 'public\client'
$boardPython = Join-Path $boardRoot 'runtime\python.exe'
$desktopSession = [Diagnostics.Process]::GetCurrentProcess().SessionId
$headlessConfig = Join-Path $full 'public\headless-runner.json'
$leadPinsConfig = Join-Path $full 'public\lead-cli-pins.json'
$boardArgs = '-I -S -B "' + (Join-Path $boardRoot 'window\kimi_board.py') +
    '" --shared-config-dir "' + (Join-Path $full 'public') + '" --detach-console'
if ((Test-Path -LiteralPath $headlessConfig -PathType Leaf) -or (Test-Path -LiteralPath $leadPinsConfig -PathType Leaf)) {
    $boardArgs += ' --enable-pinned-lead-cli'
}
$headlessArgs = '-I -S -B "' + (Join-Path $boardRoot 'scripts\headless_desktop.py') +
    '" --public "' + (Join-Path $full 'public') + '"'
function Get-TeamUpHeadless {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND SessionId=$desktopSession" |
        Where-Object { $_.ExecutablePath -ieq $boardPython -and $_.CommandLine -and
            $_.CommandLine.TrimEnd().EndsWith(' ' + $headlessArgs, [StringComparison]::OrdinalIgnoreCase) }
}
function Start-TeamUpHeadless {
    if (-not (Test-Path -LiteralPath $headlessConfig)) { return }
    $caller = [Security.Principal.WindowsIdentity]::GetCurrent()
    if ($desktopSession -lt 1 -or [Security.Principal.WindowsPrincipal]::new($caller).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Start the headless runner from the ordinary desktop PowerShell.'
    }
    $existing = @(Get-TeamUpHeadless)
    if ($existing.Count -gt 1) { throw 'Multiple Team up desktop runners are running.' }
    if ($existing.Count -eq 1) { return }
    $runner = Start-Process -FilePath $boardPython -ArgumentList $headlessArgs -WorkingDirectory $boardRoot -WindowStyle Hidden -PassThru
    try {
        if ($runner.WaitForExit(1200)) { throw ('Desktop CLI runner exited with code ' + $runner.ExitCode) }
    } finally { $runner.Dispose() }
}
function Get-TeamUpBoard {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND SessionId=$desktopSession" |
        Where-Object { $_.ExecutablePath -ieq $boardPython -and $_.CommandLine -and
            $_.CommandLine.TrimEnd().EndsWith(' ' + $boardArgs, [StringComparison]::OrdinalIgnoreCase) }
}
function Start-TeamUpBoard {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if ($desktopSession -lt 1 -or
        [Security.Principal.WindowsPrincipal]::new($identity).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Start the read-only board from the ordinary desktop PowerShell.'
    }
    $existing = @(Get-TeamUpBoard)
    if ($existing.Count -gt 1) { throw 'Multiple Team up boards are running.' }
    if ($existing.Count -eq 1) {
        $board = [Diagnostics.Process]::GetProcessById($existing[0].ProcessId)
    } else {
        $board = Start-Process -FilePath $boardPython -ArgumentList $boardArgs -WorkingDirectory $boardRoot -WindowStyle Hidden -PassThru
    }
    try {
        $netstat = Join-Path $env:SystemRoot 'System32\netstat.exe'
        $listener = '^\s*TCP\s+127\.0\.0\.1:8766\s+0\.0\.0\.0:0\s+\S+\s+' + $board.Id + '\s*$'
        $ready = [Diagnostics.Stopwatch]::StartNew()
        do {
            if ($board.HasExited) { throw ('Read-only board exited with code ' + $board.ExitCode) }
            if ((& $netstat -ano -p TCP | Where-Object { $_ -match $listener }) -and -not $board.HasExited) {
                Write-Host 'Team up workbench: http://127.0.0.1:8766/'
                return
            }
            Start-Sleep -Milliseconds 100
        } while ($ready.ElapsedMilliseconds -lt 3000)
        throw 'Read-only board did not listen on 127.0.0.1:8766 within 3 seconds.'
    } finally { $board.Dispose() }
}
if ($Action -eq 'Board') {
    Start-TeamUpBoard
    return
} elseif ($Action -eq 'Start') {
    $startedHere = @()
    try {
        foreach ($unit in $units) {
            if ((Get-Service -Name $unit.Name).Status -eq 'Stopped') {
                Set-TeamUpState 'start' $unit.Name 'Running'
                $startedHere = @($unit.Name) + $startedHere
            } elseif ((Get-Service -Name $unit.Name).Status -ne 'Running') {
                throw ('An SCM state change is already in progress for ' + $unit.Name)
            }
        }
        $scheduler = New-Object -ComObject 'Schedule.Service'
        $scheduler.Connect()
        $approval = $scheduler.GetFolder('\').GetTask('TeamUpApproval')
        if ($approval.State -notin @(2, 4)) {
            $null = $approval.Run($null)
        }
        Start-TeamUpHeadless
    } catch {
        $rollbackOrder = @($startedHere)
        if ($rollbackOrder -contains 'TeamUpCoordinator') {
            foreach ($dep in @('TeamUpVerifier', 'TeamUpSigner')) {
                if (($units | Where-Object { $_.Name -eq $dep }) -and ($rollbackOrder -notcontains $dep)) {
                    $depSvc = Get-Service -Name $dep -ErrorAction SilentlyContinue
                    if ($depSvc -and $depSvc.Status -ne 'Stopped') {
                        $rollbackOrder = @($dep) + $rollbackOrder
                    }
                }
            }
        }
        $rollbackOrder = @($rollbackOrder | Sort-Object { if ($_ -eq 'TeamUpCoordinator') { 1 } else { 0 } })
        foreach ($name in $rollbackOrder) {
            try {
                Set-TeamUpState 'stop' $name 'Stopped'
                Confirm-TeamUpStopped $name
            } catch { Write-Warning $_.Exception.Message }
        }
        throw
    }
    try { Start-TeamUpBoard }
    catch { Write-Warning ('Read-only board launch failed: ' + $_.Exception.Message) }
} elseif ($Action -eq 'Stop') {
    $failures = @()
    try {
        foreach ($board in @(Get-TeamUpBoard)) {
            $process = Get-Process -Id $board.ProcessId -ErrorAction SilentlyContinue
            if ($process -and $process.Path -ieq $boardPython -and $process.SessionId -eq $desktopSession -and
                [Math]::Abs(($process.StartTime - $board.CreationDate).TotalMilliseconds) -le 1) {
                $process | Stop-Process -ErrorAction Stop
            }
        }
    } catch { $failures += $_.Exception.Message }
    try {
        foreach ($runner in @(Get-TeamUpHeadless)) {
            $process = Get-Process -Id $runner.ProcessId -ErrorAction SilentlyContinue
            if ($process -and $process.Path -ieq $boardPython -and $process.SessionId -eq $desktopSession -and
                [Math]::Abs(($process.StartTime - $runner.CreationDate).TotalMilliseconds) -le 1) {
                try {
                    $process | Stop-Process -ErrorAction Stop
                    if (-not $process.WaitForExit(5000)) { throw 'Desktop CLI runner did not stop.' }
                } finally { $process.Dispose() }
            }
        }
    } catch { $failures += $_.Exception.Message }
    foreach ($name in @($units | Sort-Object { if ($_.Worker -eq 'coordinator') { 1 } else { 0 } } | ForEach-Object { $_.Name })) {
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
Get-Service -Name @($units | ForEach-Object { $_.Name }) | Select-Object Name,Status
