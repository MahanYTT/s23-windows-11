param(
    [string]$DriverDir = $PSScriptRoot
)
& (Join-Path $PSScriptRoot '..\..\scripts\sign_driver.ps1') -DriverName 's23pmic' -DriverDir $DriverDir
