import json
import os
import threading
import time
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from jsonpointer import resolve_pointer
from openai import RateLimitError

from src.api.feedback_input import build_analysis_plan, request_tokens
from src.api.feedback_models import (
    ApplicationBehavior, Evidence, EvidenceReference, FeedbackAnalysis, FeedbackFinding, ReportSnapshot,
    SelectedAnalysis,
)
from src.api.feedback_reports import (
    _PROMPT, _analyze_batch, _merge_analyses, _reference_retry_prompt, _resolve_analysis, _retry_delay,
    _validate_catalogs, analyze_snapshot, validate_references,
)


def evidence(identifier, kind, value, cycle=1):
    return Evidence(
        evidence_id=identifier, kind=kind, label=identifier, cycle_number=cycle,
        format='json', content=json.dumps(value, ensure_ascii=False),
    )


def snapshot(entries):
    return ReportSnapshot(
        verification_id='synthetic', captured_at=datetime.now(UTC), source_updated_at='2026-11-13T00:00:00Z',
        source_status='completed_ng', cycle_number=1, product={'version': 'test'}, test_environment_id='test',
        source_set_id=None, execution_verdict='Fail', counts={'failed': 1}, approval=None,
        evidence=entries, limitations=[],
    )


def rate_error(headers=None):
    response = httpx.Response(429, headers=headers or {}, request=httpx.Request('POST', 'https://example.invalid'))
    return RateLimitError('token limit', response=response, body={'code': 'rate_limit_exceeded'})


def selected_analysis(analysis, fact_id, requirement_id=None):
    data = analysis.model_dump()
    for finding in data['findings']:
        for fact in finding['facts']:
            fact['evidence'] = [{'citation_id': fact_id}]
        finding['requirements'] = [{'citation_id': requirement_id}] if requirement_id else []
        finding['application_behavior'] = {
            'verdict': 'inconclusive', 'rationale': '境界の実測値なし', 'environment_check': '未確認',
            'observed_inputs': [], 'observed_outputs': [], 'test_side_facts': [],
        }
    return SelectedAnalysis.model_validate(data)


def citation_id(citations, evidence_id, pointer):
    return next(identifier for identifier, ref in citations.items()
                if ref.evidence_id == evidence_id and ref.pointer == pointer)


def report_client():
    return patch('src.api.feedback_reports.Client', return_value=Mock(context_window=24000, max_output_tokens=8000))


def unannotate(value):
    if isinstance(value, dict) and isinstance(value.get('citation_id'), str):
        return value['value']
    if isinstance(value, dict) and set(value) == {'text_chunks'} and isinstance(value['text_chunks'], list):
        return ''.join(unannotate(chunk) for chunk in value['text_chunks'])
    if isinstance(value, dict):
        return {key: unannotate(child) for key, child in value.items()}
    if isinstance(value, list):
        return [unannotate(child) for child in value]
    return value


