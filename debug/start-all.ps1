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

function Start-Server(
    [string]$Name,
    [string]$Python,
    [string[]]$Arguments,
    [string]$WorkingDirectory,
    [int]$Port
) {
    if (Test-TcpPort $Port) {
        Write-Host "$Name is already running (port $Port)"
        return [pscustomobject]@{ name = $Name; pid = $null; owned = $false; port = $Port }
    }
    $stdout = Join-Path $RunDirectory "$Name.stdout.log"
    $stderr = Join-Path $RunDirectory "$Name.stderr.log"
    $process = Start-Process -FilePath $Python -ArgumentList $Arguments `
        -WorkingDirectory $WorkingDirectory -RedirectStandardOutput $stdout `
        -RedirectStandardError $stderr -PassThru -WindowStyle Hidden
    Wait-TcpPort $Port 30
    Write-Host "Started $Name (PID $($process.Id), port $Port)"
    return [pscustomobject]@{ name = $Name; pid = $process.Id; owned = $true; port = $Port }
}

Assert-Path $TestEnvironmentPath 'Test environment'
Assert-Path $ProductPath 'Product application'
Assert-Path (Join-Path $ProjectRoot 'pyproject.toml') 'co-tester pyproject.toml'
Assert-Path (Join-Path $TestEnvironmentPath 'pyproject.toml') 'MCP pyproject.toml'
New-Item -ItemType Directory -Force -Path $RunDirectory | Out-Null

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

@($mcp, $api) | ConvertTo-Json | Set-Content -Path $StatePath -Encoding UTF8
Write-Host ''
Write-Host 'All services are ready:'
Write-Host '  UI:       http://127.0.0.1:8000/ui/'
Write-Host '  API docs: http://127.0.0.1:8000/docs'
Write-Host '  MCP:      http://127.0.0.1:8001/mcp'
Write-Host "  Logs:     $RunDirectory"

if (-not $NoBrowser) {
    Start-Process 'http://127.0.0.1:8000/ui/'
}