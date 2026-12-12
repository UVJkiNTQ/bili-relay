$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
python -m bili_relay --portable
