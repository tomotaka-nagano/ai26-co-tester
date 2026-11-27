param(
    [string]$TestEnvironmentPath = '',
    [string]$ProductPath = '',
    [switch]$SkipSync,
    [switch]$SkipWebBuild,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$WorkspaceRoot = Split-Path -Parent $ProjectRoot
$RunDirectory = Join-Path $PSScriptRoot '.run'
$StatePath = Join-Path $RunDirectory 'processes.json'
. (Join-Path $PSScriptRoot 'managed-processes.ps1')
$script:PreviousProcesses = @()
if (Test-Path $StatePath) {
    $decodedProcesses = Get-Content $StatePath -Raw | ConvertFrom-Json
    $script:PreviousProcesses = @($decodedProcesses)
}

if (-not $TestEnvironmentPath) {
    $TestEnvironmentPath = Join-Path $WorkspaceRoot 'ai26-pot-test-env'
}
if (-not $ProductPath) {
    $ProductPath = Join-Path $WorkspaceRoot 'ai26-pot-application'
}

function Assert-Path([string]$Path, [string]$Label) {
    if (-not (Test-Path $Path)) {
        throw "$Label was not found: $Path"
    }
}

function Invoke-Checked([string]$Command, [string[]]$Arguments, [string]$WorkingDirectory) {
    Push-Location $WorkingDirectory
    try {
        & $Command @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "$Command failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
}

function Test-TcpPort([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $result = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        return $result.AsyncWaitHandle.WaitOne(200) -and $client.Connected
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

function Wait-TcpPort([int]$Port, [int]$TimeoutSeconds) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        if (Test-TcpPort $Port) {
            return
        }
        [Threading.Thread]::Sleep(250)
    }
    throw "Timed out waiting for port $Port"
}

function Wait-Health([string]$Url, [int]$TimeoutSeconds) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            $response = Invoke-RestMethod -Uri $Url -TimeoutSec 2
            if ($response.status -eq 'ok') {
                return
            }
        }
        catch {
        }
        [Threading.Thread]::Sleep(250)
    }
    throw "Timed out waiting for $Url"
}

function Assert-CoTesterApi {
    $requiredPaths = @(
        '/verifications/{verification_id}/feedback-reports',
        '/verifications/{verification_id}/feedback-reports/{report_id}',
        '/verifications/{verification_id}/feedback-reports/{report_id}/download'
    )
    $specification = Invoke-RestMethod 'http://127.0.0.1:8000/openapi.json' -TimeoutSec 10
    $paths = @($specification.paths.PSObject.Properties.Name)
    $missing = @($requiredPaths | Where-Object { $_ -notin $paths })
    if ($missing.Count) {
        $listener = Get-ListeningProcess 8000
        throw ("Port 8000 is serving an outdated API (PID $($listener.ProcessId)). " +
            "The feedback report routes are missing. Restart that API process explicitly. " +
            "stop-all.ps1 only stops managed processes; re-running start-all.ps1 does not restart existing servers.")
    }
}

function Start-Server(
    [string]$Name,
    [string]$Python,
    [string[]]$Arguments,
    [string]$WorkingDirectory,
    [int]$Port
) {
    if (Test-TcpPort $Port) {
        $listener = Get-ListeningProcess $Port
        if (-not $listener) {
            throw "Cannot identify the process listening on port $Port."
        }
        $previous = $script:PreviousProcesses | Where-Object { $_.name -eq $Name } | Select-Object -First 1
        $entry = Resolve-ManagedRecord $previous $listener $Python $Arguments
        if (-not $entry) {
            $entry = New-ProcessRecord $Name $listener $false $Port
            Write-Warning "$Name is already running outside managed ownership (PID $($entry.pid), port $Port)."
        }
        else {
            Write-Host "$Name is already running and remains managed (PID $($entry.pid), port $Port)."
        }
        Save-ProcessRecord $entry
        return $entry
    }
    $stdout = Join-Path $RunDirectory "$Name.stdout.log"
    $stderr = Join-Path $RunDirectory "$Name.stderr.log"
    $process = Start-Process -FilePath $Python -ArgumentList $Arguments `
        -WorkingDirectory $WorkingDirectory -RedirectStandardOutput $stdout `
        -RedirectStandardError $stderr -PassThru -WindowStyle Hidden
    $launcher = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.Id)"
    if (-not $launcher) {
        throw "$Name exited before its process identity could be recorded. Check $stderr."
    }
    Save-ProcessRecord (New-ProcessRecord $Name $launcher $true $Port)
    Wait-TcpPort $Port 30
    $listener = Get-ListeningProcess $Port
    $entry = Resolve-ManagedRecord (New-ProcessRecord $Name $launcher $true $Port) $listener $Python $Arguments
    if (-not $entry) {
        throw "Port $Port is not owned by the $Name process just started. Check $stderr."
    }
    Save-ProcessRecord $entry
    Write-Host "Started $Name (PID $($entry.pid), port $Port)"
    return $entry
}

Assert-Path $TestEnvironmentPath 'Test environment'
Assert-Path $ProductPath 'Product application'
Assert-Path (Join-Path $ProjectRoot 'pyproject.toml') 'co-tester pyproject.toml'
Assert-Path (Join-Path $TestEnvironmentPath 'pyproject.toml') 'MCP pyproject.toml'
New-Item -ItemType Directory -Force -Path $RunDirectory | Out-Null
if (Test-TcpPort 8000) {
    Assert-CoTesterApi
}

if (-not $SkipSync) {
    Invoke-Checked 'uv' @('sync') $TestEnvironmentPath
    Invoke-Checked 'uv' @('sync') $ProjectRoot
}

$WebRoot = Join-Path $ProjectRoot 'web'
if (-not $SkipWebBuild) {
    if (-not (Test-Path (Join-Path $WebRoot 'node_modules'))) {
        Invoke-Checked 'npm.cmd' @('install') $WebRoot
    }
    Invoke-Checked 'npm.cmd' @('run', 'build') $WebRoot
}

$McpPython = Join-Path $TestEnvironmentPath '.venv\Scripts\python.exe'
$AppPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
Assert-Path $McpPython 'MCP Python'
Assert-Path $AppPython 'co-tester Python'

$previousBaseSource = $env:POT_MCP_BASE_SOURCE_DIR
$env:POT_MCP_BASE_SOURCE_DIR = $ProductPath
try {
    $mcp = Start-Server 'mcp' $McpPython @('-m', 'mcp_server.server') $TestEnvironmentPath 8001
}
finally {
    $env:POT_MCP_BASE_SOURCE_DIR = $previousBaseSource
}

$api = Start-Server 'co-tester' $AppPython `
    @('-m', 'uvicorn', 'src.api.app:app', '--host', '127.0.0.1', '--port', '8000') `
    $ProjectRoot 8000
Wait-Health 'http://127.0.0.1:8000/health' 30
Assert-CoTesterApi

Write-Host ''
Write-Host 'All services are ready:'
Write-Host '  UI:       http://127.0.0.1:8000/ui/'
Write-Host '  API docs: http://127.0.0.1:8000/docs'
Write-Host '  MCP:      http://127.0.0.1:8001/mcp'
Write-Host "  Logs:     $RunDirectory"

if (-not $NoBrowser) {
    Start-Process 'http://127.0.0.1:8000/ui/'
}