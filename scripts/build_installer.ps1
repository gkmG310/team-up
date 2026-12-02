[CmdletBinding()]
param(
    [string]$OutDir = ''
)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repoRoot 'dist' }
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc -PathType Leaf)) {
    throw ('Required C# compiler not found: ' + $csc)
}
$src = Join-Path $repoRoot 'installer\TeamUpSetup.cs'
$manifest = Join-Path $repoRoot 'installer\TeamUpSetup.manifest'
if (-not (Test-Path -LiteralPath $src -PathType Leaf)) { throw 'Missing installer\TeamUpSetup.cs' }
if (-not (Test-Path -LiteralPath $manifest -PathType Leaf)) { throw 'Missing installer\TeamUpSetup.manifest' }
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }
$exe = Join-Path $OutDir 'TeamUpSetup.exe'
& $csc /nologo /platform:x64 /optimize+ /win32manifest:"$manifest" /out:"$exe" "$src"
if ($LASTEXITCODE -ne 0) {
    throw ('csc.exe failed with exit code ' + $LASTEXITCODE)
}
$sha = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToUpperInvariant()
[IO.File]::WriteAllText((Join-Path $OutDir 'TeamUpSetup.sha256'), ($sha + " *TeamUpSetup.exe`n"), [Text.Encoding]::ASCII)
Write-Output ("Built " + $exe + " SHA256=" + $sha)
