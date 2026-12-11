import hashlib
import json
from dataclasses import dataclass, field, replace
from collections import Counter, defaultdict
from collections.abc import Iterator

import tiktoken
from pydantic import JsonValue
from jsonpointer import resolve_pointer

from src.api.feedback_models import REQUIREMENT_KINDS, Evidence, EvidenceReference, ReportSnapshot, SelectedAnalysis


@dataclass(frozen=True)
class EvidenceExcerpt:
    evidence_id: str
    kind: str
    cycle_number: int | None
    pointer: str
    value: JsonValue
    source: JsonValue = field(repr=False)
    group: str = ''
    text_start: int | None = None
    requirement_eligible: bool = False
    execution_result: bool = False


@dataclass
class AnalysisPlan:
    prompts: list[str]
    input_tokens: list[int]
    notes: list[str]
    citations: list[dict[str, EvidenceReference]]


def count_tokens(text: str) -> int:
    return len(tiktoken.get_encoding('o200k_base').encode(text, disallowed_special=()))


def request_tokens(prompt: str) -> int:
    schema = _json(SelectedAnalysis.model_json_schema())
    return count_tokens(prompt) + count_tokens(schema) + 64


def build_analysis_plan(snapshot: ReportSnapshot, instruction: str, max_tokens: int) -> AnalysisPlan:
    context, work, notes = _collect_excerpts(snapshot)
    if not work:
        return AnalysisPlan([], [], notes, [])
    metadata = snapshot.model_dump(mode='json', exclude={'evidence', 'limitations'})
    header = instruction + '\n\n# 固定記録の抜粋\n'
    base = {'metadata': metadata, 'notes': notes, 'context': [], 'records': []}
    budget = (max_tokens - request_tokens(header + _json(base)) - 256) // 2
    if budget < 512:
        raise ValueError('レポートの入力上限が小さすぎます。env.toml と CO_TEST_REPORT_MAX_INPUT_TOKENS を確認してください')
    contexts = _pack([[item] for item in context], budget)
    records = _pack(work, budget)
    prompts = [header + _json({**base, 'context': resources, 'records': entries})
               for resources in contexts for entries in records]
    sizes = [request_tokens(prompt) for prompt in prompts]
    if any(size > max_tokens for size in sizes):
        raise ValueError('分割したAI入力が設定トークン上限を超えました')
    citations = [_citation_map(resources + entries) for resources in contexts for entries in records]
    return AnalysisPlan(prompts, sizes, notes, citations)


def _collect_excerpts(snapshot: ReportSnapshot) -> tuple[list[EvidenceExcerpt], list[list[EvidenceExcerpt]], list[str]]:
    context: list[EvidenceExcerpt] = []
    work: list[list[EvidenceExcerpt]] = []
    notes = ['AI分析はNG・実行不能・結果不明とその関連記録が対象です。OKのみのケースは元証拠に保持しています。']
    seen: set[tuple[str, int | None, str]] = set()
    for evidence in snapshot.evidence:
        if evidence.format == 'unavailable':
            continue
        if evidence.kind in {'manifest', 'judgments'}:
            notes.append(f'{evidence.evidence_id}: 出典一覧・生成理由の重複記録はAI送信対象外（元証拠は保存）')
            continue
        source = json.loads(evidence.content) if evidence.format == 'json' else evidence.content
        value = _project(evidence, source)
        if value != source:
            notes.append(f'{evidence.evidence_id}: 対象を特定する前のケース本文は元証拠に保持しています')
        signature = (evidence.kind, evidence.cycle_number, hashlib.sha256(_json(value).encode()).hexdigest())
        if signature in seen:
            notes.append(f'{evidence.evidence_id}: 同一cycleの同一内容は重複送信しない（元証拠は保存）')
            continue
        seen.add(signature)
        excerpt = EvidenceExcerpt(
            evidence.evidence_id, evidence.kind, evidence.cycle_number, '', value, source,
            requirement_eligible=evidence.kind in REQUIREMENT_KINDS,
        )
        if evidence.kind in _CONTEXT_KINDS:
            context.append(excerpt)
        elif evidence.kind == 'execution':
            work.extend(_execution_groups(excerpt))
        else:
            work.append([excerpt])
    return _focus_analysis(snapshot, context, work, notes)


