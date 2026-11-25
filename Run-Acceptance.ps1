param(
  [Parameter(Mandatory = $true)][string]$Work,
  [string]$Electron = "D:\Program Files (x86)\DSH\DeepSeek Harness.exe"
)
$ErrorActionPreference = "Stop"
$python = (Get-Command python -ErrorAction Stop).Source
& $python -B (Join-Path $PSScriptRoot "scripts/run_unified_acceptance.py") --work $Work --electron $Electron
exit $LASTEXITCODE
