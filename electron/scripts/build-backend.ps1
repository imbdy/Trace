$ErrorActionPreference = "Stop"
& node (Join-Path $PSScriptRoot "build-backend.js")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
