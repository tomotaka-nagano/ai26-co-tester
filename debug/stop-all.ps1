$ErrorActionPreference = 'Stop'
$RunDirectory = Join-Path $PSScriptRoot '.run'
$StatePath = Join-Path $RunDirectory 'processes.json'
. (Join-Path $PSScriptRoot 'managed-processes.ps1')

if (-not (Test-Path $StatePath)) {
    Write-Host 'No managed processes are recorded.'
    exit 0
}

$processes = Get-Content $StatePath -Raw | ConvertFrom-Json
$remaining = @()
foreach ($entry in $processes) {
    if (-not $entry.owned -or -not $entry.pid) {
        $listener = Get-ListeningProcess $entry.port
        if ($listener) {
            Write-Warning ("$($entry.name) is not managed and was NOT stopped " +
                "(PID $($listener.ProcessId), port $($entry.port)). Stop it manually after checking its identity.")
            $remaining += New-ProcessRecord $entry.name $listener $false $entry.port
        }
        continue
    }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($entry.pid)"
    if (-not $process) {
        $listener = Get-ListeningProcess $entry.port
        if ($listener) {
            Write-Warning ("The recorded $($entry.name) process has exited, but port $($entry.port) is still used " +
                "by PID $($listener.ProcessId). That process was NOT stopped.")
            $remaining += New-ProcessRecord $entry.name $listener $false $entry.port
        }
        continue
    }
    if (-not (Test-ProcessRecord $entry $process)) {
        Write-Warning ("Cannot verify the recorded $($entry.name) process identity (PID $($entry.pid)). " +
            "It was NOT stopped. Legacy records without a start time must be checked manually.")
        $remaining += $entry
        continue
    }
    Stop-Process -Id $entry.pid -ErrorAction Stop
    if ($entry.launcher_pid) {
        $launcher = Get-CimInstance Win32_Process -Filter "ProcessId = $($entry.launcher_pid)"
        $identity = [pscustomobject]@{ pid = $entry.launcher_pid; started_at = $entry.launcher_started_at }
        if (Test-ProcessRecord $identity $launcher) {
            Stop-Process -Id $entry.launcher_pid -ErrorAction Stop
        }
    }
    Write-Host "Stopped $($entry.name) (PID $($entry.pid))"
}

if ($remaining.Count) {
    ConvertTo-Json -InputObject @($remaining) -Depth 5 | Set-Content -Path $StatePath -Encoding UTF8
    Write-Warning 'Some processes remain running. The retained process records are not a successful restart.'
}
else {
    Remove-Item $StatePath -Force
}