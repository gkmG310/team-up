<#
.SYNOPSIS
    Stop Team Up v0.3.0 local daemon (teamupd) cleanly.
#>
param(
    [int]$Port = 8766
)
$ErrorActionPreference = 'Stop'
$conns = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
$pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
if ($pids.Count -eq 0) {
    Write-Host "No teamupd listener found on 127.0.0.1:$Port"
    exit 0
}
foreach ($pidVal in $pids) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$pidVal" -ErrorAction SilentlyContinue
    if ($p -and ($p.CommandLine -like '*teamupd*')) {
        Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped teamupd (PID $pidVal)"
    } else {
        Write-Warning "Port $Port is owned by non-teamupd PID $pidVal; skipping."
    }
}
