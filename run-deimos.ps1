# Run Deimos from source (normal mode).
# Logs: .\logs\Deimos - <timestamp>\main.log and errors.log
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
Set-Location $PSScriptRoot
Remove-Item Env:DEIMOS_COMBAT_DEBUG -ErrorAction SilentlyContinue
uv run python Deimos.py
