import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject
import httpx
from openai import RateLimitError

from src.api.app import create_app
from src.api.feedback_models import (
    FeedbackAnalysis, FeedbackFinding, FeedbackReport, ReportSnapshot, SelectedAnalysis, SelectedApplicationBehavior,
    SelectedFinding,
)
from src.api.feedback_repository import FeedbackRepository
from src.api.feedback_reports import analyze_snapshot
from src.api.models import VerificationCreate
from src.api.repository import VerificationRepository
from src.api.service import VerificationService


def inconclusive_behavior():
    return SelectedApplicationBehavior(
        verdict='inconclusive', rationale='アプリケーション境界の入出力が未確認', environment_check='切り分けには追加計測が必要',
        observed_inputs=[], observed_outputs=[], test_side_facts=[],
    )


def report_client():
    return patch('src.api.feedback_reports.Client', return_value=Mock(context_window=24000, max_output_tokens=8000))


class FeedbackReportTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repository = VerificationRepository(self.root / 'jobs.db')
        self.service = VerificationService(self.repository, Mock(), Mock(), Mock(), self.root / 'jobs')
        self.reports = self.service.feedback_reports
        self.reports.analyze = lambda _: FeedbackAnalysis(summary='追加修正の指摘なし', findings=[], unverified=[])
        self.client = TestClient(create_app(self.service))
        request = VerificationCreate(
            workflow_step_id='step-1', requirements={'path': 'live.md'}, product={'path': 'product'},
            test_environment_id='local', idempotency_key='report-test',
        )
        self.repository.create('job-1', request)
        self.job = self.root / 'jobs' / 'job-1'
        self.job.mkdir(parents=True)
        self.base = '/verifications/job-1/feedback-reports'
        self._write_artifacts()

    def tearDown(self):
        self.service.close()
        self.temporary.cleanup()

    def _write_artifacts(self):
        inputs = self.job / 'inputs'
        inputs.mkdir()
        self.requirement = inputs / 'requirements.md'
        self.requirement.write_text('The target temperature shall be 98 degrees.', encoding='utf-8')
        self._manifest(self.requirement)
        cases = self.job / 'testcases.json'
        cases.write_text('[{"testcase_id":"case-1","name":"temperature","payload":{"expected":98}}]', encoding='utf-8')
        log = self.job / 'execution-log-round-1.json'
        log.write_text('[{"testcase_id":"case-1","status":"failed","actual":90}]', encoding='utf-8')
        self.repository.create_testcase_revision('job-1', cases, 'ai_generated')
        self.repository.create_execution_round('job-1', 1, 1, None, 'Fail', {'failed': 1}, log)
        self.repository.update(
            'job-1', status='completed',
            result_json={'verdict': 'Fail', 'counts': {'passed': 0, 'failed': 1, 'unable': 0}},
            artifacts_json={'testcases_path': str(cases), 'execution_log_path': str(log),
                            'source_manifest_path': str(self.job / 'source-manifest.json')},
        )

    def _manifest(self, path: Path, digest: str | None = None):
        entry = {
            'role': 'requirement_spec', 'snapshot_path': str(path), 'source_path': 'live-requirements.md',
            'sha256': digest or hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        (self.job / 'source-manifest.json').write_text(json.dumps([entry]), encoding='utf-8')

    def _start(self):
        response = self.client.post(self.base)
        self.assertEqual(202, response.status_code, response.text)
        return response.json()['report_id']

    def _wait(self, report_id: str):
        for _ in range(200):
            state = self.client.get(f'{self.base}/{report_id}').json()
            if state['status'] != 'generating':
                return state
            time.sleep(0.01)
        self.fail('レポート生成が終了しませんでした')

    def _json(self, report_id: str):
        response = self.client.get(f'{self.base}/{report_id}/download?format=json')
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    @staticmethod
    def _finding(snapshot, category='product'):
        source = next(item for item in snapshot.evidence if item.kind == 'requirement_spec')
        execution = next(item for item in snapshot.evidence if item.kind == 'execution' and item.format == 'json')
        return FeedbackFinding(
            title='温度不一致', category=category, audiences=['product', 'environment'],
            priority='high', priority_reason='要求動作を満たさない', resolution='needs_confirmation', confidence=0.6,
            facts=[{'text': '実際値は90', 'evidence': [
                {'evidence_id': execution.evidence_id, 'pointer': '/0/actual', 'quote': '90'},
            ]}],
            requirements=[{'evidence_id': source.evidence_id, 'pointer': '', 'quote': '98 degrees'}],
            reproduction=['case-1を実行'], expected='98度', actual='90度', hypotheses=['制御または観測の問題'],
            missing_information=['実機での値'], recommendations=['温度制御と観測の対応を調査'],
            retest=['98度の要求と実際値を比較'],
        )

    def test_downloads_agree_and_do_not_change_verification(self):
        before = self.repository.get('job-1')
        report_id = self._start()
        state = self._wait(report_id)
        self.assertEqual('completed', state['status'])
        report = self._json(report_id)
        markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown')
        self.assertEqual(200, markdown.status_code)
        self.assertIn('text/markdown', markdown.headers['content-type'])
        self.assertIn('attachment', markdown.headers['content-disposition'])
        self.assertIn(report_id, markdown.text)
        self.assertIn('Fail', markdown.text)
        self.assertEqual({'passed': 0, 'failed': 1, 'unable': 0}, report['snapshot']['counts'])
        snapshot_bytes = (self.job / 'feedback-reports' / report_id / 'snapshot.json').read_bytes()
        self.assertEqual(hashlib.sha256(snapshot_bytes).hexdigest(), report['snapshot_sha256'])
        self.assertEqual(json.loads(snapshot_bytes), report['snapshot'])
        self.assertEqual(before, self.repository.get('job-1'))
        self.assertEqual('completed', FeedbackRepository(self.repository.database_path).get('job-1', report_id).status)

    def test_mixed_findings_are_separated_and_requirement_quotes_are_preserved(self):
        self.reports.analyze = lambda snapshot: FeedbackAnalysis(
            summary='分類別の指摘',
            findings=[self._finding(snapshot, kind)
                      for kind in ['product', 'environment', 'testcase', 'requirement', 'unknown']],
            unverified=['実機は未確認'],
        )
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        report = self._json(report_id)
        self.assertEqual(5, len(report['analysis']['findings']))
        markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown').text
        for heading in ['テスト対象ソフトウェアへのフィードバック', 'テスト環境へのフィードバック', '要求の曖昧さ・判断保留事項']:
            self.assertIn(heading, markdown)
        self.assertIn('98 degrees', markdown)

    def test_selected_count_citation_generates_both_formats_without_ai_pointer_or_quote(self):
        self.reports.analyze = None

        def respond(prompt, response_format):
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            record = next(item for item in payload['records'] if item['kind'] == 'verification')
            candidate = record['value']['result']['counts']['failed']
            finding = SelectedFinding(
                title='Counts', category='unknown', audiences=['product'], priority='low',
                priority_reason='Check', resolution='needs_confirmation', confidence=0,
                facts=[{'text': 'Counts', 'evidence': [{
                    'citation_id': candidate['citation_id'],
                }]}], requirements=[], reproduction=[], expected='Unknown', actual='Recorded',
                hypotheses=[], missing_information=[], recommendations=[], retest=[],
                application_behavior=inconclusive_behavior(),
            )
            return SimpleNamespace(content=SelectedAnalysis(summary='Counts', findings=[finding], unverified=[]))

        with report_client() as client:
            client.return_value.chat.create.side_effect = respond
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
        report = self._json(report_id)
        reference = report['analysis']['findings'][0]['facts'][0]['evidence'][0]
        self.assertEqual('/result/counts/failed', reference['pointer'])
        self.assertEqual('1', reference['quote'])
        self.assertNotIn('citation_id', reference)
        self.assertEqual('5', report['prompt_version'])
        self.assertEqual('inconclusive', report['analysis']['findings'][0]['application_behavior']['verdict'])
        self.assertEqual(200, self.client.get(f'{self.base}/{report_id}/download?format=markdown').status_code)

    def test_application_behavior_rejects_expected_as_input_and_reports_observed_changes(self):
        self.reports.analyze = None
        log = self.job / 'execution-log-round-1.json'
        log.write_text(json.dumps([{'result': {'scenarios': [{
            'testcase_id': 'case-1', 'status': 'failed', 'steps': [
                {'triggered_at': 0, 'assertions': [
                    {'field': 'setpoint_input', 'expected': 95, 'actual': 95, 'passed': True},
                    {'field': 'setpoint_output', 'expected': 95, 'actual': 95, 'passed': True},
                ]},
                {'triggered_at': 2, 'assertions': [
                    {'field': 'setpoint_input', 'expected': 98, 'actual': 98, 'passed': True},
                    {'field': 'setpoint_output', 'expected': 98, 'actual': 90, 'passed': False},
                ]},
            ],
        }]}}]), encoding='utf-8')

        def respond(prompt, response_format):
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            case = next(item['value'] for item in payload['records']
                        if item['pointer'] == '/0/result/scenarios/0')
            before, after = [step['assertions'] for step in case['steps']]
            requirement = next(item['value'] for item in payload['context'] if item['kind'] == 'requirement_spec')
            definition = next(item['value'] for item in payload['records'] if item['kind'] == 'testcases')
            input_before, input_after = [part[0]['citation_id'] for part in (before, after)]
            output_before, output_after = [part[1]['citation_id'] for part in (before, after)]
            expected_id = definition['payload']['expected']['citation_id']
            first_input_id = expected_id if client.return_value.chat.create.call_count == 1 else input_before
            stimulus = {'text': '入力95→98', 'evidence': [
                {'citation_id': first_input_id}, {'citation_id': input_after},
            ]}
            output = {'text': '出力95→90', 'evidence': [
                {'citation_id': output_before}, {'citation_id': output_after},
            ]}
            finding = SelectedFinding(
                title='目標温度の不一致', category='product', audiences=['product'], priority='high',
                priority_reason='要求動作を満たさない', resolution='needs_confirmation', confidence=0.8,
                facts=[output], requirements=[{'citation_id': requirement['citation_id']}],
                reproduction=[], expected='98度', actual='90度', hypotheses=[],
                missing_information=[], recommendations=[], retest=[],
                application_behavior=SelectedApplicationBehavior(
                    verdict='likely_defect', rationale='入力は98度に変化したが出力は90度だった',
                    environment_check='テスト側の取得経路は追加確認が必要',
                    observed_inputs=[stimulus], observed_outputs=[output],
                    test_side_facts=[{'text': 'ケースの設定上の期待値は98', 'evidence': [{'citation_id': expected_id}]}],
                ),
            )
            return SimpleNamespace(content=SelectedAnalysis(summary='Checked', findings=[finding], unverified=[]))

        with report_client() as client:
            client.return_value.chat.create.side_effect = respond
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
            self.assertEqual(2, client.return_value.chat.create.call_count)
        behavior = self._json(report_id)['analysis']['findings'][0]['application_behavior']
        self.assertEqual('likely_defect', behavior['verdict'])
        self.assertEqual('入力95→98', behavior['observed_inputs'][0]['text'])
        reference = behavior['observed_outputs'][0]['evidence'][-1]
        self.assertEqual('/0/result/scenarios/0/steps/1/assertions/1', reference['pointer'])
        self.assertEqual(90, json.loads(reference['quote'])['actual'])
        self.assertEqual('/0/payload/expected', behavior['test_side_facts'][0]['evidence'][0]['pointer'])
        markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown').text
        for expected in ['アプリケーション側の不具合の可能性が高い', '入力95→98', '出力95→90', 'テスト側の取得経路']:
            self.assertIn(expected, markdown)

    def test_invalid_references_fail_explicitly(self):
        for mutation in ['id', 'pointer', 'quote', 'requirement_kind']:
            with self.subTest(mutation=mutation):
                def analyze(snapshot):
                    finding = self._finding(snapshot)
                    reference = finding.facts[0].evidence[0]
                    if mutation == 'id':
                        reference.evidence_id = 'invented'
                    elif mutation == 'pointer':
                        reference.pointer = '/9999'
                    elif mutation == 'quote':
                        reference.quote = 'invented'
                    else:
                        finding.requirements = [reference]
                    return FeedbackAnalysis(summary='不正参照', findings=[finding], unverified=[])
                self.reports.analyze = analyze
                report_id = self._start()
                state = self._wait(report_id)
                self.assertEqual('failed', state['status'])
                self.assertTrue(state['error'])
                self.assertEqual(409, self.client.get(f'{self.base}/{report_id}/download?format=json').status_code)

    def test_unknown_selection_ids_never_publish_a_partial_report(self):
        self.reports.analyze = None
        before = self.repository.get('job-1')
        finding = SelectedFinding(
            title='Invalid', category='unknown', audiences=['product'], priority='low', priority_reason='Check',
            resolution='needs_confirmation', confidence=0,
            facts=[{'text': 'Invalid', 'evidence': [{'citation_id': 'not-in-input'}]}], requirements=[],
            reproduction=[], expected='Unknown', actual='Unknown', hypotheses=[], missing_information=[],
            recommendations=[], retest=[], application_behavior=inconclusive_behavior(),
        )
        response = SelectedAnalysis(summary='Invalid', findings=[finding], unverified=[])
        with report_client() as client:
            client.return_value.chat.create.return_value = SimpleNamespace(content=response)
            report_id = self._start()
            state = self._wait(report_id)
            self.assertEqual('failed', state['status'])
            self.assertEqual(2, client.return_value.chat.create.call_count)
        self.assertIn('引用候補ID', state['error'])
        for format in ['json', 'markdown']:
            self.assertEqual(409, self.client.get(f'{self.base}/{report_id}/download?format={format}').status_code)
        self.assertEqual(before, self.repository.get('job-1'))

    def test_previous_prompt_versions_remain_readable(self):
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        data = self._json(report_id)
        for version in ['1', '2', '3', '4']:
            with self.subTest(version=version):
                report = FeedbackReport.model_validate({**data, 'prompt_version': version})
                self.assertEqual(version, report.prompt_version)
                self.assertEqual(data['snapshot']['verification_id'], report.snapshot.verification_id)

    def test_default_analyzer_recovers_requirement_reference_before_download(self):
        self.reports.analyze = None
        before = self.repository.get('job-1')

        def respond(prompt, response_format):
            path = next((self.job / 'feedback-reports').glob('*/snapshot.json'))
            finding = self._finding(ReportSnapshot.model_validate_json(path.read_text(encoding='utf-8')))
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            records = [*payload['context'], *payload['records']]
            execution = next(item for item in records if item['kind'] == 'execution')
            fact_id = execution['value']['actual']['citation_id']
            requirement = next(item for item in records if item['kind'] == 'requirement_spec')
            requirement_id = requirement['value']['citation_id']
            data = finding.model_dump()
            data['application_behavior'] = inconclusive_behavior().model_dump()
            data['facts'][0]['evidence'] = [{'citation_id': fact_id}]
            data['requirements'] = [{'citation_id': requirement_id}]
            if client.return_value.chat.create.call_count == 1:
                data['requirements'] = [{'citation_id': fact_id}]
            selected = SelectedFinding.model_validate(data)
            return SimpleNamespace(content=SelectedAnalysis(summary='Checked', findings=[selected], unverified=[]))

        with report_client() as client:
            client.return_value.chat.create.side_effect = respond
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
            self.assertEqual(2, client.return_value.chat.create.call_count)
        report = self._json(report_id)
        self.assertIn('98 degrees', report['analysis']['findings'][0]['requirements'][0]['quote'])
        self.assertEqual(200, self.client.get(f'{self.base}/{report_id}/download?format=markdown').status_code)
        self.assertEqual(before, self.repository.get('job-1'))

    def test_projected_decision_selection_uses_original_reason_without_retry(self):
        self.reports.analyze = None
        before = self.repository.get('job-1')
        (self.job / 'agent-decisions.json').write_text(json.dumps([
            {'continue_verification': True, 'reason': 'first', 'testcases': [{'name': 'temperature'}], 'round': 1},
            {'continue_verification': False, 'reason': 'second', 'testcases': [], 'round': 2},
        ]), encoding='utf-8')
        (self.job / 'execution-log-round-1.json').write_text(json.dumps([{
            'testcases': [{'name': 'temperature'}],
            'result': {'scenarios': [{'name': 'temperature', 'status': 'failed', 'actual': 90}]},
        }]), encoding='utf-8')

        def respond(prompt, response_format):
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            record = next(item for item in payload['records'] if item['kind'] == 'decisions')
            identifier = record['value'][1]['reason']['citation_id']
            finding = SelectedFinding(
                title='Decision', category='unknown', audiences=['product'], priority='low', priority_reason='Check',
                resolution='needs_confirmation', confidence=0,
                facts=[{'text': 'Recorded reason', 'evidence': [{'citation_id': identifier}]}], requirements=[],
                reproduction=[], expected='Unknown', actual='Recorded', hypotheses=[], missing_information=[],
                recommendations=[], retest=[], application_behavior=inconclusive_behavior(),
            )
            return SimpleNamespace(content=SelectedAnalysis(summary='Decision', findings=[finding], unverified=[]))

        with report_client() as client:
            client.return_value.chat.create.side_effect = respond
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
            self.assertEqual(1, client.return_value.chat.create.call_count)
        report = self._json(report_id)
        reference = report['analysis']['findings'][0]['facts'][0]['evidence'][0]
        self.assertEqual('/1/reason', reference['pointer'])
        self.assertEqual('second', reference['quote'])
        markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown')
        self.assertEqual(200, markdown.status_code)
        self.assertIn('second', markdown.text)
        self.assertEqual(before, self.repository.get('job-1'))

    def test_error_before_artifacts_has_no_fabricated_counts(self):
        self.repository.update('job-1', status='error', result_json=None, artifacts_json=None, cycle_number=2,
                               error='MCP connection failed', error_details_json={'code': 'MCP_FAILED'})
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        snapshot = self._json(report_id)['snapshot']
        self.assertIsNone(snapshot['counts'])
        self.assertIsNone(snapshot['execution_verdict'])
        self.assertEqual(2, snapshot['cycle_number'])
        self.assertTrue(any('取得できません' in limitation for limitation in snapshot['limitations']))
        metadata = json.loads(snapshot['evidence'][0]['content'])
        self.assertEqual('MCP_FAILED', metadata['error_details']['code'])
        self.assertTrue(any(item['cycle_number'] == 1 for item in snapshot['evidence'] if item['kind'] == 'execution'))

    def test_partial_generation_files_are_collected_without_artifacts_api(self):
        progress = self.job / 'testcases-generation-progress.json'
        progress.write_text('{"completed":1,"failed":1}', encoding='utf-8')
        validation = self.job / 'testcase-validation-attempt-1.json'
        validation.write_text('{"valid":false,"errors":["invalid input"]}', encoding='utf-8')
        self.repository.update('job-1', status='error', artifacts_json=None, result_json=None)
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        kinds = {item['kind'] for item in self._json(report_id)['snapshot']['evidence']}
        self.assertTrue({'generation_progress', 'validation', 'requirement_spec'} <= kinds)

    def test_snapshots_do_not_read_live_requirements_or_change_after_capture(self):
        entered, release = threading.Event(), threading.Event()

        def analyze(_snapshot):
            entered.set()
            release.wait(5)
            return FeedbackAnalysis(summary='固定済み証拠', findings=[], unverified=[])
        self.reports.analyze = analyze
        report_id = self._start()
        self.assertTrue(entered.wait(2))
        self.requirement.write_text('modified after capture', encoding='utf-8')
        self.repository.update('job-1', status='completed_ok')
        release.set()
        self.assertEqual('completed', self._wait(report_id)['status'])
        snapshot = self._json(report_id)['snapshot']
        requirement = next(item for item in snapshot['evidence'] if item['kind'] == 'requirement_spec')
        self.assertIn('98 degrees', requirement['content'])
        self.assertEqual('completed', snapshot['source_status'])
        self.assertTrue(self.client.get(self.base).json()[0]['stale'])

    def test_concurrent_generation_is_rejected_and_previous_versions_remain(self):
        release = threading.Event()
        self.reports.analyze = lambda _: (
            release.wait(5), FeedbackAnalysis(summary='ok', findings=[], unverified=[]),
        )[1]
        first_id = self._start()
        self.assertEqual(409, self.client.post(self.base).status_code)
        self.assertEqual(409, self.client.get(f'{self.base}/{first_id}/download?format=markdown').status_code)
        release.set()
        self.assertEqual('completed', self._wait(first_id)['status'])
        second_id = self._start()
        self.assertEqual('completed', self._wait(second_id)['status'])
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(2, len(self.client.get(self.base).json()))
        self.assertEqual(first_id, self._json(first_id)['report_id'])

    def test_ai_failure_is_explicit_and_does_not_destroy_old_reports(self):
        first_id = self._start()
        self._wait(first_id)
        self.reports.analyze = Mock(side_effect=RuntimeError('AI unavailable'))
        second_id = self._start()
        self.assertEqual('failed', self._wait(second_id)['status'])
        self.assertIn('AI unavailable', self.client.get(f'{self.base}/{second_id}').json()['error'])
        self.assertEqual(first_id, self._json(first_id)['report_id'])
        self.assertEqual('completed', self.repository.get('job-1')['status'])

    def test_hash_mismatch_and_unreadable_json_are_not_usable_evidence(self):
        self._manifest(self.requirement, '0' * 64)
        (self.job / 'testcase-validation-attempt-1.json').write_text('{broken', encoding='utf-8')
        report_id = self._start()
        self._wait(report_id)
        evidence = self._json(report_id)['snapshot']['evidence']
        for kind in ['requirement_spec', 'validation']:
            item = next(item for item in evidence if item['kind'] == kind)
            self.assertEqual('unavailable', item['format'])
            self.assertEqual('', item['content'])
            self.assertTrue(item['problem'])

    def test_files_outside_verification_are_not_read(self):
        outside = self.root / 'private.md'
        outside.write_text('do not read', encoding='utf-8')
        self._manifest(outside)
        report_id = self._start()
        self._wait(report_id)
        evidence = next(item for item in self._json(report_id)['snapshot']['evidence']
                        if item['kind'] == 'requirement_spec')
        self.assertEqual('unavailable', evidence['format'])
        self.assertIsNone(evidence['sha256'])

    def test_pdf_extracts_page_text_without_ai_transcription(self):
        pdf = self.job / 'inputs' / 'requirements.pdf'
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica'),
        })
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)}),
        })
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 10 100 Td (Temperature shall be 98 degrees.) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        writer.write(pdf)
        self._manifest(pdf)
        report_id = self._start()
        self._wait(report_id)
        evidence = next(item for item in self._json(report_id)['snapshot']['evidence']
                        if item['kind'] == 'requirement_spec')
        self.assertIn('98 degrees', json.loads(evidence['content'])['pages'][0]['text'])

    def test_japanese_cid_pdf_without_unicode_map_preserves_page_and_quote(self):
        pdf = self.job / 'inputs' / 'cid-requirements.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        page = writer.add_blank_page(width=200, height=200)
        descendant = DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/CIDFontType2'),
            NameObject('/BaseFont'): NameObject('/MS-Mincho'),
            NameObject('/CIDSystemInfo'): DictionaryObject({
                NameObject('/Registry'): TextStringObject('Adobe'),
                NameObject('/Ordering'): TextStringObject('Japan1'),
                NameObject('/Supplement'): NumberObject(4),
            }),
        })
        font = DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type0'),
            NameObject('/BaseFont'): NameObject('/MS-Mincho'), NameObject('/Encoding'): NameObject('/Identity-H'),
            NameObject('/DescendantFonts'): ArrayObject([writer._add_object(descendant)]),
        })
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)}),
        })
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 10 100 Td <03A403E5029407550B8C> Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        writer.write(pdf)
        self._manifest(pdf)

        def analyze(snapshot):
            finding = self._finding(snapshot)
            finding.requirements[0].pointer = '/pages/1/text'
            finding.requirements[0].quote = 'エラー検知'
            return FeedbackAnalysis(summary='CID PDF', findings=[finding], unverified=[])

        self.reports.analyze = analyze
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        report = self._json(report_id)
        evidence = next(item for item in report['snapshot']['evidence'] if item['kind'] == 'requirement_spec')
        pages = json.loads(evidence['content'])['pages']
        self.assertEqual([1, 2], [page['page'] for page in pages])
        self.assertEqual('', pages[0]['text'])
        self.assertIn('エラー検知', pages[1]['text'])
        self.assertEqual('エラー検知', report['analysis']['findings'][0]['requirements'][0]['quote'])
        markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown')
        self.assertEqual(200, markdown.status_code)
        self.assertIn('エラー検知', markdown.text)

    def test_invalid_pdf_is_excluded_with_an_explicit_limitation(self):
        pdf = self.job / 'inputs' / 'invalid.pdf'
        pdf.write_bytes(b'%PDF-1.7\ninvalid content\n')
        self._manifest(pdf)
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        report = self._json(report_id)
        evidence = next(item for item in report['snapshot']['evidence'] if item['kind'] == 'requirement_spec')
        self.assertEqual('unavailable', evidence['format'])
        self.assertTrue(evidence['problem'])
        self.assertTrue(any(evidence['evidence_id'] in message for message in report['snapshot']['limitations']))

    def test_approval_is_independent_of_execution_verdict(self):
        self.repository.update('job-1', status='completed_ok', result_json={
            'verdict': 'Fail', 'counts': {'failed': 1},
            'approval': {'action': 'complete_ok', 'reason': 'known limitation', 'final_verdict': 'Pass'},
        })
        report_id = self._start()
        self._wait(report_id)
        snapshot = self._json(report_id)['snapshot']
        self.assertEqual('Fail', snapshot['execution_verdict'])
        self.assertEqual('Pass', snapshot['approval']['final_verdict'])
        self.assertEqual('known limitation', snapshot['approval']['reason'])

    def test_report_generation_preserves_approved_result_metadata(self):
        result = json.loads(self.repository.get('job-1')['result_json'])
        result['report_path'] = str(self.job / 'report.json')
        for action, status, reason in [
            ('complete_ng', 'completed_ng', None),
            ('complete_ok', 'completed_ok', 'known limitation'),
        ]:
            with self.subTest(action=action):
                self.repository.update('job-1', status='awaiting_result_approval', result_json=result)
                response = self.client.post(
                    '/verifications/job-1/result-approval', json={'action': action, 'reason': reason},
                )
                self.assertEqual(202, response.status_code, response.text)
                before = self.repository.get('job-1')
                self.assertEqual(status, before['status'])
                approval = json.loads(before['result_json'])['approval']
                self.assertIsInstance(approval['id'], int)
                report_id = self._start()
                state = self._wait(report_id)
                self.assertEqual('completed', state['status'], state['error'])
                snapshot = self._json(report_id)['snapshot']
                self.assertEqual(approval, snapshot['approval'])
                self.assertIsInstance(snapshot['approval']['id'], int)
                self.assertEqual('Fail', snapshot['execution_verdict'])
                self.assertEqual(result['counts'], snapshot['counts'])
                markdown = self.client.get(f'{self.base}/{report_id}/download?format=markdown')
                self.assertEqual(200, markdown.status_code)
                self.assertIn(f'"id": {approval["id"]}', markdown.text)
                self.assertEqual(before, self.repository.get('job-1'))

    def test_state_change_during_capture_is_a_failed_report(self):
        from src.api.feedback_evidence import EvidenceCollector
        collect = EvidenceCollector.collect

        def changing_collect(collector, row):
            snapshot = collect(collector, row)
            self.repository.update('job-1', status='completed_ok')
            return snapshot
        with patch.object(EvidenceCollector, 'collect', changing_collect):
            report_id = self._start()
        state = self._wait(report_id)
        self.assertEqual('failed', state['status'])
        self.assertIn('更新されました', state['error'])

    def test_recovery_marks_interrupted_generation_failed(self):
        state = self.reports.store.create(self.repository.get('job-1'))
        recovered = FeedbackRepository(self.repository.database_path).get('job-1', state.report_id)
        self.assertEqual('failed', recovered.status)
        self.assertIn('再起動', recovered.error)

    def test_not_found_invalid_formats_and_active_verification(self):
        self.assertEqual(404, self.client.get('/verifications/missing/feedback-reports').status_code)
        self.assertEqual(404, self.client.get(f'{self.base}/missing').status_code)
        self.assertEqual(422, self.client.get(f'{self.base}/missing/download?format=pdf').status_code)
        self.repository.update('job-1', status='executing_tests')
        self.assertEqual(409, self.client.post(self.base).status_code)

    def test_missing_download_file_is_an_explicit_error(self):
        report_id = self._start()
        self._wait(report_id)
        (self.job / 'feedback-reports' / report_id / 'feedback-report.md').unlink()
        self.assertEqual(404, self.client.get(f'{self.base}/{report_id}/download?format=markdown').status_code)

    def test_default_analyzer_uses_structured_response_and_fixed_requirements(self):
        response = {'summary': '全件成功を保証しない', 'findings': [], 'unverified': ['追加確認が必要']}
        self.reports.analyze = analyze_snapshot
        with report_client() as client:
            client.return_value.chat.create.return_value.content = response
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
            args, kwargs = client.return_value.chat.create.call_args
        self.assertIn('98 degrees', args[0])
        self.assertIs(SelectedAnalysis, kwargs['response_format'])
        analysis = self._json(report_id)['analysis']
        self.assertEqual(response['summary'], analysis['summary'])
        self.assertEqual(response['findings'], analysis['findings'])
        self.assertIn('追加確認が必要', analysis['unverified'])

    def test_all_passed_report_keeps_evidence_without_calling_ai(self):
        log = self.job / 'execution-log-round-1.json'
        log.write_text('[{"testcase_id":"case-1","status":"passed","actual":98}]', encoding='utf-8')
        self.repository.update('job-1', result_json={'verdict': 'Pass', 'counts': {'passed': 1}})
        with closing(sqlite3.connect(self.repository.database_path)) as connection, connection:
            connection.execute("UPDATE execution_rounds SET verdict = 'Pass', counts_json = ?", ('{"passed":1}',))
        self.reports.analyze = None
        with report_client() as client:
            report_id = self._start()
            self.assertEqual('completed', self._wait(report_id)['status'])
            client.return_value.chat.create.assert_not_called()
        report = self._json(report_id)
        self.assertEqual([], report['analysis']['findings'])
        self.assertIn('AIによる個別分析は実施していません', report['analysis']['summary'])
        self.assertTrue(any(item['kind'] == 'execution' and '"actual":98' in item['content']
                            for item in report['snapshot']['evidence']))

    def test_rate_limit_wait_is_persisted_and_report_recovers(self):
        entered, release = threading.Event(), threading.Event()
        response = httpx.Response(429, headers={'retry-after': '1'},
                                  request=httpx.Request('POST', 'https://example.invalid'))
        error = RateLimitError('token limit', response=response, body={})
        self.reports.analyze = None
        analysis = FeedbackAnalysis(summary='recovered', findings=[], unverified=[])

        def wait(_seconds):
            entered.set()
            release.wait(5)

        with report_client() as client, patch('src.api.feedback_reports.time.sleep', wait):
            client.return_value.chat.create.side_effect = [error, SimpleNamespace(content=analysis.model_dump())]
            report_id = self._start()
            self.assertTrue(entered.wait(3))
            state = self.client.get(f'{self.base}/{report_id}').json()
            self.assertEqual('generating', state['status'])
            self.assertIn('待機して再試行', state['progress_message'])
            release.set()
            self.assertEqual('completed', self._wait(report_id)['status'])
        self.assertEqual('completed', self.repository.get('job-1')['status'])
        self.assertEqual('recovered', self._json(report_id)['analysis']['summary'])

    def test_existing_report_database_migrates_progress_column(self):
        with closing(sqlite3.connect(self.repository.database_path)) as connection:
            connection.execute('ALTER TABLE feedback_reports DROP COLUMN progress_message')
            connection.commit()
        store = FeedbackRepository(self.repository.database_path)
        state = store.create(self.repository.get('job-1'))
        store.progress(state.report_id, '分割1/2を分析しています')
        self.assertEqual('分割1/2を分析しています', store.get('job-1', state.report_id).progress_message)
        store.finish(state.report_id)
        self.assertEqual('completed', store.get('job-1', state.report_id).status)

    def test_empty_pdf_and_missing_requirements_are_explicit_limitations(self):
        pdf = self.job / 'inputs' / 'image.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(pdf)
        self._manifest(pdf)
        report_id = self._start()
        self._wait(report_id)
        snapshot = self._json(report_id)['snapshot']
        self.assertTrue(any('OCR' in limitation for limitation in snapshot['limitations']))
        item = next(item for item in snapshot['evidence'] if item['kind'] == 'requirement_spec')
        self.assertEqual('unavailable', item['format'])

    def test_repair_history_preserves_original_and_revised_testcases(self):
        cases = self.job / 'testcases-revision-2.json'
        cases.write_text('[{"testcase_id":"case-1","payload":{"expected":90}}]', encoding='utf-8')
        self.repository.create_testcase_revision('job-1', cases, 'ai_repair', 1)
        log = self.job / 'execution-log-round-2.json'
        log.write_text('[{"testcase_id":"case-1","status":"passed","actual":90}]', encoding='utf-8')
        self.repository.create_execution_round('job-1', 2, 2, None, 'Pass', {'passed': 1}, log)
        self.repository.update('job-1', result_json={'verdict': 'Pass', 'counts': {'passed': 1}},
                               artifacts_json={'testcases_path': str(cases), 'execution_log_path': str(log)})
        report_id = self._start()
        self._wait(report_id)
        evidence = self._json(report_id)['snapshot']['evidence']
        cases = [json.loads(item['content'])[0]['payload']['expected'] for item in evidence
                 if item['kind'] == 'testcases' and item['format'] == 'json']
        self.assertEqual([98, 90], cases)
        rounds = json.loads(next(item['content'] for item in evidence if item['kind'] == 'rounds'))
        self.assertEqual([1, 2], [item['testcase_revision'] for item in rounds])

    def test_report_id_cannot_be_used_for_another_verification(self):
        report_id = self._start()
        self._wait(report_id)
        request = VerificationCreate.model_validate_json(self.repository.get('job-1')['request_json'])
        request.idempotency_key = 'another'
        self.repository.create('job-2', request)
        self.assertEqual(404, self.client.get(f'/verifications/job-2/feedback-reports/{report_id}').status_code)

    def test_requirements_from_different_cycles_remain_distinguishable(self):
        cycle = self.job / 'cycle-2'
        cycle.mkdir()
        requirement = cycle / 'new.md'
        requirement.write_text('The revised target is 90 degrees.', encoding='utf-8')
        (cycle / 'source-manifest.json').write_text(json.dumps([{
            'role': 'requirement_spec', 'snapshot_path': str(requirement), 'source_path': 'new.md',
            'sha256': hashlib.sha256(requirement.read_bytes()).hexdigest(),
        }]), encoding='utf-8')
        self.repository.update('job-1', cycle_number=2, status='error', artifacts_json=None, result_json=None)
        report_id = self._start()
        self.assertEqual('completed', self._wait(report_id)['status'])
        requirements = {item['cycle_number']: item['content'] for item in
                        self._json(report_id)['snapshot']['evidence'] if item['kind'] == 'requirement_spec'}
        self.assertIn('98 degrees', requirements[1])
        self.assertIn('90 degrees', requirements[2])
