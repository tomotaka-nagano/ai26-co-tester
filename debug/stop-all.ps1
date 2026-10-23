$ErrorActionPreference = 'Stop'
$RunDirectory = Join-Path $PSScriptRoot '.run'
$StatePath = Join-Path $RunDirectory 'processes.json'

if (-not (Test-Path $StatePath)) {
    Write-Host 'No managed processes are recorded.'
    exit 0
}

$processes = Get-Content $StatePath -Raw | ConvertFrom-Json
foreach ($entry in $processes) {
    if (-not $entry.owned -or -not $entry.pid) {
        continue
    }
    $process = Get-Process -Id $entry.pid -ErrorAction SilentlyContinue
    if ($process) {
        & taskkill.exe /PID $entry.pid /T /F | Out-Null
        Write-Host "Stopped $($entry.name) (PID $($entry.pid))"
    }
}

Remove-Item $StatePath -Force