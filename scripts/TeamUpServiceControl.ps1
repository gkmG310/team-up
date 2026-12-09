param(
    [Parameter(Mandatory)][ValidateSet('Start','Stop','Status','Board')][string]$Action,
    [Parameter(Mandatory)][string]$Root
)
$ErrorActionPreference = 'Stop'
$common = [IO.Path]::GetFullPath([Environment]::GetFolderPath('CommonApplicationData')).TrimEnd('\')
function Test-NoReparseChain([string]$TargetPath) {
    $p = [IO.Path]::GetFullPath($TargetPath)
    $anchor = [IO.Path]::GetPathRoot($p)
    $cur = $anchor.TrimEnd('\')
    if (-not $cur) { $cur = $anchor }
    $rootItem = Get-Item -LiteralPath $anchor -Force -ErrorAction SilentlyContinue
    if ($null -ne $rootItem -and ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    foreach ($seg in @($p.Substring($anchor.Length).Split('\') | Where-Object { $_ })) {
        $cur = Join-Path $cur $seg
        if (Test-Path -LiteralPath $cur) {
            $it = Get-Item -LiteralPath $cur -Force -ErrorAction SilentlyContinue
            if ($null -ne $it -and ($it.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
        }
    }
    return $true
}
$allowedRoots = [System.Collections.Generic.List[string]]::new()
if (Test-NoReparseChain $common) { $allowedRoots.Add($common) }
try {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
    try {
        $sub = $hklm.OpenSubKey('SOFTWARE\TeamUp', $false)
        if ($null -ne $sub) {
            try {
                if ($sub.GetValueKind('ProtectedDataRoot') -eq [Microsoft.Win32.RegistryValueKind]::String) {
                    $rawRoot = $sub.GetValue('ProtectedDataRoot', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
                    if ($rawRoot -is [string] -and $rawRoot.Trim()) {
                        $cand = $rawRoot.Trim().TrimEnd('\', '/')
                        if ($cand -match '^[A-Za-z]:\\[^<>:"/|?*\x00-\x1f]+$' -and ($cand -split '[\\/]') -notcontains '..') {
                            $candFull = [IO.Path]::GetFullPath($cand).TrimEnd('\')
                            if ($candFull -ieq $cand) {
                                $drv = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($candFull))
                                if ($drv.DriveType -eq [IO.DriveType]::Fixed -and $drv.DriveFormat -ieq 'NTFS' -and
                                    (Test-Path -LiteralPath $candFull -PathType Container) -and (Test-NoReparseChain $candFull)) {
                                    if ($allowedRoots -notcontains $candFull) { $allowedRoots.Add($candFull) }
                                }
                            }
                        }
                    }
                }
            } finally { $sub.Dispose() }
        }
    } finally { $hklm.Dispose() }
} catch { }
$full = [IO.Path]::GetFullPath($Root).TrimEnd('\')
$parent = (Split-Path -Parent $full).TrimEnd('\')
if (-not ($allowedRoots | Where-Object { $_ -ieq $parent }) -or
    (Split-Path -Leaf $full) -cnotmatch '^TeamUpR9SixProd-[a-f0-9]{8}$' -or
    -not (Test-Path -LiteralPath $full -PathType Container) -or
    -not (Test-NoReparseChain $full)) {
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
$supervisorScript = Join-Path $boardRoot 'scripts\desktop_supervisor.py'
$supervisorArgs = '-I -S -B "' + $supervisorScript + '" --root "' + $full + '"'
function Ensure-TeamUpDetachedLauncherType {
    if (-not ('TeamUpDetachedLauncherV2' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
public static class TeamUpDetachedLauncherV2 {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct STARTUPINFO {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct PROCESS_INFORMATION {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CreateProcessW(
        string app, StringBuilder cmd, IntPtr procAttr, IntPtr threadAttr, bool inherit,
        uint flags, IntPtr env, string cwd, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr h);
    public static Process TrySpawnBreakaway(string exe, string args, string cwd) {
        STARTUPINFO si = new STARTUPINFO();
        si.cb = Marshal.SizeOf(typeof(STARTUPINFO));
        si.dwFlags = 1;
        si.wShowWindow = 0;
        PROCESS_INFORMATION pi;
        StringBuilder cmd = new StringBuilder("\"" + exe + "\" " + args);
        const uint FLAGS = 0x01000000u | 0x00000200u | 0x08000000u; // CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        if (!CreateProcessW(exe, cmd, IntPtr.Zero, IntPtr.Zero, false, FLAGS, IntPtr.Zero, cwd, ref si, out pi)) {
            return null;
        }
        try {
            CloseHandle(pi.hThread);
            return Process.GetProcessById(pi.dwProcessId);
        } finally {
            CloseHandle(pi.hProcess);
        }
    }
}
'@
    }
}
function Start-TeamUpDetachedPython([string]$ArgLine) {
    Ensure-TeamUpDetachedLauncherType
    $proc = [TeamUpDetachedLauncherV2]::TrySpawnBreakaway($boardPython, $ArgLine, $boardRoot)
    if ($null -ne $proc) {
        return $proc
    }
    return Start-Process -FilePath $boardPython -ArgumentList $ArgLine -WorkingDirectory $boardRoot -WindowStyle Hidden -PassThru
}
function Get-TeamUpDesktopTask($Scheduler) {
    try {
        $task = $Scheduler.GetFolder('\').GetTasks(1) | Where-Object { $_.Name -eq 'TeamUpDesktop' }
        if (-not $task) { return $null }
        $actions = @($task.Definition.Actions)
        $principal = $task.Definition.Principal
        if ($actions.Count -eq 1 -and
            $principal.RunLevel -eq 0 -and
            $principal.LogonType -eq 3 -and
            [string]$actions[0].Path -ieq $boardPython -and
            [string]$actions[0].Arguments -ieq $supervisorArgs) {
            return $task
        }
    } catch {}
    return $null
}
function Get-TeamUpSupervisor {
    $normExp = ' ' + $supervisorArgs.Replace('"', '')
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND SessionId=$desktopSession" |
        Where-Object { $_.ExecutablePath -ieq $boardPython -and $_.CommandLine -and (
            $_.CommandLine.TrimEnd().EndsWith(' ' + $supervisorArgs, [StringComparison]::OrdinalIgnoreCase) -or
            $_.CommandLine.TrimEnd().Replace('"', '').EndsWith($normExp, [StringComparison]::OrdinalIgnoreCase)) }
}
function Get-TeamUpHeadless {
    $normExp = ' ' + $headlessArgs.Replace('"', '')
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND SessionId=$desktopSession" |
        Where-Object { $_.ExecutablePath -ieq $boardPython -and $_.CommandLine -and (
            $_.CommandLine.TrimEnd().EndsWith(' ' + $headlessArgs, [StringComparison]::OrdinalIgnoreCase) -or
            $_.CommandLine.TrimEnd().Replace('"', '').EndsWith($normExp, [StringComparison]::OrdinalIgnoreCase)) }
}
function Stop-TeamUpProcessList($List, [string]$Label) {
    if ($null -eq $List) { return }
    foreach ($item in @($List)) {
        if ($null -eq $item -or $null -eq $item.ProcessId) { continue }
        $process = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
        if ($process) {
            try {
                if ($process.Path -ieq $boardPython -and $process.SessionId -eq $desktopSession -and
                    [Math]::Abs(($process.StartTime - $item.CreationDate).TotalMilliseconds) -le 1) {
                    $process | Stop-Process -ErrorAction Stop
                    if (-not $process.WaitForExit(5000)) { throw ($Label + ' did not stop.') }
                }
            } finally { $process.Dispose() }
        }
    }
}
function Stop-TeamUpDesktopLayer {
    if (Test-Path -LiteralPath $supervisorScript -PathType Leaf) {
        try {
            & $boardPython -I -S -B $supervisorScript --root $full --signal-stop | Out-Null
        } catch {}
        $global:LASTEXITCODE = 0
    }
    $waitSup = [Diagnostics.Stopwatch]::StartNew()
    while ($waitSup.ElapsedMilliseconds -lt 5000 -and @(Get-TeamUpSupervisor).Count -gt 0) {
        Start-Sleep -Milliseconds 150
    }
    try {
        $stopSched = New-Object -ComObject 'Schedule.Service'
        $stopSched.Connect()
        $desktopTask = Get-TeamUpDesktopTask $stopSched
        if ($desktopTask -and $desktopTask.State -in @(2, 4)) {
            try { $desktopTask.Stop(0) } catch {}
        }
    } catch {}
    Stop-TeamUpProcessList (Get-TeamUpSupervisor) 'Desktop supervisor'
    Stop-TeamUpProcessList (Get-TeamUpBoard) 'Read-only board'
    Stop-TeamUpProcessList (Get-TeamUpHeadless) 'Desktop CLI runner'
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
    $runner = Start-TeamUpDetachedPython $headlessArgs
    try {
        if ($runner.WaitForExit(1200)) { throw ('Desktop CLI runner exited with code ' + $runner.ExitCode) }
    } finally { $runner.Dispose() }
}
function Get-TeamUpBoard {
    $normExp = ' ' + $boardArgs.Replace('"', '')
    Get-CimInstance Win32_Process -Filter "Name='python.exe' AND SessionId=$desktopSession" |
        Where-Object { $_.ExecutablePath -ieq $boardPython -and $_.CommandLine -and (
            $_.CommandLine.TrimEnd().EndsWith(' ' + $boardArgs, [StringComparison]::OrdinalIgnoreCase) -or
            $_.CommandLine.TrimEnd().Replace('"', '').EndsWith($normExp, [StringComparison]::OrdinalIgnoreCase)) }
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
        $board = Start-TeamUpDetachedPython $boardArgs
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
    $startedDesktopTask = $false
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
        $desktopTask = Get-TeamUpDesktopTask $scheduler
        $usedDesktopTask = $false
        if ($desktopTask) {
            $callerId = [Security.Principal.WindowsIdentity]::GetCurrent()
            if ($desktopSession -lt 1 -or [Security.Principal.WindowsPrincipal]::new($callerId).IsInRole(
                    [Security.Principal.WindowsBuiltInRole]::Administrator)) {
                throw 'Start the desktop workbench and runner from the ordinary desktop PowerShell.'
            }
            if (@(Get-TeamUpSupervisor).Count -eq 0) {
                Stop-TeamUpProcessList (Get-TeamUpBoard) 'Unmanaged board'
                Stop-TeamUpProcessList (Get-TeamUpHeadless) 'Unmanaged desktop CLI runner'
            }
            if ($desktopTask.State -notin @(2, 4)) {
                $null = $desktopTask.Run($null)
                $startedDesktopTask = $true
            }
            $usedDesktopTask = $true
            if (Test-Path -LiteralPath $headlessConfig) {
                $waitRunner = [Diagnostics.Stopwatch]::StartNew()
                while ($waitRunner.ElapsedMilliseconds -lt 8000 -and @(Get-TeamUpHeadless).Count -lt 1) {
                    Start-Sleep -Milliseconds 200
                }
                if (@(Get-TeamUpHeadless).Count -lt 1) {
                    throw 'Desktop CLI runner did not start under TeamUpDesktop.'
                }
            }
        } else {
            Start-TeamUpHeadless
        }
    } catch {
        if ($startedDesktopTask) {
            try { Stop-TeamUpDesktopLayer } catch { Write-Warning $_.Exception.Message }
        }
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
    if ($usedDesktopTask) {
        $netstat = Join-Path $env:SystemRoot 'System32\netstat.exe'
        $waitBoard = [Diagnostics.Stopwatch]::StartNew()
        $boardUp = $false
        while ($waitBoard.ElapsedMilliseconds -lt 8000) {
            $boards = @(Get-TeamUpBoard)
            if ($boards.Count -ge 1) {
                $listener = '^\s*TCP\s+127\.0\.0\.1:8766\s+0\.0\.0\.0:0\s+\S+\s+' + $boards[0].ProcessId + '\s*$'
                if (& $netstat -ano -p TCP | Where-Object { $_ -match $listener }) {
                    Write-Host 'Team up workbench: http://127.0.0.1:8766/'
                    $boardUp = $true
                    break
                }
            }
            Start-Sleep -Milliseconds 150
        }
        if (-not $boardUp) {
            Write-Warning 'Read-only board did not listen on 127.0.0.1:8766 within 8 seconds under TeamUpDesktop.'
        }
    } else {
        try { Start-TeamUpBoard }
        catch { Write-Warning ('Read-only board launch failed: ' + $_.Exception.Message) }
    }
} elseif ($Action -eq 'Stop') {
    $failures = @()
    try {
        Stop-TeamUpDesktopLayer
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