def _project(evidence: Evidence, value: JsonValue) -> JsonValue:
    if evidence.kind == 'decisions' and isinstance(value, list):
        return [{key: item for key, item in entry.items() if key != 'testcases'}
                if isinstance(entry, dict) else entry for entry in value]
    if evidence.kind == 'validation' and isinstance(value, dict):
        return {key: item for key, item in value.items() if key not in {'testcases', 'normalized_test_case'}}
    if evidence.kind == 'generation_progress' and isinstance(value, dict):
        return {key: item for key, item in value.items() if key != 'groups'}
    return value


def _focus_analysis(
    snapshot: ReportSnapshot, context: list[EvidenceExcerpt], work: list[list[EvidenceExcerpt]], notes: list[str],
) -> tuple[list[EvidenceExcerpt], list[list[EvidenceExcerpt]], list[str]]:
    entries = [item for unit in work for item in unit]
    results = [item for item in entries if item.execution_result]
    validation = [case for item in entries if item.kind == 'validation' for case in _invalid_cases(item)]
    if _only_passed(snapshot, context, entries, results):
        return [], [], notes
    cases = [case for item in entries if item.kind == 'testcases' for case in _list_excerpts(item)]
    aliases = _case_aliases([*cases, *(item for item in entries if item.group)])
    target_groups = {item.group for item in [*results, *validation] if item.group and not _passed(item)}
    selected = {_case_identity(item, aliases) for item in [*entries, *validation] if item.group in target_groups}
    relevant = [case for case in cases if case.group and _case_identity(case, aliases) in selected]
    work = [[item for item in unit if _include_record(item, aliases, selected)] for unit in work]
    work.extend([case] for case in [*validation, *relevant])
    scopes = {(item.cycle_number, _text_field(item.value, 'scenario_id'))
              for item in [*validation, *relevant, *(item for unit in work for item in unit if item.group)]}
    context = [part for item in context for part in _scope_context(item, scopes)]
    return context, [unit for unit in work if unit] or [[]], notes


def _only_passed(
    snapshot: ReportSnapshot, context: list[EvidenceExcerpt], entries: list[EvidenceExcerpt],
    results: list[EvidenceExcerpt],
) -> bool:
    rounds = [value for item in context if item.kind == 'rounds' and isinstance(item.value, list)
              for value in item.value]
    return (snapshot.source_status != 'error' and snapshot.execution_verdict == 'Pass' and bool(results)
            and all(_text_field(value, 'verdict') == 'Pass' for value in rounds)
            and all(_passed(item) for item in results)
            and not any(item.kind == 'validation' and isinstance(item.value, dict)
                        and item.value.get('valid') is False for item in entries))


def _include_record(item: EvidenceExcerpt, aliases: dict[tuple[int | None, str], str], selected: set[str]) -> bool:
    if item.kind == 'testcases':
        return False
    if item.kind != 'execution' or not item.group:
        return True
    return _case_identity(item, aliases) in selected


def _scope_context(item: EvidenceExcerpt, scopes: set[tuple[int | None, str]]) -> list[EvidenceExcerpt]:
    if item.kind != 'scenarios':
        return [item]
    if isinstance(item.value, dict):
        item = replace(item, pointer='/items', value=item.value.get('items'))
    return [case for case in _list_excerpts(item)
            if (identifier := _text_field(case.value, 'scenario_id')) and (case.cycle_number, identifier) in scopes]


def _list_excerpts(item: EvidenceExcerpt) -> Iterator[EvidenceExcerpt]:
    if isinstance(item.value, list):
        for index, value in enumerate(item.value):
            key = _case_key(value, '')
            yield replace(item, pointer=_pointer(item.pointer, index), value=value,
                          group=_group(item, key) if key else '')


