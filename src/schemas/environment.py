import json
import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Literal
from typing import Any
from uuid import uuid4

from jsonpointer import resolve_pointer
from jsonschema import FormatChecker
from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.testcase import executable_testcase


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f'JSONに非有限数は使用できません: {value}')


class GeneratedCase(BaseModel):
    name: str
    payload_json: str = Field(description='環境のJSON Schemaに準拠した1ケースのJSONオブジェクト文字列')
    testcase_id: str | None = None
    scenario_id: str | None = None
    viewpoint_ids: list[str] = Field(default_factory=list)

    def to_testcase(self) -> dict[str, Any]:
        payload = json.loads(self.payload_json, parse_constant=_reject_json_constant)
        if not isinstance(payload, dict):
            raise ValueError('payload_jsonはJSONオブジェクトである必要があります')
        return {
            'name': self.name, 'payload': payload,
            'testcase_id': self.testcase_id or str(uuid4()),
            'scenario_id': self.scenario_id, 'viewpoint_ids': self.viewpoint_ids,
        }


class GeneratedCases(BaseModel):
    items: list[GeneratedCase]

    def to_testcases(self) -> list[dict[str, Any]]:
        return [item.to_testcase() for item in self.items]


class McpExecutionProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    mode: Literal['sync', 'job'] = 'sync'
    submit_tool: str
    payload_argument: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    validate_tool: str | None = None
    validation_argument: str | None = None
    status_tool: str | None = None
    result_tool: str | None = None
    cancel_tool: str | None = None
    id_argument: str = 'test_id'
    id_pointer: str = '/test_id'
    status_pointer: str = '/status'
    terminal_statuses: list[str] = Field(default_factory=lambda: ['completed', 'failed', 'cancelled', 'expired'])
    canceled_statuses: list[str] = Field(default_factory=lambda: ['cancelled'])
    source_upload: Literal['none', 'pot-source'] = 'none'
    source_argument: str = 'source_set_id'
    cases_pointer: str
    case_id_pointer: str = '/testcase_id'
    case_key_pointer: str = '/name'
    payload_key_pointer: str = '/name'
    case_status_pointer: str = '/status'
    case_message_pointer: str = '/message'
    canonical_steps_pointer: str | None = None
    ordered_results: bool = False
    status_map: dict[str, str] = Field(default_factory=lambda: {
        'pass': 'passed', 'passed': 'passed', 'fail': 'failed', 'failed': 'failed',
        'timeout': 'timeout', 'skipped': 'skipped', 'unable': 'unable',
    })

    @model_validator(mode='after')
    def validate_job_profile(self) -> 'McpExecutionProfile':
        if self.mode == 'job' and not all([self.status_tool, self.result_tool, self.cancel_tool]):
            raise ValueError('jobプロファイルにはstatus_tool、result_tool、cancel_toolが必要です')
        if self.payload_argument in self.arguments or self.source_argument in self.arguments:
            raise ValueError('固定引数と実行ペイロード・ソース引数は重複できません')
        for field, value in self.model_dump().items():
            if field.endswith('_pointer') and value is not None:
                resolve_pointer({}, value, default=None)
        if not set(self.status_map.values()) <= {'passed', 'failed', 'timeout', 'skipped', 'unable'}:
            raise ValueError('status_mapの変換先は共通結果ステータスで指定してください')
        return self

    def normalize(self, response: dict, testcases: list[dict]) -> dict:
        raw_cases = resolve_pointer(response, self.cases_pointer)
        if not isinstance(raw_cases, list) or any(not isinstance(item, dict) for item in raw_cases):
            raise ValueError('環境の実行結果にはケース結果の配列が必要です')
        cases = [self._normalize_case(item, testcases, index) for index, item in enumerate(raw_cases)]
        matched = [item.get('testcase_id') for item in cases]
        ids = [case_id for case_id in matched if case_id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError('複数の実行結果が同じtestcase_idに対応しています')
        for definition in testcases:
            if definition.get('testcase_id') not in matched:
                cases.append({**self._identity(definition), 'status': 'unable', 'message': '実行結果がありません'})
        return {'raw_response': deepcopy(response), 'result': {'scenarios': cases}}

    def _normalize_case(self, result: dict, definitions: list[dict], index: int) -> dict:
        case_id = resolve_pointer(result, self.case_id_pointer, default=None)
        key = resolve_pointer(result, self.case_key_pointer, default=None)
        matches = [item for item in definitions if (
            item.get('testcase_id') == case_id if case_id is not None else
            key is not None and resolve_pointer(executable_testcase(item), self.payload_key_pointer, None) == key
        )]
        definition = matches[0] if len(matches) == 1 else None
        if definition is None and self.ordered_results and index < len(definitions):
            definition = definitions[index]
        identity = self._identity(definition) if definition else {'name': str(key or '対応不明のケース')}
        status = resolve_pointer(result, self.case_status_pointer, default=None)
        normalized = {**identity, 'status': self.status_map.get(str(status), 'unable') if definition else 'unable'}
        normalized['message'] = resolve_pointer(result, self.case_message_pointer, default=None)
        if self.canonical_steps_pointer is not None:
            steps = resolve_pointer(result, self.canonical_steps_pointer, default=None)
            if steps is not None:
                if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
                    raise ValueError('ステップ結果は共通形式のオブジェクト配列である必要があります')
                normalized['steps'] = deepcopy(steps)
        return normalized

    @staticmethod
    def _identity(testcase: dict) -> dict:
        return {key: testcase.get(key) for key in ('name', 'testcase_id', 'scenario_id')}


class EnvironmentContract(BaseModel):
    model_config = ConfigDict(extra='forbid')

    profile_version: Literal['1'] = '1'
    environment_version: str
    case_schema: dict[str, Any]
    batch_schema: dict[str, Any] | None = None
    batch_field: str | None = None
    execution: McpExecutionProfile | None = None

    @model_validator(mode='after')
    def check_schemas(self) -> 'EnvironmentContract':
        for schema in (self.case_schema, self.batch_schema):
            if schema is not None:
                self._check_local_references(schema)
                validator_for(schema).check_schema(schema)
        return self

    @classmethod
    def _check_local_references(cls, node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {'$ref', '$dynamicRef'} and not str(value).startswith('#'):
                    raise ValueError('契約のJSON Schemaは自己完結したローカル参照にしてください')
                cls._check_local_references(value)
        elif isinstance(node, list):
            for item in node:
                cls._check_local_references(item)

    def batch(self, testcases: list[dict]) -> Any:
        cases = [deepcopy(executable_testcase(item)) for item in testcases]
        return {self.batch_field: cases} if self.batch_field is not None else cases

    def validate_cases(self, testcases: list[dict]) -> dict:
        errors = [error for index, item in enumerate(testcases) for error in self._errors(
            self.case_schema, executable_testcase(item), f'$/cases/{index}',
        )]
        if self.batch_schema is not None:
            errors.extend(self._errors(self.batch_schema, self.batch(testcases), '$/batch'))
        return {'valid': not errors, 'errors': errors}

    @staticmethod
    def _errors(schema: dict, value: Any, prefix: str) -> list[dict]:
        validator = validator_for(schema)(schema, format_checker=FormatChecker())
        return [{
            'field': prefix + ''.join('/' + str(part).replace('~', '~0').replace('/', '~1')
                                      for part in error.absolute_path),
            'message': error.message, 'received': error.instance,
        } for error in validator.iter_errors(value)]

    def prompt(self, documentation: str) -> str:
        return documentation + '\n\n# 環境契約（1ケースのpayload_jsonはcase_schemaに従う）\n' + self.model_dump_json(indent=2)


def load_contract(work_dir: Path) -> EnvironmentContract | None:
    path = work_dir / 'inputs' / 'environment-contract.json'
    manifest = work_dir / 'source-manifest.json'
    if manifest.exists():
        entries = json.loads(manifest.read_text(encoding='utf-8'))
        for entry in entries:
            if entry.get('role') == 'environment_contract':
                if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                    raise ValueError('固定済みの環境契約が見つからないかSHA-256が一致しません')
    return EnvironmentContract.model_validate_json(path.read_text(encoding='utf-8')) if path.exists() else None