class FeedbackInputTest(unittest.TestCase):
    def test_analysis_budget_defaults_to_deployment_and_can_be_lowered(self):
        source = snapshot([evidence('E0001', 'validation', {'message': '温度の確認' * 4000})])
        for override, limit in [(None, 40000), ('8000', 8000), ('50000', 40000)]:
            with self.subTest(override=override), patch.dict(os.environ):
                os.environ.pop('CO_TEST_REPORT_MAX_INPUT_TOKENS', None)
                if override is not None:
                    os.environ['CO_TEST_REPORT_MAX_INPUT_TOKENS'] = override
                with report_client() as client:
                    client.return_value.context_window = 48000
                    call = client.return_value.chat.create
                    call.return_value = SimpleNamespace(content=SelectedAnalysis(summary='ok', findings=[], unverified=[]))
                    with patch('src.api.feedback_reports.build_analysis_plan', wraps=build_analysis_plan) as build:
                        analyze_snapshot(source)
                    self.assertEqual(limit - 1024, build.call_args.args[2])
                    self.assertTrue(all(request_tokens(item.args[0]) <= limit - 1024 for item in call.call_args_list))
                    if override is None:
                        self.assertEqual(1, call.call_count)
                        self.assertGreater(request_tokens(call.call_args.args[0]), 16000)
                    elif override == '8000':
                        self.assertGreater(call.call_count, 1)

    def test_invalid_deployment_budget_fails_before_sending_requests(self):
        with report_client() as client:
            client.return_value.max_output_tokens = client.return_value.context_window
            with self.assertRaisesRegex(ValueError, 'context_window.*max_output_tokens'):
                analyze_snapshot(snapshot([]))
            client.return_value.chat.create.assert_not_called()

    def test_small_input_uses_one_bounded_request_without_mutating_evidence(self):
        source = snapshot([evidence('E0001', 'requirement_spec', {'text': 'The temperature shall be 98.'})])
        before = source.model_dump_json()
        plan = build_analysis_plan(source, _PROMPT, 8000)
        self.assertEqual(1, len(plan.prompts))
        self.assertLessEqual(request_tokens(plan.prompts[0]), 8000)
        self.assertIn('98', plan.prompts[0])
        self.assertEqual(before, source.model_dump_json())

    def test_large_nested_text_is_complete_and_uses_original_escaped_pointer(self):
        text = '温度98度を確認する。😀<|endoftext|>' * 1500
        source = snapshot([evidence('E0001', 'validation', {'a/b': {'~text': text}})])
        plan = build_analysis_plan(source, _PROMPT, 6000)
        self.assertGreater(len(plan.prompts), 1)
        fragments = []
        for prompt in plan.prompts:
            self.assertLessEqual(request_tokens(prompt), 6000)
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            for item in payload['records']:
                self.assertEqual('/a~1b/~0text', item['pointer'])
                original = resolve_pointer(json.loads(source.evidence[0].content), item['pointer'])
                self.assertIn(unannotate(item['value']), original)
                fragments.append(unannotate(item['value']))
        self.assertEqual(text, ''.join(fragments))

    def test_all_execution_inputs_results_and_rounds_remain_traceable(self):
        cases = [{'testcase_id': f'case-{index}', 'name': f'case {index}', 'steps': ['action'] * 200}
                 for index in range(12)]
        logs = [{'round': round_number, 'testcases': cases, 'result': {'scenarios': [
            {'name': item['name'], 'status': 'failed' if round_number == 1 else 'passed'} for item in cases
        ]}} for round_number in [1, 2]]
        source = snapshot([evidence('E0001', 'execution', logs)])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        pointers = set()
        for prompt in plan.prompts:
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            for item in payload['records']:
                original = resolve_pointer(logs, item['pointer'])
                if item['group']:
                    self.assertEqual(original, unannotate(item['value']))
        pointers.update(ref.pointer for catalog in plan.citations for ref in catalog.values())
        for round_index in range(2):
            for case_index in range(12):
                self.assertIn(f'/{round_index}/testcases/{case_index}/testcase_id', pointers)
                self.assertTrue(any(
                    pointer == f'/{round_index}/testcases/{case_index}/steps' or
                    pointer.startswith(f'/{round_index}/testcases/{case_index}/steps/')
                    for pointer in pointers
                ))
                self.assertIn(f'/{round_index}/result/scenarios/{case_index}/status', pointers)

    def test_many_ok_cases_do_not_expand_analysis_and_ng_recovery_is_retained(self):
        healthy = [{'testcase_id': f'ok-{i}', 'scenario_id': 'unrelated', 'name': f'ok-only-{i}',
                    'steps': ['OK-only detail' * 100]} for i in range(60)]
        failed = {'testcase_id': 'bad', 'name': 'bad case', 'scenario_id': 'related'}
        timed_out = {'testcase_id': 'timeout', 'name': 'timeout case'}
        entries = [
            evidence('E1', 'execution', [{'round': 1, 'testcases': [*healthy, failed, timed_out],
                                         'result': {'scenarios': [
                                             *[{'name': item['name'], 'status': 'passed'} for item in healthy],
                                             {'name': 'bad case', 'status': 'failed'},
                                             {'name': 'timeout case', 'status': 'timeout'},
                                         ]}}]),
            evidence('E2', 'execution', [{'round': 2, 'testcases': [failed, healthy[0]], 'result': {'scenarios': [
                {'name': 'bad case', 'status': 'passed', 'actual': 'recovered'},
                {'name': healthy[0]['name'], 'status': 'passed'},
            ]}}]),
            evidence('E3', 'testcases', [*healthy, {**failed, 'description': 'related archived definition'}]),
            evidence('E4', 'scenarios', {'items': [
                {'scenario_id': 'unrelated', 'summary': 'unrelated scenario'},
                {'scenario_id': 'related', 'summary': 'related scenario'},
            ]}),
            evidence('E5', 'requirements', {'text': 'source requirement'}),
        ]
        source = snapshot(entries)
        original = source.model_dump_json()
        plan = build_analysis_plan(source, _PROMPT, 8000)
        self.assertEqual(1, len(plan.prompts))
        prompt = plan.prompts[0]
        self.assertNotIn('ok-only-', prompt)
        self.assertNotIn('OK-only detail', prompt)
        self.assertNotIn('unrelated scenario', prompt)
        for expected in ('bad case', 'timeout case', 'related archived definition', 'related scenario',
                         'recovered', 'source requirement'):
            self.assertIn(expected, prompt)
        citation_id(plan.citations[0], 'E1', f'/0/testcases/{len(healthy)}/name')
        self.assertEqual(original, source.model_dump_json())
        _validate_catalogs(source, plan.citations)

    def test_invalid_validation_keeps_case_input_and_received_values(self):
        entries = [
            evidence('E0001', 'validation', {'valid': False, 'testcases': ['unrelated body', 'invalid body'],
                                            'errors': [{'field': '$/cases/1/value', 'received': 'bad'}]}),
            evidence('E0002', 'execution', [{'testcases': [{'name': 'case'}], 'result': {}}]),
        ]
        plan = build_analysis_plan(snapshot(entries), _PROMPT, 16000)
        payload = json.loads(plan.prompts[0].split('# 固定記録の抜粋\n', 1)[1])
        value = unannotate(next(item['value'] for item in payload['records'] if item['evidence_id'] == 'E0001'))
        self.assertNotIn('testcases', value)
        self.assertEqual('bad', value['errors'][0]['received'])
        self.assertNotIn('unrelated body', plan.prompts[0])
        self.assertIn('invalid body', plan.prompts[0])
        citation_id(plan.citations[0], 'E0001', '/testcases/1')

    def test_nested_failed_assertion_prevents_skipping_an_otherwise_passed_run(self):
        source = snapshot([evidence('E1', 'execution', [
            {'name': 'failed assertion case', 'status': 'passed', 'steps': [
                {'status': 'passed', 'assertions': [{'passed': False, 'actual': 'unexpected'}]},
            ]},
        ])])
        source.execution_verdict = 'Pass'
        plan = build_analysis_plan(source, _PROMPT, 8000)
        self.assertIn('unexpected', plan.prompts[0])

    def test_failed_round_summary_is_kept_when_the_failed_case_log_is_unavailable(self):
        source = snapshot([
            evidence('E1', 'rounds', [{'round_number': 1, 'verdict': 'Fail'}, {'round_number': 2, 'verdict': 'Pass'}]),
            evidence('E2', 'execution', [{'name': 'OK-only detail', 'status': 'passed'}]),
        ])
        source.execution_verdict = 'Pass'
        plan = build_analysis_plan(source, _PROMPT, 8000)
        citation_id(plan.citations[0], 'E1', '/0')
        self.assertNotIn('OK-only detail', plan.prompts[0])

    def test_nonstandard_execution_response_is_not_silently_dropped(self):
        value = [{'result': {'scenarios': {'unexpected': 'shape'}}}]
        plan = build_analysis_plan(snapshot([evidence('E0001', 'execution', value)]), _PROMPT, 8000)
        self.assertIn('unexpected', plan.prompts[0])

    def test_too_small_budget_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError, '入力上限が小さすぎ'):
            build_analysis_plan(snapshot([]), _PROMPT, 100)

    def test_same_case_id_from_different_cycles_has_distinct_group(self):
        source = snapshot([
            evidence('E0001', 'execution', [{'testcase_id': 'case-1', 'status': 'failed'}], cycle=1),
            evidence('E0002', 'execution', [{'testcase_id': 'case-1', 'status': 'passed'}], cycle=2),
        ])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        payload = json.loads(plan.prompts[0].split('# 固定記録の抜粋\n', 1)[1])
        self.assertEqual({'cycle:1/case-1', 'cycle:2/case-1'}, {item['group'] for item in payload['records']})

    def test_requirement_eligibility_is_preserved_in_all_split_excerpts(self):
        requirement_kinds = {'requirements', 'requirement_spec', 'product_spec', 'change_spec', 'other'}
        kinds = [*sorted(requirement_kinds), 'execution', 'environment_contract', 'analyses']
        entries = [evidence(f'E{index:04}', kind, {'text': 'shall be 98 ' * 2000 if index == 0 else kind})
                   for index, kind in enumerate(kinds)]
        unavailable = evidence('missing', 'requirement_spec', {})
        unavailable.format = 'unavailable'
        plan = build_analysis_plan(snapshot([*entries, unavailable]), _PROMPT, 6000)
        self.assertGreater(len(plan.prompts), 1)
        seen = set()
        for prompt in plan.prompts:
            payload = json.loads(prompt.split('# 固定記録の抜粋\n', 1)[1])
            for item in [*payload['context'], *payload['records']]:
                seen.add(item['evidence_id'])
                self.assertEqual(item['kind'] in requirement_kinds, item['requirement_eligible'])
        self.assertEqual({entry.evidence_id for entry in entries}, seen)

    def test_all_candidates_resolve_to_exact_original_values_and_escaped_pointers(self):
        source = snapshot([
            evidence('E0001', 'verification', {
                'a/b': {'~key': 'two  words\n次の行', 'flags': [True, None, 1, [], {}]},
                'source_keys': {'citation_id': 'source ID', 'value': 'source value'},
                'source_nested': {'text_chunks': [{'citation_id': 'original', 'value': 'unchanged'}]},
            }),
            evidence('E0018', 'requirement_spec', {'pages': [{'text': '温度98度を確認する。\n' * 400}]}),
            Evidence(evidence_id='T1', kind='other', label='text', format='text', content='original  text\nnext line'),
        ])
        plan = build_analysis_plan(source, _PROMPT, 6000)
        originals = {item.evidence_id: item for item in source.evidence}
        pointers = set()
        for catalog in plan.citations:
            for ref in catalog.values():
                item = originals[ref.evidence_id]
                value = (resolve_pointer(json.loads(item.content), ref.pointer)
                         if item.format == 'json' else item.content)
                quote_source = (value if isinstance(value, str)
                                else json.dumps(value, ensure_ascii=False, separators=(',', ':')))
                self.assertIn(ref.quote, quote_source)
                self.assertTrue(ref.quote.strip())
                self.assertLessEqual(len(ref.quote), 500)
                pointers.add(ref.pointer)
        self.assertIn('/a~1b/~0key', pointers)
        self.assertIn('/pages/0/text', pointers)
        self.assertIn('', pointers)
        self.assertIn('/source_keys/citation_id', pointers)
        self.assertIn('/source_nested/text_chunks/0', pointers)

    def test_candidate_id_collision_fails_explicitly(self):
        source = snapshot([evidence('E0001', 'verification', {'first': 'a', 'second': 'b'})])
        with patch('src.api.feedback_input.hashlib.sha256') as digest:
            digest.return_value.hexdigest.return_value = '0' * 64
            with self.assertRaisesRegex(ValueError, '候補IDが重複'):
                build_analysis_plan(source, _PROMPT, 8000)

    def test_projected_decisions_only_cite_unchanged_original_fields(self):
        source = snapshot([
            evidence('E0010', 'decisions', [
                {'continue_verification': True, 'reason': 'first', 'testcases': [{'name': 'case'}], 'round': 1},
                {'continue_verification': False, 'reason': 'second', 'testcases': [], 'round': 2},
            ]),
            evidence('E0011', 'execution', [{'testcases': [{'name': 'case'}], 'result': {'scenarios': []}}]),
        ])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        originals = {item.evidence_id: json.loads(item.content) for item in source.evidence}
        pointers = set()
        for catalog in plan.citations:
            for ref in catalog.values():
                value = resolve_pointer(originals[ref.evidence_id], ref.pointer)
                expected = value if isinstance(value, str) else json.dumps(
                    value, ensure_ascii=False, separators=(',', ':'),
                )
                self.assertIn(ref.quote, expected)
                if ref.evidence_id == 'E0010':
                    pointers.add(ref.pointer)
        self.assertIn('/1/reason', pointers)
        self.assertNotIn('/1', pointers)

    def test_projected_empty_containers_are_not_confused_with_original_empty_values(self):
        source = snapshot([
            evidence('E0010', 'decisions', [{'testcases': [{'name': 'case'}]}, {'testcases': []}]),
            evidence('E0011', 'execution', [
                {'testcases': [{'name': 'case'}], 'result': {'scenarios': [{'name': 'case', 'status': 'passed'}]}},
                {'testcases': [], 'result': {}},
            ]),
        ])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        _validate_catalogs(source, plan.citations)
        references = [ref for catalog in plan.citations for ref in catalog.values()]
        self.assertFalse(any(ref.evidence_id == 'E0010' for ref in references))
        execution = {ref.pointer for ref in references if ref.evidence_id == 'E0011'}
        self.assertNotIn('/0', execution)
        self.assertNotIn('/0/result', execution)
        self.assertIn('/1/result', execution)
        self.assertTrue(any('E0010' in note for note in plan.notes))

    def test_merge_preserves_all_findings_and_marks_cross_partition_limits(self):
        results = [
            FeedbackAnalysis(summary='first', findings=[], unverified=['unknown']),
            FeedbackAnalysis(summary='second', findings=[], unverified=['unknown']),
        ]
        merged = _merge_analyses(results, ['duplicate inputs omitted'])
        self.assertIn('first', merged.summary)
        self.assertIn('second', merged.summary)
        self.assertEqual(1, merged.unverified.count('unknown'))
        self.assertTrue(any('別分割' in item for item in merged.unverified))

    def test_duplicate_findings_are_merged_without_discarding_distinct_evidence(self):
        finding = FeedbackFinding(
            title='確認待ち', category='unknown', audiences=['product'], priority='low',
            priority_reason='追加確認が必要', resolution='needs_confirmation', confidence=0,
            facts=[{'text': '観測', 'evidence': [{'evidence_id': 'E0001', 'pointer': '/status', 'quote': 'failed'}]}],
            requirements=[], reproduction=[], expected='未確認', actual='failed', hypotheses=[],
            missing_information=['原因'], recommendations=['調査'], retest=[],
        )
        distinct = finding.model_copy(deep=True)
        distinct.facts[0].evidence[0].evidence_id = 'E0002'
        merged = _merge_analyses([
            FeedbackAnalysis(summary='one', findings=[finding], unverified=[]),
            FeedbackAnalysis(summary='two', findings=[finding, distinct], unverified=[]),
        ], [])
        self.assertEqual(2, len(merged.findings))

    def test_invalid_reference_in_later_partition_fails_entire_analysis(self):
        source = snapshot([evidence('E0001', 'validation', {'message': '温度の確認' * 10000})])
        finding = FeedbackFinding(
            title='不正な引用', category='unknown', audiences=['environment'], priority='low',
            priority_reason='確認', resolution='needs_confirmation', confidence=0,
            facts=[{'text': '不正', 'evidence': [{'evidence_id': 'E0001', 'pointer': '/message', 'quote': 'invented'}]}],
            requirements=[], reproduction=[], expected='不明', actual='不明', hypotheses=[],
            missing_information=[], recommendations=[], retest=[],
        )
        invalid = selected_analysis(FeedbackAnalysis(summary='invalid', findings=[finding], unverified=[]), 'invented')
        with report_client() as client:
            client.return_value.chat.create.side_effect = [
                SimpleNamespace(content=FeedbackAnalysis(summary='first', findings=[], unverified=[]).model_dump()),
                SimpleNamespace(content=invalid.model_dump()),
                SimpleNamespace(content=invalid.model_dump()),
            ]
            with self.assertRaisesRegex(ValueError, '引用候補ID'):
                analyze_snapshot(source)
            self.assertEqual(3, client.return_value.chat.create.call_count)


