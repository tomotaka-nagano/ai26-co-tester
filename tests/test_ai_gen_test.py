import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anyio
from openai.lib._pydantic import to_strict_json_schema

from src.api.ai_gen_test import (
    MAX_BLOB_BYTES,
    AgenticTestRunner,
    AiGenTestClient,
    AiGenTestError,
    build_source_bundle,
)
from src.api.execution import GenerationPipeline, TestcaseValidationError as SchemaValidationError
from src.api.models import AgentDecision, AgentDecisionResponse
from src.api.repository import VerificationRepository
from src.schemas.testcase import Testcase as CaseSchema
from src.schemas.testcase import Testcases as CaseCollectionSchema
from src.schemas.testcase import executable_testcase


class TestcaseContractTest(unittest.TestCase):
    @patch('src.api.execution.TestcaseCreator')
    @patch('src.api.execution.Client')
    def test_additional_tests_repair_numeric_expected(self, client_class, creator_class):
        invalid = {'name': 'additional', 'steps': [{
            'description': 'check temperature',
            'trigger': {'type': 'time', 'seconds': 0},
            'assertions': [{'field': 'temperature', 'op': '>', 'expected': 'target_temperature'}],
        }]}
        repaired = json.loads(json.dumps(invalid))
        repaired['steps'][0]['assertions'][0]['expected'] = 80
        client_class.return_value.chat.create.return_value.content = {
            'continue_verification': True, 'reason': 'coverage',
            'testcases': [{'name': 'additional', 'payload_json': json.dumps(invalid)}],
        }
        creator_class.return_value.repair_validation_errors.return_value = [repaired]
        errors = [{'field': '$.scenarios[0].steps[0].assertions[0].expected',
                   'message': '> requires a numeric value', 'received': 'target_temperature'}]
        pipeline = GenerationPipeline(None, lambda _environment: ('rules', 'uri'))
        with patch.object(pipeline, '_load_source_documents', return_value='requirements'):
            with patch.object(pipeline, 'validate_testcases', side_effect=[
                {'valid': False, 'errors': errors}, {'valid': True, 'errors': []},
            ]) as validate:
                decision = pipeline.decide_additional_tests(None, 'rules', [], [])

        self.assertEqual(80, decision.testcases[0]['steps'][0]['assertions'][0]['expected'])
        self.assertEqual(2, validate.call_count)
        self.assertEqual(errors, creator_class.return_value.repair_validation_errors.call_args.args[1])

    @patch('src.api.execution.TestcaseCreator')
    def test_additional_test_schema_repairs_are_bounded(self, creator_class):
        errors = [{'message': '> requires a numeric value'}]
        pipeline = GenerationPipeline(None, lambda _environment: ('rules', 'uri'))
        creator_class.return_value.repair_validation_errors.return_value = [{'name': 'invalid'}]
        with patch.object(pipeline, 'validate_testcases', return_value={'valid': False, 'errors': errors}):
            with self.assertRaises(SchemaValidationError) as raised:
                pipeline._validate_additional_tests(None, 'rules', [{'name': 'invalid'}])

        self.assertEqual(2, creator_class.return_value.repair_validation_errors.call_count)
        self.assertEqual(errors, raised.exception.details)

    def test_agent_decision_schema_has_no_free_form_objects(self):
        def check_schema(node):
            if isinstance(node, dict):
                if node.get('type') == 'object':
                    self.assertIs(node.get('additionalProperties'), False)
                for value in node.values():
                    check_schema(value)
            elif isinstance(node, list):
                for value in node:
                    check_schema(value)

        schema = to_strict_json_schema(AgentDecisionResponse)
        check_schema(schema)
        self.assertNotIn('oneOf', json.dumps(schema))

    @patch('src.api.execution.Client')
    def test_additional_test_decision_returns_executable_dictionaries(self, client_class):
        client_class.return_value.chat.create.return_value.content = {
            'continue_verification': True,
            'reason': 'boundary coverage',
            'testcases': [{'name': 'additional', 'payload_json': json.dumps({'steps': [{
                'description': 'start', 'trigger': {'type': 'time', 'seconds': 0},
            }]})}],
        }
        pipeline = GenerationPipeline(None, lambda _environment: ('rules', 'uri'))
        with patch.object(pipeline, '_load_source_documents', return_value='requirements'):
            decision = pipeline.decide_additional_tests(None, 'rules', [], [])

        self.assertTrue(decision.continue_verification)
        trigger = executable_testcase(decision.testcases[0])['steps'][0]['trigger']
        self.assertEqual({'type': 'time', 'seconds': 0}, trigger)
        prompt = client_class.return_value.chat.create.call_args.args[0]
        self.assertIn('対象が実際に受け取った入力', prompt)
        self.assertIn('対象が実際に出した出力', prompt)
        self.assertIs(
            client_class.return_value.chat.create.call_args.kwargs['response_format'],
            AgentDecisionResponse,
        )

    def test_structured_output_schema_does_not_use_one_of(self):
        schema = json.dumps(CaseCollectionSchema.model_json_schema())

        self.assertNotIn('oneOf', schema)

    def test_time_trigger_omits_wait_condition_and_traceability(self):
        testcase = CaseSchema.model_validate({
            'name': 'time case',
            'testcase_id': 'case-id',
            'scenario_id': 'scenario-id',
            'viewpoint_ids': ['viewpoint-id'],
            'steps': [{
                'description': 'run',
                'trigger': {'type': 'time', 'seconds': 0},
                'actions': [{'type': 'boil'}],
            }],
        })

        payload = executable_testcase(testcase.model_dump(mode='json'))

        self.assertEqual({'type': 'time', 'seconds': 0.0}, payload['steps'][0]['trigger'])
        self.assertEqual({'type': 'boil'}, payload['steps'][0]['actions'][0])
        self.assertNotIn('testcase_id', payload)

    def test_wait_trigger_omits_time_seconds(self):
        testcase = CaseSchema.model_validate({
            'name': 'wait case',
            'steps': [{
                'description': 'wait',
                'trigger': {
                    'type': 'wait',
                    'condition': {'field': 'state', 'op': '==', 'value': 'boiling'},
                },
            }],
        })

        payload = executable_testcase(testcase.model_dump(mode='json'))

        self.assertNotIn('seconds', payload['steps'][0]['trigger'])
        self.assertEqual('state', payload['steps'][0]['trigger']['condition']['field'])


class SourceBundleTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        (self.root / 'src_cpp').mkdir()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_builds_manifest_from_allowed_sources(self):
        cmake = b'project(product)'
        source = b'int main() { return 0; }'
        (self.root / 'CMakeLists.txt').write_bytes(cmake)
        (self.root / 'src_cpp' / 'main.cpp').write_bytes(source)
        (self.root / 'src_cpp' / 'ignored.txt').write_text('ignored', encoding='utf-8')

        bundle = build_source_bundle(self.root, 'baseline')

        self.assertEqual('baseline', bundle.manifest['base_revision'])
        self.assertEqual(
            ['CMakeLists.txt', 'src_cpp/main.cpp'],
            [entry['path'] for entry in bundle.manifest['files']],
        )
        self.assertEqual(
            hashlib.sha256(source).hexdigest(),
            bundle.manifest['files'][1]['sha256'],
        )

    def test_rejects_empty_source_root(self):
        with self.assertRaisesRegex(ValueError, 'アップロード対象'):
            build_source_bundle(self.root, 'baseline')

    def test_rejects_oversized_blob(self):
        (self.root / 'src_cpp' / 'large.cpp').write_bytes(b'x' * (MAX_BLOB_BYTES + 1))
        with self.assertRaisesRegex(ValueError, '1 MB'):
            build_source_bundle(self.root, 'baseline')

    def test_blob_url_uses_mcp_origin(self):
        client = AiGenTestClient('http://127.0.0.1:8001/mcp')
        self.assertEqual(
            'http://127.0.0.1:8001/blobs/abc', client._blob_url('abc')
        )

    def test_validation_preserves_schema_errors(self):
        async def call_tool(_name, _arguments):
            return SimpleNamespace(
                structured_content={
                    'valid': False,
                    'errors': [{
                        'code': 'INVALID_SCHEMA',
                        'field': '$.scenarios[0].steps[0].trigger.condition',
                        'message': 'Extra inputs are not permitted',
                    }],
                },
                content=[],
                is_error=False,
            )

        client = AiGenTestClient('http://127.0.0.1:8001/mcp')
        client._session = SimpleNamespace(call_tool=call_tool)

        result = anyio.run(client.validate_test_case, {'scenarios': []})

        self.assertFalse(result['valid'])
        self.assertIn('trigger.condition', result['errors'][0]['field'])

    def test_validation_rejects_response_without_valid(self):
        async def call_tool(_name, _arguments):
            return SimpleNamespace(
                structured_content={'errors': []}, content=[], is_error=False
            )

        client = AiGenTestClient('http://127.0.0.1:8001/mcp')
        client._session = SimpleNamespace(call_tool=call_tool)

        with self.assertRaisesRegex(AiGenTestError, 'INVALID_RESPONSE'):
            anyio.run(client.validate_test_case, {'scenarios': []})

    def test_repository_migrates_existing_database(self):
        database_path = self.root / 'legacy.db'
        connection = sqlite3.connect(database_path)
        try:
            connection.execute(
                'CREATE TABLE verifications ('
                'id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, '
                'source_id TEXT, workflow_step_id TEXT NOT NULL, status TEXT NOT NULL, '
                'request_json TEXT NOT NULL, progress_total INTEGER NOT NULL, '
                'progress_completed INTEGER NOT NULL, result_json TEXT, '
                'artifacts_json TEXT, error TEXT, cancel_requested INTEGER NOT NULL '
                'DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)'
            )
            connection.commit()
        finally:
            connection.close()

        VerificationRepository(database_path)

        connection = sqlite3.connect(database_path)
        try:
            columns = {
                row[1] for row in connection.execute('PRAGMA table_info(verifications)')
            }
        finally:
            connection.close()
        self.assertTrue(
            {
                'source_set_id',
                'remote_test_id',
                'remote_phase',
                'agent_round',
                'error_details_json',
            } <= columns
        )

    @patch('src.api.ai_gen_test.AiGenTestClient')
    def test_agentic_runner_executes_additional_round(self, client_class):
        (self.root / 'CMakeLists.txt').write_text('project(product)', encoding='utf-8')
        (self.root / 'src_cpp' / 'main.cpp').write_text('int main() {}', encoding='utf-8')
        testcase_path = self.root / 'testcases.json'
        testcase_path.write_text(
            '[{"name": "initial", "testcase_id": "case-id", '
            '"scenario_id": "scenario-id", "viewpoint_ids": ["viewpoint-id"]}]',
            encoding='utf-8',
        )
        client = FakeAiGenTestClient()
        client_class.return_value = client
        config = SimpleNamespace(
            url='http://127.0.0.1:8001/mcp',
            timeout_seconds=30,
            base_revision='baseline',
            max_rounds=3,
            poll_interval_seconds=0,
        )
        decisions = iter([
            AgentDecision(
                continue_verification=True,
                reason='境界値を追加',
                testcases=[{'name': 'additional'}],
            ),
            AgentDecision(
                continue_verification=False,
                reason='網羅済み',
                testcases=[],
            ),
        ])
        runner = AgenticTestRunner(SimpleNamespace(resolve=lambda _product: self.root))

        async def validate_and_decide():
            await anyio.sleep(0)
            return next(decisions)

        def decide(_rules, _testcases, _results):
            return anyio.run(validate_and_decide)

        result, log_path, decision_path = runner.run(
            config,
            SimpleNamespace(),
            testcase_path,
            self.root,
            lambda _completed, _total: None,
            lambda: False,
            lambda _status: None,
            lambda _source_set_id: None,
            decide,
        )

        self.assertEqual('Fail', result['verdict'])
        self.assertEqual({'passed': 1, 'failed': 1, 'unable': 0}, result['counts'])
        self.assertEqual(2, len(json.loads(log_path.read_text(encoding='utf-8'))))
        logs = json.loads(log_path.read_text(encoding='utf-8'))
        self.assertEqual('initial', logs[0]['testcases'][0]['name'])
        self.assertEqual('additional', logs[1]['testcases'][0]['name'])
        self.assertEqual(2, len(json.loads(decision_path.read_text(encoding='utf-8'))))
        submitted = client.submitted_testcases[0]['scenarios'][0]
        self.assertEqual({'name': 'initial'}, submitted)


class FakeAiGenTestClient:
    def __init__(self):
        self.round = 0
        self.submitted_testcases = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc_value, _traceback):
        pass

    async def read_rules(self):
        return 'rules'

    async def upload_source(self, _bundle):
        return 'source-set-1'

    async def run_test(self, _test_case, _source_set_id, _interval, _canceled, changed):
        self.round += 1
        self.submitted_testcases.append(_test_case)
        changed({'test_id': f'test-{self.round}', 'status': 'completed'})
        status = 'passed' if self.round == 1 else 'failed'
        return {
            'test_id': f'test-{self.round}',
            'status': 'completed',
            'result': {'scenarios': [{'name': f'case-{self.round}', 'status': status}]},
        }


if __name__ == '__main__':
    unittest.main()
