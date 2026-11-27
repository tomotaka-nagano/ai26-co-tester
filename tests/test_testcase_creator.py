import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

    @patch('src.creators.testcase_creator.Client')
    def test_both_repair_paths_preserve_payload_types_and_traceability(self, client):
        client.return_value.chat = FakeChat()
        original = [{'name': 'case-1', 'testcase_id': 'stable-id', 'scenario_id': 's1', 'viewpoint_ids': ['v1']}]
        creator = Creator('network API')
        results = [creator.repair(original, {}), creator.repair_validation_errors(original, [])]
        for cases in results:
            self.assertIs(cases[0]['payload']['flags'][0], True)
            self.assertIsNone(cases[0]['payload']['optional'])
            self.assertEqual('stable-id', cases[0]['testcase_id'])
            self.assertEqual('s1', cases[0]['scenario_id'])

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