class FeedbackReferenceTest(unittest.TestCase):
    @staticmethod
    def _analysis(quote, pointer='/result/counts'):
        finding = FeedbackFinding(
            title='Counts', category='unknown', audiences=['product'], priority='low', priority_reason='Check',
            resolution='needs_confirmation', confidence=0,
            facts=[{'text': 'Recorded', 'evidence': [{'evidence_id': 'E0001', 'pointer': pointer, 'quote': quote}]}],
            requirements=[], reproduction=[], expected='Unknown', actual='Recorded', hypotheses=[],
            missing_information=[], recommendations=[], retest=[],
        )
        return FeedbackAnalysis(summary='Check', findings=[finding], unverified=[])

    def test_application_verdict_requires_observed_io_from_the_same_case_execution(self):
        source = snapshot([
            evidence('E0001', 'verification', {'result': {'counts': {'failed': 1}}}),
            evidence('E0002', 'execution', [{'actual_input': 98}, {'actual_output': 90}]),
            evidence('E0003', 'requirements', {'text': 'shall be 98'}),
        ])
        analysis = self._analysis('1', '/result/counts/failed')
        finding = analysis.findings[0]
        finding.requirements = [EvidenceReference(evidence_id='E0003', pointer='/text', quote='shall be 98')]
        behavior = ApplicationBehavior(
            verdict='likely_defect', rationale='入力98、出力90', environment_check='未確認',
            observed_inputs=[{'text': '98', 'evidence': [
                {'evidence_id': 'E0002', 'pointer': '/0/actual_input', 'quote': '98'},
            ]}],
            observed_outputs=[{'text': '90', 'evidence': [
                {'evidence_id': 'E0002', 'pointer': '/1/actual_output', 'quote': '90'},
            ]}],
            test_side_facts=[],
        )
        finding.application_behavior = behavior
        with self.assertRaisesRegex(ValueError, '同じケース実行'):
            validate_references(source, analysis)
        behavior.observed_inputs.clear()
        with self.assertRaisesRegex(ValueError, '実測の入力・出力と要求'):
            validate_references(source, analysis)
        behavior.verdict = 'inconclusive'
        validate_references(source, analysis)

    def test_all_candidates_are_validated_before_any_ai_request(self):
        source = snapshot([evidence('E0001', 'verification', {'value': 'original'})])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        next(iter(plan.citations[0].values())).quote = 'invented'
        with patch('src.api.feedback_reports.build_analysis_plan', return_value=plan):
            with report_client() as client:
                with self.assertRaisesRegex(ValueError, '引用が参照位置'):
                    analyze_snapshot(source)
                client.return_value.chat.create.assert_not_called()

    def test_conflicting_candidate_ids_across_batches_are_rejected(self):
        source = snapshot([evidence('E0001', 'verification', {'first': 'a', 'second': 'b'})])
        first = EvidenceReference(evidence_id='E0001', pointer='/first', quote='a')
        second = EvidenceReference(evidence_id='E0001', pointer='/second', quote='b')
        with self.assertRaisesRegex(ValueError, '候補IDが重複'):
            _validate_catalogs(source, [{'same-id': first}, {'same-id': second}])

    def test_approval_selection_restores_actual_nested_path_instead_of_metadata_path(self):
        source = snapshot([evidence('E0001', 'verification', {
            'result': {'approval': {'id': 3, 'final_verdict': 'Fail'}},
        })])
        source.approval = {'id': 3, 'final_verdict': 'Fail'}
        original = source.model_dump_json()
        plan = build_analysis_plan(source, _PROMPT, 16000 - 1024)
        identifier = citation_id(plan.citations[0], 'E0001', '/result/approval/final_verdict')
        analysis = self._analysis('Fail', '/result/approval/final_verdict')
        selection = selected_analysis(analysis, identifier)
        with report_client() as client:
            client.return_value.chat.create.return_value = SimpleNamespace(content=selection)
            resolved = analyze_snapshot(source)
        reference = resolved.findings[0].facts[0].evidence[0]
        self.assertEqual('/result/approval/final_verdict', reference.pointer)
        self.assertEqual('Fail', reference.quote)
        self.assertEqual(original, source.model_dump_json())
        self.assertNotIn('pointer', selection.model_dump_json())
        with self.assertRaises(ValueError):
            SelectedAnalysis.model_validate({
                **selection.model_dump(), 'findings': [{
                    **selection.findings[0].model_dump(),
                    'facts': [{'text': 'invalid', 'evidence': [{
                        'citation_id': identifier, 'pointer': '/approval/final_verdict',
                    }]}],
                }],
            })

    def test_candidate_from_another_partition_is_not_accepted(self):
        source = snapshot([
            evidence('E1', 'requirements', {'text': 'first source ' * 2000}),
            evidence('E2', 'product_spec', {'text': 'second source ' * 2000}),
        ])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        foreign = next(identifier for identifier in plan.citations[0] if identifier not in plan.citations[-1])
        selection = selected_analysis(self._analysis('unused'), foreign)
        with self.assertRaisesRegex(ValueError, 'この分割に存在しない'):
            _resolve_analysis(source, selection, plan.citations[-1])

    def test_pdf_selection_restores_original_line_breaks_and_whitespace(self):
        text = '要求の原文  98 度\n改行を含む本文。\n' * 100
        source = snapshot([evidence('E0018', 'requirement_spec', {'pages': [{'text': text}]})])
        plan = build_analysis_plan(source, _PROMPT, 8000)
        catalog = plan.citations[0]
        identifier = citation_id(catalog, 'E0018', '/pages/0/text')
        selection = selected_analysis(self._analysis('unused'), identifier, identifier)
        resolved = _resolve_analysis(source, selection, catalog)
        reference = resolved.findings[0].requirements[0]
        self.assertEqual(catalog[identifier], reference)
        self.assertIn(reference.quote, text)
        self.assertIn('  ', reference.quote)
        self.assertIn('\n', reference.quote)

    def test_scenario_reference_is_reanalyzed_without_relaxing_requirement_validation(self):
        source = snapshot([
            evidence('E0001', 'verification', {'result': {'counts': {'failed': 1}}}),
            evidence('E0009', 'scenarios', {'items': [{'scenario_id': 'scenario', 'summary': 'expected 98'}]}),
            evidence('E0010', 'execution', [{'scenario_id': 'scenario', 'status': 'failed'}]),
            evidence('E0018', 'requirement_spec', {'text': 'shall be 98'}),
        ])
        invalid = self._analysis('1', '/result/counts/failed')
        invalid.findings[0].requirements = [
            EvidenceReference(evidence_id='E0009', pointer='/items/0/summary', quote='expected 98'),
        ]
        catalog = build_analysis_plan(source, _PROMPT, 16000 - 1024).citations[0]
        fact_id = citation_id(catalog, 'E0001', '/result/counts/failed')
        scenario_id = citation_id(catalog, 'E0009', '/items/0/summary')
        requirement_id = citation_id(catalog, 'E0018', '/text')
        messages = []
        with report_client() as client:
            client.return_value.chat.create.side_effect = [
                SimpleNamespace(content=selected_analysis(invalid, fact_id, scenario_id)),
                SimpleNamespace(content=selected_analysis(invalid, fact_id, requirement_id)),
            ]
            result = analyze_snapshot(source, progress=messages.append)
            self.assertEqual(2, client.return_value.chat.create.call_count)
            retry_prompt = client.return_value.chat.create.call_args_list[1].args[0]
            self.assertIn('E0009', retry_prompt)
            self.assertLessEqual(request_tokens(retry_prompt), 16000)
        self.assertEqual('E0018', result.findings[0].requirements[0].evidence_id)
        self.assertTrue(any('再分析' in message for message in messages))
        with self.assertRaisesRegex(ValueError, '要求以外'):
            validate_references(source, invalid)

    def test_invalid_requirement_reference_after_reanalysis_is_not_dropped(self):
        source = snapshot([
            evidence('E0001', 'verification', {'result': {'counts': {'failed': 1}}}),
            evidence('E0009', 'scenarios', {'items': [{'scenario_id': 'scenario', 'summary': 'expected 98'}]}),
            evidence('E0010', 'execution', [{'scenario_id': 'scenario', 'status': 'failed'}]),
        ])
        invalid = self._analysis('1', '/result/counts/failed')
        invalid.findings[0].requirements = [
            EvidenceReference(evidence_id='E0009', pointer='/items/0/summary', quote='expected 98'),
        ]
        catalog = build_analysis_plan(source, _PROMPT, 16000 - 1024).citations[0]
        selection = selected_analysis(
            invalid, citation_id(catalog, 'E0001', '/result/counts/failed'),
            citation_id(catalog, 'E0009', '/items/0/summary'),
        )
        with report_client() as client:
            client.return_value.chat.create.return_value = SimpleNamespace(content=selection)
            with self.assertRaisesRegex(ValueError, '要求以外'):
                analyze_snapshot(source)
            self.assertEqual(2, client.return_value.chat.create.call_count)
        self.assertEqual('E0009', invalid.findings[0].requirements[0].evidence_id)

    def test_long_reference_error_keeps_retry_prompt_bounded(self):
        source = snapshot([evidence('E0018', 'requirement_spec', {'text': 'shall be 98 ' * 3000})])
        plan = build_analysis_plan(source, _PROMPT, 8000 - 1024)
        retry = _reference_retry_prompt(plan.prompts[0], ValueError('😀' * 10000), 8000)
        self.assertLessEqual(request_tokens(retry), 8000)
        with self.assertRaisesRegex(ValueError, '入力.*上限'):
            _reference_retry_prompt(plan.prompts[0], ValueError('invalid'), 1)

    def test_json_counts_allow_serialization_whitespace_and_key_order(self):
        counts = {'passed': 19, 'failed': 10, 'unable': 0}
        source = snapshot([evidence('E0001', 'verification', {'result': {'counts': counts}})])
        for quote in [
            json.dumps(counts), json.dumps(counts, separators=(',', ':')), json.dumps(counts, indent=2),
            '{"unable": 0,\n"failed": 10, "passed": 19}', '"failed":10', '"failed": 10',
        ]:
            with self.subTest(quote=quote):
                analysis = self._analysis(quote)
                validate_references(source, analysis)
                self.assertEqual(quote, analysis.findings[0].facts[0].evidence[0].quote)

    def test_changed_or_invalid_counts_are_rejected(self):
        source = snapshot([evidence('E0001', 'verification', {
            'result': {'counts': {'passed': 19, 'failed': 10, 'unable': 0}},
        })])
        for quote in [
            '{"passed":19,"failed":11,"unable":0}', '{"passed":19,"failed":"10","unable":0}',
            '{"passed":19,"failed":10}', '{"passed":19,"failed":10,"unable":0,"extra":1}',
            '{"passed":999,"passed":19,"failed":10,"unable":0}', '{"passed":19,"failed":10,"unable":0',
            '', ' ', '19 failures',
        ]:
            with self.subTest(quote=quote):
                with self.assertRaisesRegex(ValueError, '引用が参照位置'):
                    validate_references(source, self._analysis(quote))

    def test_nested_arrays_preserve_values_types_order_and_string_whitespace(self):
        value = [{'a': 'two  words\n次の行', 'b': True}, None, 1]
        source = snapshot([evidence('E0001', 'verification', {'items': value})])
        quote = json.dumps([{'b': True, 'a': value[0]['a']}, None, 1], indent=2)
        validate_references(source, self._analysis(quote, '/items'))
        for changed in [
            [{'a': 'two words\n次の行', 'b': True}, None, 1],
            [{'a': value[0]['a'], 'b': 1}, None, 1],
            [None, value[0], 1], [value[0], None, '1'], [value[0], None, 1.0],
        ]:
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, '引用が参照位置'):
                    validate_references(source, self._analysis(json.dumps(changed, indent=2), '/items'))

    def test_text_and_leaf_references_still_require_original_contents(self):
        value = {'message': 'two  words\nnext line', 'count': 10}
        source = snapshot([evidence('E0001', 'verification', value)])
        validate_references(source, self._analysis('two  words\nnext line', '/message'))
        validate_references(source, self._analysis('10', '/count'))
        for pointer, quote in [('/message', 'two words\nnext line'), ('/message', 'two  words next line'),
                               ('/count', '11'), ('/missing', '10')]:
            with self.subTest(pointer=pointer, quote=quote):
                with self.assertRaises(ValueError):
                    validate_references(source, self._analysis(quote, pointer))


