<#
.SYNOPSIS
    Stop Team Up v0.3.0 local daemon (teamupd) cleanly.
#>
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8766
)
$ErrorActionPreference = 'Stop'

function Test-TeamUpDaemonProcess {
    param([object]$Process)
    $pythonModulePattern = '^\s*(?:"[^"]*python(?:w)?\.exe"|[^\s]*python(?:w)?\.exe)(?:\s+-[A-Za-z])*\s+-m\s+"?teamupd"?(?:\s|$)'
    return $null -ne $Process -and $Process.CommandLine -match $pythonModulePattern
}

function Test-LoopbackPortInUse {
    param([int]$Port, [int]$TimeoutMilliseconds)
    $client = New-Object System.Net.Sockets.TcpClient
    $connect = $null
    try {
        $connect = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $connect.AsyncWaitHandle.WaitOne($TimeoutMilliseconds)) {
            return $true
        }
        $client.EndConnect($connect)
        return $true
    } catch {
        return $false
    } finally {
        if ($connect) {
            $connect.AsyncWaitHandle.Close()
        }
        $client.Close()
    }
}

$conns = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
$pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
if ($pids.Count -eq 0) {
    Write-Host "No teamupd listener found on 127.0.0.1:$Port"
    exit 0
}
$stopped = $false
foreach ($pidVal in $pids) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$pidVal" -ErrorAction SilentlyContinue
    if (Test-TeamUpDaemonProcess $p) {
        try {
            Stop-Process -Id $pidVal -Force -ErrorAction Stop
        } catch {
            throw "Failed to stop teamupd PID ${pidVal}: $($_.Exception.Message)"
        }
        $stopped = $true
        Write-Host "Stopped teamupd (PID $pidVal)"
    } else {
        Write-Warning "Port $Port is owned by non-teamupd PID $pidVal; skipping."
    }
}

if ($stopped) {
    $released = $false
    $stopwatch = [Diagnostics.Stopwatch]::StartNew()
    while ($stopwatch.ElapsedMilliseconds -lt 5000) {
        $remainingMilliseconds = [Math]::Max(1, 5000 - $stopwatch.ElapsedMilliseconds)
        $inUse = Test-LoopbackPortInUse -Port $Port -TimeoutMilliseconds $remainingMilliseconds
        if (-not $inUse) {
            $released = $true
            break
        }
        $remainingMilliseconds = 5000 - $stopwatch.ElapsedMilliseconds
        if ($remainingMilliseconds -le 0) {
            break
        }
        Start-Sleep -Milliseconds ([Math]::Min(250, $remainingMilliseconds))
    }
    $stopwatch.Stop()
    if (-not $released) {
        throw "Port 127.0.0.1:$Port was not released within 5 seconds."
    }
}