def _invalid_cases(item: EvidenceExcerpt) -> Iterator[EvidenceExcerpt]:
    if not isinstance(item.value, dict) or item.value.get('valid') is not False or not isinstance(item.source, dict):
        return
    errors = item.value.get('errors')
    if not isinstance(errors, list):
        return
    prefix = '$/cases/'
    indices = {field.removeprefix(prefix).split('/', 1)[0] for error in errors
               if (field := _text_field(error, 'field')).startswith(prefix)}
    cases = replace(item, pointer='/testcases', value=item.source.get('testcases'))
    yield from (case for case in _list_excerpts(cases) if case.pointer.rsplit('/', 1)[-1] in indices)


def _text_field(value: JsonValue, field: str) -> str:
    text = value.get(field) if isinstance(value, dict) else None
    return text if isinstance(text, str) else ''


def _case_aliases(cases: list[EvidenceExcerpt]) -> dict[tuple[int | None, str], str]:
    candidates: dict[tuple[int | None, str], set[str]] = defaultdict(set)
    for item in cases:
        identifier, name = _text_field(item.value, 'testcase_id'), _case_name(item.value)
        if identifier and name:
            candidates[item.cycle_number, name].add(identifier)
    return {name: next(iter(ids)) for name, ids in candidates.items() if len(ids) == 1}


def _case_identity(item: EvidenceExcerpt, aliases: dict[tuple[int | None, str], str]) -> str:
    identifier = _text_field(item.value, 'testcase_id')
    if not identifier:
        name = _case_name(item.value)
        alias = aliases.get((item.cycle_number, name))
        if alias and item.group in {_group(item, name), _group(item, alias)}:
            identifier = alias
    return f'id:{identifier}' if identifier else item.group


def _passed(item: EvidenceExcerpt) -> bool:
    value = item.value
    if not isinstance(value, dict) or _text_field(value, 'status').lower() not in {'pass', 'passed'}:
        return False
    steps = value.get('steps')
    return not isinstance(steps, list) or not any(_failed_step(step) for step in steps)


def _failed_step(value: JsonValue) -> bool:
    if not isinstance(value, dict):
        return False
    if _text_field(value, 'status').lower() in {'fail', 'failed', 'error', 'timeout', 'unable'}:
        return True
    assertions = value.get('assertions')
    return isinstance(assertions, list) and any(isinstance(item, dict) and item.get('passed') is False
                                                for item in assertions)


def _execution_groups(excerpt: EvidenceExcerpt) -> list[list[EvidenceExcerpt]]:
    if not isinstance(excerpt.value, list):
        return [[replace(excerpt, execution_result=True)]]
    groups: dict[str, list[EvidenceExcerpt]] = {}
    for index, entry in enumerate(excerpt.value):
        result = entry.get('result') if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(result, dict):
            key = _case_key(entry, f'{excerpt.evidence_id}/{index}')
            groups.setdefault(key, []).append(replace(
                excerpt, pointer=f'/{index}', value=entry, group=_group(excerpt, key), execution_result=True,
            ))
            continue
        inputs = entry.get('testcases', [])
        cases = result.get('scenarios', [])
        if not isinstance(inputs, list) or not isinstance(cases, list):
            groups[f'{excerpt.evidence_id}/{index}'] = [
                replace(excerpt, pointer=f'/{index}', value=entry, execution_result=True),
            ]
            continue
        keys = _input_keys(inputs, f'{excerpt.evidence_id}/{index}')
        input_names = Counter(_case_name(case) for case in inputs)
        for case_index, case in enumerate(inputs):
            key = _case_key(case, f'{excerpt.evidence_id}/{index}/testcases/{case_index}')
            if not _text_field(case, 'testcase_id') and input_names[_case_name(case)] > 1:
                key = f'{excerpt.evidence_id}/{index}/testcases/{case_index}'
            groups.setdefault(key, []).append(replace(
                excerpt, pointer=f'/{index}/testcases/{case_index}', value=case, group=_group(excerpt, key),
            ))
        result_names = Counter(_case_name(case) for case in cases)
        for case_index, case in enumerate(cases):
            fallback = f'{excerpt.evidence_id}/{index}/result/{case_index}'
            key = _case_key(case, fallback)
            if not isinstance(case, dict) or not isinstance(case.get('testcase_id'), str):
                name = _case_name(case)
                key = keys.get(name, key) if result_names[name] == 1 and input_names[name] <= 1 else fallback
            groups.setdefault(key, []).append(replace(
                excerpt, pointer=f'/{index}/result/scenarios/{case_index}', value=case, group=_group(excerpt, key),
                execution_result=True,
            ))
        metadata = {key: value for key, value in entry.items() if key not in {'testcases', 'result'}}
        groups[f'{excerpt.evidence_id}/{index}/metadata'] = [replace(excerpt, pointer=f'/{index}', value=metadata)]
        other = {key: value for key, value in result.items() if key != 'scenarios'}
        groups[f'{excerpt.evidence_id}/{index}/result'] = [
            replace(excerpt, pointer=f'/{index}/result', value=other, execution_result=not cases),
        ]
    return list(groups.values())


