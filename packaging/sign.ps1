# Signs a program if the school has a code-signing certificate:
#   secrets WINDOWS_CERT (the .pfx file as base64) and WINDOWS_CERT_PASSWORD.
# Without them it does nothing, and Windows shows "unknown publisher" as before.
param([Parameter(Mandatory = $true)][string]$File)
$ErrorActionPreference = "Stop"
if (-not $env:WINDOWS_CERT) { Write-Host "No certificate: $File is not signed."; exit 0 }
$pfx = Join-Path $env:RUNNER_TEMP "sign.pfx"
[IO.File]::WriteAllBytes($pfx, [Convert]::FromBase64String($env:WINDOWS_CERT))
try {
    $tool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" |
        Sort-Object FullName | Select-Object -Last 1
    $time = if ($env:SIGN_WITHOUT_TIME) { @() } else { @("/tr", "http://timestamp.digicert.com", "/td", "sha256") }
    & $tool.FullName sign /f $pfx /p $env:WINDOWS_CERT_PASSWORD /fd sha256 @time /d "ClassGuard" $File
    if ($LASTEXITCODE -ne 0) { throw "signtool failed for $File" }
    Write-Host "Signed: $((Get-AuthenticodeSignature $File).SignerCertificate.Subject)"
} finally { Remove-Item $pfx -Force }
