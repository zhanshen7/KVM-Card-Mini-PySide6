[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$releaseDir = Join-Path $PSScriptRoot "Mini-KVM-Client"
$sourceFile = Join-Path $releaseDir "Mini-KVM-tmp.exe"
$destinationFile = Join-Path $releaseDir "Mini-KVM.exe"

try {
    if (-not (Test-Path -LiteralPath $sourceFile -PathType Leaf)) {
        throw "Temporary build not found: $sourceFile. Run compiler.ps1 -T first."
    }
    Copy-Item -LiteralPath $sourceFile -Destination $destinationFile -Force
    Write-Host "Copied: $sourceFile -> $destinationFile"
}
catch {
    Write-Error -Message $_.Exception.Message -ErrorAction Continue
    exit 1
}
