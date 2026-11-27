import unittest
import json
import anyio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.api.execution import GenerationPipeline
from src.api.ai_gen_test import AgenticTestRunner, AiGenTestClient, AiGenTestError, RemoteTestCanceled
from src.api.models import AgentDecision
from src.schemas.environment import EnvironmentContract, GeneratedCases, McpExecutionProfile
from src.schemas.testcase import executable_testcase


class EnvironmentPayloadTest(unittest.TestCase):
    def test_generated_payload_keeps_environment_types_and_fields(self):
        response = GeneratedCases.model_validate({'items': [{
            'name': 'network check',
            'payload_json': '{"request":{"method":"GET"},"expected":[true,false],"optional":null}',
        }]})
        case = response.to_testcases()[0]
        payload = executable_testcase(case)
        self.assertIs(payload['expected'][0], True)
        self.assertIs(payload['expected'][1], False)
        self.assertIsNone(payload['optional'])
        self.assertEqual({'method': 'GET'}, payload['request'])
        self.assertNotIn('testcase_id', payload)

    def test_environment_metadata_names_are_not_stripped_from_payload(self):
        case = {'testcase_id': 'tracking', 'payload': {'testcase_id': 'environment-id'}}
        self.assertEqual({'testcase_id': 'environment-id'}, executable_testcase(case))

    def test_non_object_payload_is_rejected(self):
        response = GeneratedCases.model_validate({'items': [{'name': 'invalid', 'payload_json': '[]'}]})
        with self.assertRaises(ValueError):
            response.to_testcases()

    def test_nonstandard_json_numbers_are_rejected(self):
        response = GeneratedCases.model_validate({'items': [{'name': 'invalid', 'payload_json': '{"value":NaN}'}]})
        with self.assertRaises(ValueError):
            response.to_testcases()


