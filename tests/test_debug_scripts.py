import base64
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which('powershell.exe')
PYTHON = r'C:\synthetic\repo\.venv\Scripts\python.exe'
ARGUMENTS = ['-m', 'uvicorn', 'src.api.app:app', '--host', '127.0.0.1', '--port', '8000']
STAMP = '2026-11-13T00:21:13.0000000Z'


def process(process_id=101, parent_id=200, created='2026-11-13T00:21:13Z'):
    return {
        'ProcessId': process_id, 'ParentProcessId': parent_id, 'CreationDate': created,
        'CommandLine': f'"{PYTHON}" {" ".join(ARGUMENTS)}',
    }


def record(process_id=101, owned=True, started=STAMP):
    return {'name': 'co-tester', 'pid': process_id, 'owned': owned, 'port': 8000, 'started_at': started}


@unittest.skipUnless(sys.platform == 'win32' and POWERSHELL, 'Windows PowerShell is required')
class DebugScriptTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.run = self.root / '.run'
        self.run.mkdir()
        for filename in ['managed-processes.ps1', 'stop-all.ps1']:
            shutil.copy2(ROOT / 'debug' / filename, self.root / filename)

    def tearDown(self):
        self.temporary.cleanup()

    def _run(self, action, previous=None, processes=None, listeners=None, api_paths=None):
        settings = {
            'previous': previous or [], 'processes': processes or [process(), process(200, 1)],
            'listeners': {'8000': 101} if listeners is None else listeners, 'api_paths': api_paths or [],
        }
        config = self.root / 'fixture.json'
        config.write_text(json.dumps(settings), encoding='utf-8')
        state = self.run / 'processes.json'
        state.write_text(json.dumps(settings['previous']), encoding='utf-8')
        script = (
            f"$FixturePath = {_quote(config)}\n$StatePath = {_quote(state)}\n"
            f"$RunDirectory = {_quote(self.run)}\n$HelperPath = {_quote(self.root / 'managed-processes.ps1')}\n"
            f"$StartScript = {_quote(ROOT / 'debug' / 'start-all.ps1')}\n"
            f"$StopScript = {_quote(self.root / 'stop-all.ps1')}\n"
            f"$Python = '{PYTHON}'\n" + _HARNESS + action + '\n' + _RESULT
        )
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        result = subprocess.run(
            [str(POWERSHELL), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        output = next(line.removeprefix('RESULT:') for line in result.stdout.splitlines() if line.startswith('RESULT:'))
        return json.loads(output)

    def test_reusing_server_preserves_managed_ownership(self):
        result = self._run(_START, previous=[record()])
        self.assertTrue(result['entry']['owned'])
        self.assertEqual(101, result['entry']['pid'])
        self.assertTrue(result['records'][0]['owned'])

    def test_legacy_launcher_record_is_migrated_without_losing_ownership(self):
        result = self._run(_START, previous=[record(200, started=None)])
        self.assertTrue(result['entry']['owned'])
        self.assertEqual(101, result['entry']['pid'])
        self.assertEqual(200, result['entry']['launcher_pid'])
        self.assertEqual(STAMP, result['entry']['started_at'])

    def test_unmanaged_listener_is_identified_but_not_adopted(self):
        result = self._run(_START, previous=[record(None, owned=False, started=None)])
        self.assertFalse(result['entry']['owned'])
        self.assertEqual(101, result['entry']['pid'])
        self.assertTrue(result['warnings'])

    def test_new_server_records_listener_pid_not_venv_launcher_pid(self):
        result = self._run(_START, listeners={})
        self.assertTrue(result['entry']['owned'])
        self.assertEqual(101, result['entry']['pid'])
        self.assertEqual(200, result['entry']['launcher_pid'])

    def test_repeated_start_then_stop_uses_the_saved_ownership(self):
        result = self._run(_START + '\n' + _START + '\n. $StopScript', listeners={})
        self.assertEqual([101, 200], result['stopped'])
        self.assertIsNone(result['records'])

    def test_unrelated_process_cannot_inherit_old_ownership(self):
        changed = process()
        changed['CommandLine'] = 'python.exe -m another_application'
        result = self._run(_START, previous=[record()], processes=[changed])
        self.assertFalse(result['entry']['owned'])

    def test_stop_terminates_verified_listener_and_launcher(self):
        entry = {**record(), 'launcher_pid': 200, 'launcher_started_at': STAMP}
        result = self._run('. $StopScript', previous=[entry])
        self.assertEqual([101, 200], result['stopped'])
        self.assertIsNone(result['records'])

    def test_stop_leaves_unmanaged_process_running_and_keeps_record(self):
        result = self._run('. $StopScript', previous=[record(None, owned=False, started=None)])
        self.assertEqual([], result['stopped'])
        self.assertEqual(101, result['records'][0]['pid'])
        self.assertTrue(any('NOT stopped' in warning for warning in result['warnings']))

    def test_stop_does_not_kill_reused_pid(self):
        result = self._run('. $StopScript', previous=[record()],
                           processes=[process(created='2026-11-13T05:00:00Z')])
        self.assertEqual([], result['stopped'])
        self.assertTrue(result['warnings'])

    def test_stop_refuses_legacy_record_without_verifiable_start_time(self):
        result = self._run('. $StopScript', previous=[record(started=None)])
        self.assertEqual([], result['stopped'])
        self.assertTrue(any('Legacy records' in warning for warning in result['warnings']))

    def test_stop_does_not_hide_orphaned_listener(self):
        result = self._run('. $StopScript', previous=[record(9999)])
        self.assertEqual([], result['stopped'])
        self.assertEqual(101, result['records'][0]['pid'])
        self.assertFalse(result['records'][0]['owned'])

    def test_old_api_is_not_reported_as_ready(self):
        result = self._run('try { Assert-CoTesterApi } catch { $failure = $_.Exception.Message }')
        self.assertIn('outdated API', result['failure'])
        self.assertIn('101', result['failure'])
        self.assertEqual([], result['stopped'])

    def test_current_api_passes_capability_check(self):
        paths = [
            '/verifications/{verification_id}/feedback-reports',
            '/verifications/{verification_id}/feedback-reports/{report_id}',
            '/verifications/{verification_id}/feedback-reports/{report_id}/download',
        ]
        result = self._run('Assert-CoTesterApi', api_paths=paths)
        self.assertIsNone(result['failure'])


def _quote(path):
    return "'" + str(path).replace("'", "''") + "'"


_START = (
    "$entry = Start-Server 'co-tester' $Python "
    "@('-m','uvicorn','src.api.app:app','--host','127.0.0.1','--port','8000') $RunDirectory 8000"
)

_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$settings = Get-Content $FixturePath -Raw | ConvertFrom-Json
$decodedProcesses = Get-Content $StatePath -Raw | ConvertFrom-Json
$script:PreviousProcesses = @($decodedProcesses)
$script:MockProcesses = @{}
$script:MockListeners = @{}
$script:Stopped = New-Object 'System.Collections.Generic.List[int]'
$script:Warnings = New-Object 'System.Collections.Generic.List[string]'
foreach ($item in $settings.processes) {
    $item.CreationDate = [DateTime]::Parse($item.CreationDate).ToUniversalTime()
    $script:MockProcesses[[int]$item.ProcessId] = $item
}
foreach ($property in $settings.listeners.PSObject.Properties) {
    $script:MockListeners[[string]$property.Name] = [int]$property.Value
}
function Get-NetTCPConnection($LocalPort, $State, $ErrorAction) {
    if ($script:MockListeners.ContainsKey([string]$LocalPort)) {
        return [pscustomobject]@{ OwningProcess = $script:MockListeners[[string]$LocalPort] }
    }
}
function Get-CimInstance($ClassName, $Filter) {
    $requested = [int]([regex]::Match($Filter, '\d+').Value)
    return $script:MockProcesses[$requested]
}
function Stop-Process([int]$Id, $ErrorAction) {
    $script:Stopped.Add($Id)
    $script:MockProcesses.Remove($Id)
    foreach ($key in @($script:MockListeners.Keys)) {
        if ($script:MockListeners[$key] -eq $Id) { $script:MockListeners.Remove($key) }
    }
}
function Start-Process($FilePath, $ArgumentList, $WorkingDirectory, $RedirectStandardOutput,
                       $RedirectStandardError, [switch]$PassThru, $WindowStyle) {
    return [pscustomobject]@{ Id = 200 }
}
function Test-TcpPort([int]$Port) { return $script:MockListeners.ContainsKey([string]$Port) }
function Wait-TcpPort([int]$Port, [int]$TimeoutSeconds) { $script:MockListeners[[string]$Port] = 101 }
function Write-Warning([string]$Message) { $script:Warnings.Add($Message) }
function Invoke-RestMethod($Uri, $TimeoutSec) {
    $paths = @{}
    foreach ($path in $settings.api_paths) { $paths[$path] = @{} }
    return (@{ paths = $paths } | ConvertTo-Json -Depth 5 | ConvertFrom-Json)
}
. $HelperPath
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($StartScript, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw ($parseErrors | Out-String) }
foreach ($name in @('Start-Server', 'Assert-CoTesterApi')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    Invoke-Expression $function.Extent.Text
}
$entry = $null
$failure = $null
"""

_RESULT = r"""
$records = $null
if (Test-Path $StatePath) {
    $decodedRecords = Get-Content $StatePath -Raw | ConvertFrom-Json
    $records = @($decodedRecords)
}
$result = @{ entry = $entry; stopped = @($script:Stopped.ToArray()); warnings = @($script:Warnings.ToArray());
             records = $records; failure = $failure }
Write-Output ('RESULT:' + ($result | ConvertTo-Json -Depth 8 -Compress))
"""
