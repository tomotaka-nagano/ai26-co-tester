import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.creators.testcase_creator import (
    TestcaseCreator as Creator,
    TestcaseGenerationError as GenerationError,
    TestcaseGenerationTimeout as GenerationTimeout,
)


class FakeChat:
    def __init__(self, failures=0):
        self.failures = failures
        self.calls = 0

    def create(self, _prompt, response_format=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError('AI timeout')
        return SimpleNamespace(content={
            'items': [{
                'name': 'case-1',
                'payload_json': json.dumps({'flags': [True, False], 'optional': None, 'steps': [{
                    'description': 'start',
                    'trigger': {'type': 'time', 'seconds': 0},
                }]}),
            }],
        })


class TestTestcaseCreator(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.scenarios = self.root / 'scenarios.json'
        self.scenarios.write_text(json.dumps({'items': [{
            'scenario_id': 'scenario-1',
            'summary': 'scenario',
            'viewpoints': ['viewpoint'],
            'viewpoint_ids': ['viewpoint-1'],
        }]}), encoding='utf-8')

    def tearDown(self):
        self.temp.cleanup()

    def test_generate_requests_paired_boundary_observations_without_inventing_signals(self):
        create = Mock(return_value=FakeChat().create(''))
        rules = 'app_input と app_output は I/F 資料で実測可能。internal_register は非公開。'
        with patch.object(Creator, '_generation_client', return_value=SimpleNamespace(chat=SimpleNamespace(create=create))):
            Creator(rules).generate(self.scenarios)
        prompt = create.call_args.args[0]
        for expected in [rules, '同じテストケース実行', '操作前後', '対象が実際に受け取った入力',
                         '対象が実際に出した出力', '観測できない', '観測点を捏造しない']:
            self.assertIn(expected, prompt)

    def test_generate_retries_and_writes_progress_checkpoint(self):
        chat = FakeChat(failures=1)
        client = SimpleNamespace(chat=chat)
        progress = []
        checkpoint = self.root / 'checkpoint.json'

        with patch.object(Creator, '_generation_client', return_value=client):
            groups = Creator('api').generate(
                self.scenarios, lambda done, total: progress.append((done, total)),
                checkpoint_path=checkpoint,
            )

        self.assertEqual(chat.calls, 2)
        self.assertEqual(progress, [(0, 1), (1, 1)])
        self.assertEqual(groups[0][0]['scenario_id'], 'scenario-1')
        self.assertIs(groups[0][0]['payload']['flags'][0], True)
        self.assertIsNone(groups[0][0]['payload']['optional'])
        self.assertEqual(json.loads(checkpoint.read_text())['completed'], 1)

    def test_generate_stops_after_three_attempts(self):
        chat = FakeChat(failures=3)
        client = SimpleNamespace(chat=chat)

        with patch.object(Creator, '_generation_client', return_value=client):
            with self.assertRaises(GenerationError) as raised:
                Creator('api').generate(self.scenarios)

        self.assertEqual(chat.calls, 3)
        self.assertEqual(raised.exception.code, 'TESTCASE_GENERATION_FAILED')
        self.assertEqual(raised.exception.details['attempts'], 3)

    def test_generate_retries_invalid_payload_json_without_advancing_progress(self):
        valid = FakeChat().create('')
        invalid = SimpleNamespace(content={'items': [{'name': 'case-1', 'payload_json': '{} {}'}]})
        chat = SimpleNamespace(create=Mock(side_effect=[invalid, valid]))
        progress = Mock()
        with patch.object(Creator, '_generation_client', return_value=SimpleNamespace(chat=chat)):
            groups = Creator('api').generate(self.scenarios, progress=progress)

        self.assertEqual(chat.create.call_count, 2)
        self.assertEqual([call.args for call in progress.call_args_list], [(0, 1), (1, 1)])
        self.assertIs(groups[0][0]['payload']['flags'][0], True)

    def test_generate_reports_scenario_when_payload_json_remains_invalid(self):
        payload = '{}' + ' ' * 444 + '{}'
        response = SimpleNamespace(content={'items': [{'name': 'case-1', 'payload_json': payload}]})
        chat = SimpleNamespace(create=Mock(return_value=response))
        with patch.object(Creator, '_generation_client', return_value=SimpleNamespace(chat=chat)):
            with self.assertRaises(GenerationError) as raised:
                Creator('api').generate(self.scenarios)

        self.assertEqual(chat.create.call_count, 3)
        self.assertEqual(raised.exception.code, 'TESTCASE_GENERATION_FAILED')
        self.assertEqual(raised.exception.details['scenario_number'], 1)
        self.assertEqual(raised.exception.details['reason'], 'Extra data: line 1 column 447 (char 446)')

    @patch('src.creators.testcase_creator.Client')
    def test_both_repair_paths_preserve_payload_types_and_traceability(self, client):
        create = Mock(side_effect=FakeChat().create)
        client.return_value.chat.create = create
        original = [{'name': 'case-1', 'testcase_id': 'stable-id', 'scenario_id': 's1', 'viewpoint_ids': ['v1']}]
        creator = Creator('network API')
        results = [creator.repair(original, {}), creator.repair_validation_errors(original, [])]
        for cases in results:
            self.assertIs(cases[0]['payload']['flags'][0], True)
            self.assertIsNone(cases[0]['payload']['optional'])
            self.assertEqual('stable-id', cases[0]['testcase_id'])
            self.assertEqual('s1', cases[0]['scenario_id'])
        for call in create.call_args_list:
            self.assertIn('影響を受けない境界観測を維持', call.args[0])

    def test_generate_does_not_retry_bad_request(self):
        class BadRequestError(Exception):
            status_code = 400

        chat = FakeChat(failures=1)
        chat.create = unittest.mock.Mock(side_effect=BadRequestError('invalid schema'))
        client = SimpleNamespace(chat=chat)

        with patch.object(Creator, '_generation_client', return_value=client):
            with self.assertRaises(GenerationError) as raised:
                Creator('api').generate(self.scenarios)

        self.assertEqual(chat.create.call_count, 1)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.details['reason'], 'invalid schema')

    def test_generate_enforces_overall_deadline(self):
        client = SimpleNamespace(chat=FakeChat())

        with patch.object(Creator, '_generation_client', return_value=client):
            with patch('src.creators.testcase_creator.time.monotonic', side_effect=[0, 901]):
                with self.assertRaises(GenerationTimeout):
                    Creator('api').generate(self.scenarios)

    def test_generate_propagates_cancellation(self):
        class Canceled(Exception):
            pass

        client = SimpleNamespace(chat=FakeChat())

        def cancel():
            raise Canceled

        with patch.object(Creator, '_generation_client', return_value=client):
            with self.assertRaises(Canceled):
                Creator('api').generate(self.scenarios, canceled=cancel)


if __name__ == '__main__':
    unittest.main()