class ContractValidationTest(unittest.TestCase):
    def setUp(self):
        self.contract = EnvironmentContract(environment_version='network-v2', batch_field='checks', case_schema={
            'type': 'object', 'required': ['request', 'expected'], 'additionalProperties': False,
            'properties': {'request': {'type': 'string'}, 'expected': {'type': 'array', 'items': {'type': 'boolean'}}},
        })

    def test_schema_accepts_boolean_arrays_and_rejects_numbers(self):
        cases = [{'payload': {'request': 'GET /health', 'expected': [True, False]}}]
        self.assertTrue(self.contract.validate_cases(cases)['valid'])
        cases[0]['payload']['expected'] = [1, 0]
        result = self.contract.validate_cases(cases)
        self.assertFalse(result['valid'])
        self.assertEqual('$/cases/0/expected/0', result['errors'][0]['field'])
        self.assertEqual(1, result['errors'][0]['received'])

    def test_batch_uses_environment_wrapper_or_root_array(self):
        cases = [{'payload': {'request': 'GET', 'expected': []}}]
        self.assertEqual({'checks': [cases[0]['payload']]}, self.contract.batch(cases))
        self.contract.batch_field = None
        self.assertEqual([cases[0]['payload']], self.contract.batch(cases))

    def test_nonlocal_schema_references_are_rejected(self):
        with self.assertRaises(ValueError):
            EnvironmentContract(environment_version='bad', case_schema={'$ref': 'https://invalid.test/schema'})

    def test_case_only_results_are_normalized_and_missing_cases_are_unable(self):
        profile = McpExecutionProfile(
            submit_tool='network_check', payload_argument='checks', cases_pointer='/checks',
            case_key_pointer='/endpoint', payload_key_pointer='/request', case_status_pointer='/outcome',
            status_map={'ok': 'passed', 'bad': 'failed'}, canonical_steps_pointer=None,
        )
        cases = [{'name': 'health', 'testcase_id': 'c1', 'payload': {'request': '/health'}},
                 {'name': 'missing', 'testcase_id': 'c2', 'payload': {'request': '/missing'}}]
        raw = {'checks': [{'endpoint': '/health', 'outcome': 'bad'}]}
        normalized = profile.normalize(raw, cases)
        self.assertEqual(raw, normalized['raw_response'])
        results = normalized['result']['scenarios']
        self.assertEqual(['failed', 'unable'], [item['status'] for item in results])
        self.assertEqual('c1', results[0]['testcase_id'])
        self.assertNotIn('steps', results[0])

    def test_job_profile_requires_cancel_and_status_result_tools(self):
        with self.assertRaises(ValueError):
            McpExecutionProfile(mode='job', submit_tool='run', payload_argument='input')

    def test_ambiguous_duplicate_results_are_rejected(self):
        profile = McpExecutionProfile(submit_tool='run', payload_argument='cases', cases_pointer='/cases')
        cases = [{'name': 'one', 'testcase_id': 'c1', 'payload': {'name': 'one'}}]
        response = {'cases': [{'name': 'one', 'status': 'passed'}, {'name': 'one', 'status': 'passed'}]}
        with self.assertRaises(ValueError):
            profile.normalize(response, cases)

    def test_generation_validation_and_repair_reuse_snapshot(self):
        provider = Mock(return_value=('network://contract', self.contract.model_dump_json()))
        remote = Mock(return_value={'valid': True, 'errors': []})
        pipeline = GenerationPipeline(None, Mock(return_value=('network://docs', 'Network API')), remote, provider)
        request = SimpleNamespace(test_environment_id='network')
        cases = [{'payload': {'request': 'GET /health', 'expected': [True, False]}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt = pipeline._interface_document(request, root)
            self.assertIn('network-v2', prompt)
            provider.side_effect = AssertionError('must not reread live contract')
            self.assertTrue(pipeline.validate_testcases(request, cases, root)['valid'])
            self.assertEqual({'checks': [cases[0]['payload']]}, remote.call_args.args[1])
            with patch('src.api.execution.TestcaseCreator') as creator:
                creator.return_value.repair.return_value = cases
                pipeline.repair_testcases(request, cases, SimpleNamespace(model_dump=lambda **_: {}), root)
                self.assertIn('network-v2', creator.call_args.args[0])
            with patch('src.api.execution.Client') as client, patch.object(
                pipeline, '_load_source_documents', return_value='requirements',
            ), patch('src.api.execution.TestcaseCreator') as creator:
                client.return_value.chat.create.return_value.content = {
                    'continue_verification': True, 'reason': 'coverage', 'testcases': [{
                        'name': 'invalid', 'payload_json': '{"request":"GET /health","expected":[1]}',
                    }],
                }
                creator.return_value.repair_validation_errors.return_value = cases
                decision = pipeline.decide_additional_tests(request, 'live rules must be ignored', [], [], root)
                self.assertIs(decision.testcases[0]['payload']['expected'][0], True)
                self.assertIn('network-v2', creator.call_args.args[0])
                self.assertIn('network-v2', client.return_value.chat.create.call_args.args[0])
                self.assertNotIn('live rules must be ignored', client.return_value.chat.create.call_args.args[0])
            manifest = json.loads((root / 'source-manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(['test_case_rules', 'environment_contract'], [item['role'] for item in manifest])
            self.assertEqual(64, len(manifest[1]['sha256']))
            (root / 'inputs' / 'environment-contract.json').write_text('{}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                pipeline.validate_testcases(request, cases, root)
        self.assertEqual(1, provider.call_count)


class GenericMcpExecutionTest(unittest.TestCase):
    def setUp(self):
        self.profile = McpExecutionProfile(
            submit_tool='probe_network', payload_argument='specs', cases_pointer='/checks',
            case_key_pointer='/endpoint', payload_key_pointer='/request', case_status_pointer='/outcome',
            status_map={'ok': 'passed'}, canonical_steps_pointer=None,
        )
        self.contract = EnvironmentContract(
            environment_version='net-v1', batch_field=None, case_schema={'type': 'object'}, execution=self.profile,
        )
        self.cases = [{'name': 'probe', 'testcase_id': 'c1', 'payload': {'request': '/health', 'flags': [True]}}]
        self.calls = []

        async def call_tool(name, arguments):
            self.calls.append((name, arguments))
            return SimpleNamespace(
                structured_content={'checks': [{'endpoint': '/health', 'outcome': 'ok'}]}, content=[], is_error=False,
            )

        async def list_tools(cursor=None):
            return SimpleNamespace(nextCursor=None, tools=[SimpleNamespace(
                name='probe_network', inputSchema={
                    'type': 'object', 'required': ['specs'], 'additionalProperties': False,
                    'properties': {'specs': {'type': 'array'}},
                },
            )])

        self.client = InMemoryMcpClient('http://unused/mcp')
        self.client._session = SimpleNamespace(call_tool=call_tool, list_tools=list_tools)

    def test_sync_environment_executes_without_cpp_or_pot_tools(self):
        async def run():
            await self.client.prepare_profile(self.profile)
            return await self.client.run_contract(self.contract, self.cases, None, 0, lambda: False, lambda _: None)

        result = anyio.run(run)
        self.assertEqual([('probe_network', {'specs': [self.cases[0]['payload']]})], self.calls)
        self.assertIs(self.calls[0][1]['specs'][0]['flags'][0], True)
        self.assertEqual('passed', result['result']['scenarios'][0]['status'])
        self.assertEqual('c1', result['result']['scenarios'][0]['testcase_id'])

    def test_pot_adapter_exposes_payload_steps_to_existing_tree(self):
        cases = [{'name': 'pot', 'payload': {'steps': [{'description': 'boil'}], 'optional': None}}]
        snapshot = AgenticTestRunner._snapshot_testcases(cases, None)
        self.assertEqual([{'description': 'boil'}], snapshot[0]['steps'])
        self.assertIsNone(snapshot[0]['payload']['optional'])
        self.assertNotIn('steps', cases[0])
        self.assertNotIn('steps', AgenticTestRunner._snapshot_testcases(cases, self.profile)[0])

    def test_mismatched_tool_input_is_rejected_before_invocation(self):
        self.profile.payload_argument = 'wrong'

        async def run():
            await self.client.prepare_profile(self.profile)
            await self.client.run_contract(self.contract, self.cases, None, 0, lambda: False, lambda _: None)

        with self.assertRaisesRegex(AiGenTestError, 'INVALID_CONTRACT'):
            anyio.run(run)
        self.assertEqual([], self.calls)

    def test_job_profile_polls_and_reads_result_with_custom_tool_arguments(self):
        self._job_session()

        async def run():
            await self.client.prepare_profile(self.profile)
            return await self.client.run_contract(self.contract, self.cases, None, 0, lambda: False, lambda _: None)

        result = anyio.run(run)
        self.assertEqual(['launch', 'query', 'fetch'], [name for name, _ in self.calls])
        self.assertEqual({'job': 'j1'}, self.calls[1][1])
        self.assertEqual('passed', result['result']['scenarios'][0]['status'])

    def test_job_cancellation_is_sent_and_never_returns_success(self):
        self._job_session()

        async def run():
            await self.client.prepare_profile(self.profile)
            return await self.client.run_contract(
                self.contract, self.cases, None, 0, lambda: bool(self.calls), lambda _: None,
            )

        with self.assertRaises(RemoteTestCanceled):
            anyio.run(run)
        self.assertEqual(['launch', 'abort', 'query'], [name for name, _ in self.calls])

    def _job_session(self):
        self.profile.mode = 'job'
        self.profile.submit_tool = 'launch'
        self.profile.status_tool = 'query'
        self.profile.result_tool = 'fetch'
        self.profile.cancel_tool = 'abort'
        self.profile.id_argument = 'job'
        self.profile.id_pointer = '/job'
        self.profile.status_pointer = '/state'

        async def call_tool(name, arguments):
            self.calls.append((name, arguments))
            responses = {'launch': {'job': 'j1'}, 'query': {'state': 'completed'}, 'abort': {},
                         'fetch': {'checks': [{'endpoint': '/health', 'outcome': 'ok'}]}}
            return SimpleNamespace(structured_content=responses[name], content=[], is_error=False)

        async def list_tools(cursor=None):
            tools = [SimpleNamespace(name=name, inputSchema={'type': 'object'})
                     for name in ('launch', 'query', 'fetch', 'abort')]
            return SimpleNamespace(nextCursor=None, tools=tools)

        self.client._session = SimpleNamespace(call_tool=call_tool, list_tools=list_tools)

    def test_agentic_runner_pins_rules_and_executes_two_rounds_without_source_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'inputs').mkdir()
            contract_path = root / 'inputs' / 'environment-contract.json'
            contract_path.write_text(self.contract.model_dump_json(), encoding='utf-8')
            (root / 'inputs' / 'mcp-interface.md').write_text('pinned network rules', encoding='utf-8')
            path = root / 'testcases.json'
            path.write_text(json.dumps(self.cases), encoding='utf-8')
            config = SimpleNamespace(url='http://unused', timeout_seconds=5, backend='mcp-contract',
                                     max_rounds=2, poll_interval_seconds=0)
            resolver = SimpleNamespace(resolve=Mock(side_effect=AssertionError('no source upload required')))

            def decide(rules, _cases, _results):
                self.assertIn('pinned network rules', rules)
                self.assertIn('net-v1', rules)
                return AgentDecision(continue_verification=True, reason='additional', testcases=[{
                    'name': 'additional', 'testcase_id': 'c2', 'payload': {'request': '/health'},
                }])

            with patch('src.api.ai_gen_test.AiGenTestClient', return_value=self.client):
                summary, log_path, _ = AgenticTestRunner(resolver).run(
                    config, None, path, root, lambda *_: None, lambda: False, lambda _: None,
                    Mock(side_effect=AssertionError('must not upload')), decide,
                )
            self.assertEqual({'passed': 2, 'failed': 0, 'unable': 0}, summary['counts'])
            logs = json.loads(log_path.read_text(encoding='utf-8'))
            self.assertEqual(['c1', 'c2'], [entry['result']['scenarios'][0]['testcase_id'] for entry in logs])
            self.assertTrue(all('raw_response' in entry for entry in logs))


class InMemoryMcpClient(AiGenTestClient):
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass
