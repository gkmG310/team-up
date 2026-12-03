[CmdletBinding()]
param(
    [string]$OutDir = ''
)
$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetDirectoryName($PSScriptRoot)
if (-not $OutDir) { $OutDir = [IO.Path]::Combine($repoRoot, 'dist') }
$OutDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir)
$csc = [IO.Path]::Combine([Environment]::GetFolderPath('Windows'), 'Microsoft.NET\Framework64\v4.0.30319\csc.exe')
if (-not [IO.File]::Exists($csc)) {
    throw ('Required C# compiler not found: ' + $csc)
}
$src = [IO.Path]::Combine($repoRoot, 'installer\TeamUpSetup.cs')
$manifest = [IO.Path]::Combine($repoRoot, 'installer\TeamUpSetup.manifest')
$ops = [IO.Path]::Combine($PSScriptRoot, 'TeamUpOps.ps1')
$launcher = [IO.Path]::Combine($PSScriptRoot, 'Start-SixHostSharedPilot.ps1')
foreach ($inputPath in @($src, $manifest, $ops, $launcher)) {
    if (-not [IO.File]::Exists($inputPath)) { throw ('Missing build input: ' + $inputPath) }
}
[void][IO.Directory]::CreateDirectory($OutDir)
$exe = [IO.Path]::Combine($OutDir, 'TeamUpSetup.exe')
$compiler = [Diagnostics.ProcessStartInfo]::new()
$compiler.FileName = $csc
$compiler.UseShellExecute = $false
$compiler.Arguments = ('/nologo /platform:x64 /optimize+ /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /win32manifest:"{0}" /out:"{1}" ' +
    '/resource:"{2}",TeamUpOps.ps1,private /resource:"{3}",Start-SixHostSharedPilot.ps1,private "{4}"') -f
    $manifest, $exe, $ops, $launcher, $src
$process = [Diagnostics.Process]::Start($compiler)
try {
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) { throw ('csc.exe failed with exit code ' + $process.ExitCode) }
} finally {
    $process.Dispose()
}
$stream = [IO.File]::OpenRead($exe)
$hasher = [Security.Cryptography.SHA256]::Create()
try {
    $sha = [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '')
} finally {
    $hasher.Dispose()
    $stream.Dispose()
}
[IO.File]::WriteAllText([IO.Path]::Combine($OutDir, 'TeamUpSetup.sha256'), ($sha + " *TeamUpSetup.exe`n"), [Text.Encoding]::ASCII)
"Built " + $exe + " SHA256=" + $sha