def _input_keys(value: JsonValue, prefix: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    if not isinstance(value, list):
        return keys
    names = Counter(_case_name(item) for item in value)
    for index, item in enumerate(value):
        name = _case_name(item)
        if name and names[name] == 1:
            keys[name] = _case_key(item, f'{prefix}/testcases/{index}')
    return keys


def _case_name(value: JsonValue) -> str:
    if not isinstance(value, dict):
        return ''
    payload = value.get('payload')
    name = payload.get('name', value.get('name')) if isinstance(payload, dict) else value.get('name')
    return name if isinstance(name, str) else ''


def _group(excerpt: EvidenceExcerpt, key: str) -> str:
    return f'cycle:{excerpt.cycle_number}/{key}'


def _case_key(value: JsonValue, fallback: str) -> str:
    identifier = value.get('testcase_id') if isinstance(value, dict) else None
    if isinstance(identifier, str):
        return identifier
    return _case_name(value) or fallback


def _pack(units: list[list[EvidenceExcerpt]], budget: int) -> list[list[dict]]:
    packets: list[list[dict]] = []
    current: list[dict] = []
    for unit in units:
        pieces = [_serialize_excerpt(item) for excerpt in unit for item in _split_excerpt(excerpt, budget)]
        subdivisions = [pieces] if count_tokens(_json(pieces)) <= budget else [[piece] for piece in pieces]
        for pieces in subdivisions:
            if current and count_tokens(_json(current + pieces)) > budget:
                packets.append(current)
                current = []
            current.extend(pieces)
    if current:
        packets.append(current)
    return packets or [[]]


def _split_excerpt(excerpt: EvidenceExcerpt, budget: int) -> list[EvidenceExcerpt]:
    if count_tokens(_json([_serialize_excerpt(excerpt)])) <= budget:
        return [excerpt]
    value = excerpt.value
    if isinstance(value, (dict, list)) and value:
        children = value.items() if isinstance(value, dict) else enumerate(value)
        return [piece for key, item in children for piece in _split_excerpt(
            replace(excerpt, pointer=_pointer(excerpt.pointer, key), value=item), budget,
        )]
    if isinstance(value, str) and value:
        return _split_text(excerpt, budget)
    raise ValueError(f'証拠の識別情報だけで入力上限を超えます: {excerpt.evidence_id}#{excerpt.pointer}')


def _split_text(excerpt: EvidenceExcerpt, budget: int) -> list[EvidenceExcerpt]:
    value = excerpt.value
    if not isinstance(value, str):
        raise TypeError('テキストの分割には文字列が必要です')
    pieces: list[EvidenceExcerpt] = []
    start = 0
    while start < len(value):
        low, high = 0, len(value) - start
        while low < high:
            middle = (low + high + 1) // 2
            candidate = replace(excerpt, value=value[start:start + middle], text_start=start)
            if count_tokens(_json([_serialize_excerpt(candidate)])) <= budget:
                low = middle
            else:
                high = middle - 1
        if low == 0:
            raise ValueError(f'文字列の分割に必要な入力枠がありません: {excerpt.evidence_id}')
        pieces.append(replace(excerpt, value=value[start:start + low], text_start=start))
        start += low
    return pieces


def _serialize_excerpt(excerpt: EvidenceExcerpt) -> dict:
    return {
        'evidence_id': excerpt.evidence_id, 'kind': excerpt.kind, 'cycle_number': excerpt.cycle_number,
        'pointer': excerpt.pointer, 'group': excerpt.group, 'text_start': excerpt.text_start,
        'requirement_eligible': excerpt.requirement_eligible,
        'value': _annotate_value(excerpt.value, excerpt.evidence_id, excerpt.pointer, excerpt.source),
    }


def _annotate_value(
    value: JsonValue, evidence_id: str, pointer: str, source: JsonValue, *, combine_object: bool = False,
) -> JsonValue:
    if isinstance(value, dict) and value:
        flat = all(not isinstance(item, (dict, list)) for item in value.values())
        if combine_object and flat and len(_json(value)) <= 500 and _matches_source(value, source, pointer):
            return _candidate_value(value, evidence_id, pointer)
        return {key: _annotate_value(child, evidence_id, _pointer(pointer, key), source)
                for key, child in value.items()}
    if isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        return [_annotate_value(child, evidence_id, _pointer(pointer, key), source, combine_object=True)
                for key, child in enumerate(value)]
    if isinstance(value, (dict, list)) and not _matches_source(value, source, pointer):
        return value
    if isinstance(value, str) and not value.strip():
        return value
    if isinstance(value, str) and len(value) > 500:
        return {'text_chunks': [_annotate_value(value[start:start + 500], evidence_id, pointer, source)
                                for start in range(0, len(value), 500)]}
    return _candidate_value(value, evidence_id, pointer)


def _matches_source(value: JsonValue, source: JsonValue, pointer: str) -> bool:
    return _json(value) == _json(resolve_pointer(source, pointer))


def _candidate_value(value: JsonValue, evidence_id: str, pointer: str) -> dict[str, JsonValue]:
    reference = EvidenceReference(
        evidence_id=evidence_id, pointer=pointer, quote=value if isinstance(value, str) else _json(value),
    )
    identifier = 'C' + hashlib.sha256(reference.model_dump_json().encode('utf-8')).hexdigest()[:16]
    return {'citation_id': identifier, 'value': value}


def _annotated_references(
    value: JsonValue, evidence_id: str, pointer: str,
) -> Iterator[tuple[str, EvidenceReference]]:
    identifier = value.get('citation_id') if isinstance(value, dict) else None
    chunks = _text_chunks(value) if isinstance(value, dict) else None
    if isinstance(value, dict) and isinstance(identifier, str):
        raw = value['value']
        yield identifier, EvidenceReference(
            evidence_id=evidence_id, pointer=pointer, quote=raw if isinstance(raw, str) else _json(raw),
        )
    elif chunks is not None:
        for chunk in chunks:
            yield from _annotated_references(chunk, evidence_id, pointer)
    elif isinstance(value, (dict, list)):
        children = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in children:
            yield from _annotated_references(child, evidence_id, _pointer(pointer, key))


def _text_chunks(value: dict[str, JsonValue]) -> list[JsonValue] | None:
    chunks = value.get('text_chunks')
    if set(value) != {'text_chunks'} or not isinstance(chunks, list):
        return None
    if all(isinstance(chunk, str) or (
        isinstance(chunk, dict) and isinstance(chunk.get('citation_id'), str) and isinstance(chunk.get('value'), str)
    ) for chunk in chunks):
        return chunks
    return None


def _citation_map(excerpts: list[dict]) -> dict[str, EvidenceReference]:
    result: dict[str, EvidenceReference] = {}
    for excerpt in excerpts:
        for identifier, reference in _annotated_references(
            excerpt['value'], excerpt['evidence_id'], excerpt['pointer'],
        ):
            if identifier in result and result[identifier] != reference:
                raise ValueError(f'引用候補IDが重複しています: {identifier}')
            result[identifier] = reference
    return result


def _pointer(parent: str, key: str | int) -> str:
    return parent + '/' + str(key).replace('~', '~0').replace('/', '~1')


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


_CONTEXT_KINDS = {
    'requirements', 'requirement_spec', 'product_spec', 'change_spec', 'other',
    'environment_contract', 'environment_contract_legacy', 'test_case_rules',
    'scenarios', 'rounds', 'revisions', 'approvals', 'analyses',
}
