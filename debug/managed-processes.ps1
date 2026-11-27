function Get-ListeningProcess([int]$Port) {
    $ids = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
    if ($ids.Count -gt 1) {
        throw "Multiple processes are listening on port $Port. Stop them manually after checking their identity."
    }
    if ($ids.Count -eq 0) {
        return $null
    }
    return Get-CimInstance Win32_Process -Filter "ProcessId = $($ids[0])"
}

function Get-ProcessStamp($Process) {
    return $Process.CreationDate.ToUniversalTime().ToString('o')
}

function Test-ProcessRecord($Entry, $Process) {
    if (-not $Process -or -not $Entry.pid -or -not $Entry.started_at) {
        return $false
    }
    return $Entry.pid -eq $Process.ProcessId -and $Entry.started_at -eq (Get-ProcessStamp $Process)
}

function New-ProcessRecord([string]$Name, $Process, [bool]$Owned, [int]$Port, $Launcher = $null) {
    $entry = [pscustomobject]@{
        name = $Name
        pid = $Process.ProcessId
        started_at = Get-ProcessStamp $Process
        owned = $Owned
        port = $Port
        launcher_pid = $null
        launcher_started_at = $null
    }
    if ($Launcher -and $Launcher.ProcessId -ne $Process.ProcessId) {
        $entry.launcher_pid = $Launcher.ProcessId
        $entry.launcher_started_at = Get-ProcessStamp $Launcher
    }
    return $entry
}

function Save-ProcessRecord($Entry) {
    $script:PreviousProcesses = @($script:PreviousProcesses | Where-Object { $_.name -ne $Entry.name }) + @($Entry)
    $temporaryPath = "$StatePath.tmp"
    ConvertTo-Json -InputObject @($script:PreviousProcesses) -Depth 5 |
        Set-Content -Path $temporaryPath -Encoding UTF8
    Move-Item -LiteralPath $temporaryPath -Destination $StatePath -Force
}

function Resolve-ManagedRecord($Entry, $Listener, [string]$Python, [string[]]$Arguments) {
    if (-not $Entry -or -not $Entry.owned -or -not $Entry.pid) {
        return $null
    }
    $recorded = Get-CimInstance Win32_Process -Filter "ProcessId = $($Entry.pid)"
    if (-not $recorded) {
        return $null
    }
    if ($Entry.started_at -and -not (Test-ProcessRecord $Entry $recorded)) {
        return $null
    }
    $sameTree = $Listener.ProcessId -eq $recorded.ProcessId -or $Listener.ParentProcessId -eq $recorded.ProcessId
    $command = [string]$recorded.CommandLine
    $expected = $command.IndexOf($Python, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
        $command.Contains(($Arguments -join ' '))
    if (-not $sameTree -or -not $expected) {
        return $null
    }
    $launcher = $recorded
    if ($Entry.launcher_pid) {
        $candidate = Get-CimInstance Win32_Process -Filter "ProcessId = $($Entry.launcher_pid)"
        $identity = [pscustomobject]@{ pid = $Entry.launcher_pid; started_at = $Entry.launcher_started_at }
        if (Test-ProcessRecord $identity $candidate) {
            $launcher = $candidate
        }
    }
    return New-ProcessRecord $Entry.name $Listener $true $Entry.port $launcher
}
