param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$PackageRoot,
    [Parameter(Mandatory=$true)][ValidatePattern('^S-1-5-21(-[0-9]+){4}$')][string]$ExpectedServiceSid
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($identity.User.Value -ne $ExpectedServiceSid -or
        $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
        $ExpectedServiceSid.EndsWith('-500')) {
    throw 'Only the enrolled non-administrator service fixture account may run this probe'
}
if (-not [IO.Path]::IsPathRooted($Python) -or -not [IO.Path]::IsPathRooted($PackageRoot)) {
    throw 'Use protected absolute fixture paths'
}

$program = @'
import json
from pathlib import Path
import sys

root, sid = sys.argv[1:]
sys.path.insert(0, str(Path(root) / "src"))
from trisession.admin_auth import get_current_windows_token_identity
from trisession.intent_signing import EnrolledReceiptSigner, verify_receipt

token = get_current_windows_token_identity()
if (not token.identity_complete or token.user_sid != sid or token.elevated
        or token.admin_group_present):
    raise PermissionError("fixture service token not verified")
name, public = json.loads(sys.stdin.readline())
signer = EnrolledReceiptSigner(name, expected_service_sid=sid, expected_public_key_hex=public)
message = b"teamup-kimiwork-service-isolated-receipt"
for _ in range(2):
    with signer:
        signed = signer.sign(message)
    assert verify_receipt(public, message, signed)
    assert not verify_receipt(public, message + b"changed", signed)
print(json.dumps({"open": 2, "verified": 2, "changed_rejected": 2, "token": token.redacted()}))
'@

$keyName = 'teamup-kimiwork-receipt-test-' + [guid]::NewGuid().ToString('N')
$creation = [System.Security.Cryptography.CngKeyCreationParameters]::new()
$creation.Provider = [System.Security.Cryptography.CngProvider]::MicrosoftSoftwareKeyStorageProvider
$creation.ExportPolicy = [System.Security.Cryptography.CngExportPolicies]::None
$creation.KeyUsage = [System.Security.Cryptography.CngKeyUsages]::Signing
$key = [System.Security.Cryptography.CngKey]::Create(
    [System.Security.Cryptography.CngAlgorithm]::ECDsaP256, $keyName, $creation)
try {
    $public = $key.Export([System.Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob)
    $hex = [BitConverter]::ToString($public, 8, 64).Replace('-', '').ToLowerInvariant()
    ConvertTo-Json -InputObject @($keyName, $hex) -Compress | & $Python -IB -c $program $PackageRoot $ExpectedServiceSid
    $code = $LASTEXITCODE
} finally {
    try {
        $key.Delete()
    } finally {
        $key.Dispose()
    }
}
if ([System.Security.Cryptography.CngKey]::Exists($keyName, $creation.Provider)) {
    throw 'Temporary named key cleanup could not be verified'
}
'fixture_key_removed=1'
exit $code