class FeedbackRateLimitTest(unittest.TestCase):
    def _client(self, failures):
        client = Mock()
        client.chat.create.side_effect = failures
        return client

    def test_retry_uses_retry_after_and_recovers(self):
        result = SelectedAnalysis(summary='ok', findings=[], unverified=[])
        client = self._client([rate_error({'retry-after': '12'}), SimpleNamespace(content=result.model_dump())])
        messages = []
        with patch('src.api.feedback_reports.time.sleep') as sleep:
            response = _analyze_batch(client, 'prompt', 1, 2, messages.append)
        self.assertEqual(result, response)
        self.assertEqual(2, client.chat.create.call_count)
        sleep.assert_called_once_with(12.0)
        self.assertTrue(any('12秒待機' in item for item in messages))

    def test_recovers_after_more_than_three_retries_and_five_minutes_of_waiting(self):
        result = SelectedAnalysis(summary='ok', findings=[], unverified=[])
        waits = [360, 60, 60, 60]
        errors = [rate_error({'retry-after': str(seconds)}) for seconds in waits]
        client = self._client([*errors, SimpleNamespace(content=result.model_dump())])
        with patch('src.api.feedback_reports.time.sleep') as sleep:
            response = _analyze_batch(client, 'unchanged evidence', 2, 3, Mock())
        self.assertEqual(result, response)
        self.assertEqual(waits, [call.args[0] for call in sleep.call_args_list])
        self.assertEqual(['unchanged evidence'] * 5, [call.args[0] for call in client.chat.create.call_args_list])

    def test_millisecond_and_http_date_wait_headers(self):
        self.assertEqual(2.5, _retry_delay(rate_error({'retry-after-ms': '2500'}), 0))
        with patch('src.api.feedback_reports.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 13, 0, 0, tzinfo=UTC)
            self.assertEqual(60.0, _retry_delay(
                rate_error({'retry-after': 'Fri, 13 Nov 2026 00:01:00 GMT'}), 0,
            ))

    def test_missing_and_invalid_wait_headers_use_logged_backoff(self):
        self.assertEqual(60.0, _retry_delay(rate_error(), 0))
        self.assertEqual(120.0, _retry_delay(rate_error(), 1))
        with self.assertLogs('src.api.feedback_reports', level='WARNING'):
            self.assertEqual(60.0, _retry_delay(rate_error({'retry-after': 'invalid'}), 0))
        with self.assertLogs('src.api.feedback_reports', level='WARNING'):
            self.assertEqual(60.0, _retry_delay(rate_error({'retry-after-ms': 'nan'}), 0))

    def test_continuous_rate_limit_stops_without_success_fallback(self):
        client = self._client([rate_error({'retry-after': '300'})] * 4)
        with patch('src.api.feedback_reports.time.sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, '待機上限.*900秒'):
                _analyze_batch(client, 'prompt', 1, 1, Mock())
        self.assertEqual(4, client.chat.create.call_count)
        self.assertEqual([300, 300, 300], [call.args[0] for call in sleep.call_args_list])

    def test_server_wait_beyond_budget_is_not_shortened_and_retried(self):
        client = self._client([rate_error({'retry-after': '901'})])
        with patch('src.api.feedback_reports.time.sleep') as sleep:
            with self.assertRaises(RuntimeError):
                _analyze_batch(client, 'prompt', 1, 1, Mock())
        sleep.assert_not_called()

    def test_other_errors_are_not_retried(self):
        client = self._client([ValueError('bad response')])
        with patch('src.api.feedback_reports.time.sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'bad response'):
                _analyze_batch(client, 'prompt', 1, 1, Mock())
        sleep.assert_not_called()
        self.assertEqual(1, client.chat.create.call_count)

    def test_report_calls_are_serialized(self):
        active = 0
        maximum = 0
        mutex = threading.Lock()
        result = FeedbackAnalysis(summary='ok', findings=[], unverified=[])

        def complete(*args, **kwargs):
            nonlocal active, maximum
            with mutex:
                active += 1
                maximum = max(active, maximum)
            time.sleep(0.02)
            with mutex:
                active -= 1
            return SimpleNamespace(content=result.model_dump())

        client = Mock()
        client.chat.create.side_effect = complete
        threads = [threading.Thread(target=_analyze_batch, args=(client, 'prompt', 1, 1, Mock())) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(1, maximum)
