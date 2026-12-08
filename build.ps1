[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    py tools\package.py
    if ($LASTEXITCODE) { throw "Package creation failed ($LASTEXITCODE)." }
} finally {
    Pop-Location
}
