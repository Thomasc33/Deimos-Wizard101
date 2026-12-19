# Run Deimos from source with combat debug on.
# Logs: .\logs\Deimos - <timestamp>\
#   main.log, errors.log, combat.log (all clients), combat-p1.log .. combat-p4.log
# Each round logs the hand (internal + shown card names), every combatant's
# hp/mana/pips/charms/wards, and which playstyle entry was cast or why it passed.
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
Set-Location $PSScriptRoot
$env:DEIMOS_COMBAT_DEBUG = '1'
uv run python Deimos.py
