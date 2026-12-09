param(
    [Parameter(Mandatory = $true)][string]$DriverName,
    [Parameter(Mandatory = $true)][string]$DriverDir
)
$ErrorActionPreference = 'Stop'

$pkgDir = Join-Path $DriverDir 'pkg'
$stageDir = Join-Path $DriverDir 'cat_stage'
New-Item -ItemType Directory -Force -Path $pkgDir | Out-Null
if (Test-Path $stageDir) { Remove-Item -Recurse -Force $stageDir }
New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

$cert = Get-ChildItem Cert:\CurrentUser\My | Where-Object {
    $_.Subject -eq 'CN=S23TouchTest2020' -and $_.HasPrivateKey
} | Select-Object -First 1

if (-not $cert) {
    throw "Certificate CN=S23TouchTest2020 not found!"
}

$cerPath = Join-Path $pkgDir 's23test.cer'
Export-Certificate -Cert $cert -FilePath $cerPath -Force | Out-Null

$sysFile = "$DriverName.sys"
$stageSys = Join-Path $stageDir $sysFile
Copy-Item (Join-Path $DriverDir "out\$sysFile") $stageSys -Force

$sigSys = Set-AuthenticodeSignature -FilePath $stageSys -Certificate $cert -HashAlgorithm SHA256
Write-Output "Signed ${sysFile}: Status=$($sigSys.Status) Thumbprint=$($sigSys.SignerCertificate.Thumbprint)"
if ($sigSys.Status -ne 'Valid' -and $sigSys.Status -ne 'UnknownError') {
    throw "Unexpected Authenticode signing status: $($sigSys.Status)"
}

Copy-Item $stageSys (Join-Path $pkgDir $sysFile) -Force
Remove-Item -Recurse -Force $stageDir
Get-ChildItem $pkgDir | Select-Object Name, Length
