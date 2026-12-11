import hashlib
import json
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from fastapi import UploadFile
from exmgai import Client

from src.api.models import (
    AgentDecision,
    AgentDecisionResponse,
    ArtifactReference,
    ResultAnalysis,
    TestCounts,
    TestEnvironment,
    TestEnvironmentState,
    Verdict,
)
from src.api.repository import VerificationRepository
from src.creators.scenario_creator import ScenarioCreator
from src.creators.testcase_creator import BOUNDARY_OBSERVATION_INSTRUCTIONS, TestcaseCreator
from src.parsers.requirement_parser import parse_pdf
from src.schemas.inputs import Requirement
from src.schemas.environment import EnvironmentContract, load_contract
from src.schemas.testcase import executable_testcase


FAILURE_PROMPT = """\
あなたは組込み製品のテスト結果を分析するテストエンジニアです。
要求、実行したテストケース、失敗結果から主原因を分類してください。

## 分類
- testcase_defect: 入力、期待値、待機条件などテストケース自体の誤り
- product_or_spec_defect: 製品実装または仕様に起因する不一致
- environment_defect: シミュレータ、ビルド、通信など環境起因
- unknown: 根拠不足で分類不能

## 指示
- 観測できる事実と推測を別フィールドにしてください。
- affected_testcasesには修正または確認対象のテストケース名を記載してください。
- confidenceは0から1で示してください。

# 要求
{requirements}

# テストケース
{testcases}

# 実行結果
{results}
"""


class TestcaseValidationError(Exception):
    def __init__(self, details: list[dict[str, Any]]):
        message = 'MCPスキーマ検証に合格するテストケースを生成できませんでした'
        super().__init__(f'INVALID_SCHEMA: {message}')
        self.code = 'INVALID_SCHEMA'
        self.message = message
        self.retryable = False
        self.details = details


AGENT_PROMPT = """\
あなたは組込み製品の検証を自律的に進めるテストエージェントです。
要求に対する未検証観点と直前までの実行結果を分析し、追加テストが必要か判断してください。

## 指示
- 成功したという理由だけで終了せず、要求上の未検証観点を確認してください。
- 既存テストと重複するテストは生成しないでください。
- 追加テストはテスト環境ルールに厳密に準拠した JSON オブジェクトとして返してください。
- 期待値は要求と環境仕様から具体的な値を設定し、未対応の式を使わないでください。
{boundary_observation}
- 各追加ケースのpayload_jsonに、環境仕様に準拠した1ケースのJSONオブジェクト文字列を格納してください。
- 追加すべき観点がなければ continue_verification=false、testcases=[] としてください。

# 要求
{requirements}

# テスト環境ルール
{rules}

# 実行済みテスト
{testcases}

# 実行結果
{results}
"""


class ExecutionCanceled(Exception):
    pass


class ArtifactResolver:
    def __init__(self, artifact_root: Path):
        self.artifact_root = artifact_root.resolve()

    def resolve(self, reference: ArtifactReference) -> Path:
        path = (
            Path(reference.path)
            if reference.path
            else self.artifact_root / str(reference.version)
        )
        path = path.expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f'成果物が見つかりません: {path}')
        self._verify_hash(path, reference.sha256)
        return path

    @staticmethod
    def _verify_hash(path: Path, expected: str | None) -> None:
        if not expected:
            return
        if not path.is_file():
            raise ValueError('SHA-256 検証はファイルにのみ対応しています')
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual.lower() != expected.lower():
            raise ValueError(f'SHA-256 が一致しません: {path}')


class GenerationPipeline:
    def __init__(
        self,
        resolver: ArtifactResolver,
        interface_provider: Callable[[str], tuple[str, str]],
        validation_provider: Callable[..., dict[str, Any] | None] | None = None,
        contract_provider: Callable[[str], tuple[str, str] | None] | None = None,
    ):
        self.resolver = resolver
        self.interface_provider = interface_provider
        self.validation_provider = validation_provider
        self.contract_provider = contract_provider

    def generate(
        self,
        request: Any,
        work_dir: Path,
        progress: Callable[[int, int], None] | None = None,
        canceled: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        artifacts = self.generate_scenarios(request, work_dir, review_requirements=False)
        artifacts.update(
            self.generate_testcases(
                request,
                work_dir,
                Path(artifacts['scenarios_path']),
                progress,
                canceled,
            )
        )
        return artifacts

    def generate_scenarios(
        self, request: Any, work_dir: Path, *, review_requirements: bool = True
    ) -> dict[str, str]:
        work_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = self._snapshot_inputs(request, work_dir)
        requirements = self._load_source_documents(request)
        scenarios = ScenarioCreator(requirements).create(review_requirements=review_requirements)
        scenario_path = work_dir / 'scenarios.json'
        scenario_path.write_text(scenarios.model_dump_json(indent=2), encoding='utf-8')
        judgment_path = self._write_judgments(work_dir, scenarios.model_dump()['items'])
        return {
            'source_manifest_path': str(manifest_path),
            'scenarios_path': str(scenario_path),
            'llm_judgment_log_path': str(judgment_path),
        }

    def generate_testcases(
        self,
        request: Any,
        work_dir: Path,
        scenario_path: Path,
        progress: Callable[[int, int], None] | None = None,
        canceled: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        checkpoint_path = work_dir / 'testcases-generation-progress.json'
        groups = TestcaseCreator(self._interface_document(request, work_dir)).generate(
            scenario_path, progress, canceled, checkpoint_path
        )
        testcases = [testcase for group in groups for testcase in group]
        testcase_path = work_dir / 'testcases.json'
        testcase_path.write_text(
            json.dumps(testcases, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        return {
            'testcases_path': str(testcase_path),
            'testcase_generation_checkpoint_path': str(checkpoint_path),
        }

    def validate_testcases(
        self, request: Any, testcases: list[dict[str, Any]], work_dir: Path | None = None,
    ) -> dict[str, Any]:
        contract = self._environment_contract(request, work_dir) if work_dir is not None else None
        if contract is not None:
            result = contract.validate_cases(testcases)
            result['validation_mode'] = 'environment-contract'
            if not result['valid'] or self.validation_provider is None:
                return result
            response = self.validation_provider(request.test_environment_id, contract.batch(testcases), contract)
            return {**(response or result), 'validation_mode': 'environment-contract'}
        if self.validation_provider is None:
            return {'valid': True, 'errors': [], 'validation_mode': 'legacy-docs-only'}
        payload = {'scenarios': [executable_testcase(item) for item in testcases]}
        response = self.validation_provider(request.test_environment_id, payload)
        return {
            **(response or {'valid': True, 'errors': []}),
            'validation_mode': 'legacy-remote' if response is not None else 'legacy-docs-only',
        }

    def repair_testcase_schema(
        self,
        request: Any,
        testcases: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        work_dir: Path,
    ) -> list[dict[str, Any]]:
        creator = TestcaseCreator(self._interface_document(request, work_dir))
        return creator.repair_validation_errors(testcases, errors)

    def refine_scenarios(
        self,
        request: Any,
        scenarios: list[dict[str, Any]],
        history: list[dict[str, Any]],
        message: str,
    ) -> dict[str, Any]:
        requirements = self._load_source_documents(request)
        refinement = ScenarioCreator(requirements).refine(
            scenarios, history, message
        )
        return refinement.model_dump(mode='json')

    def decide_additional_tests(
        self,
        request: Any,
        rules: str,
        testcases: list[dict[str, Any]],
        results: list[dict[str, Any]],
        work_dir: Path | None = None,
    ) -> AgentDecision:
        if work_dir is not None:
            rules = self._interface_document(request, work_dir)
        requirements = self._load_source_documents(request)
        prompt = AGENT_PROMPT.format(
            requirements=requirements,
            rules=rules,
            testcases=json.dumps(testcases, ensure_ascii=False, indent=2),
            results=json.dumps(results, ensure_ascii=False, indent=2),
            boundary_observation=BOUNDARY_OBSERVATION_INSTRUCTIONS,
        )
        response = Client('gpt-6-luna').chat.create(prompt, response_format=AgentDecisionResponse)
        parsed = AgentDecisionResponse.model_validate(response.content)
        decision = AgentDecision(
            continue_verification=parsed.continue_verification,
            reason=parsed.reason,
            testcases=[item.to_testcase() for item in parsed.testcases],
        )
        decision.testcases = self._remove_duplicates(testcases, decision.testcases)
        for testcase in decision.testcases:
            testcase['testcase_id'] = str(uuid4())
            testcase.setdefault('scenario_id', None)
            testcase.setdefault('viewpoint_ids', [])
        if not decision.testcases:
            decision.continue_verification = False
        if decision.continue_verification:
            decision.testcases = self._validate_additional_tests(request, rules, decision.testcases, work_dir)
        return decision

    def _validate_additional_tests(self, request, rules, testcases, work_dir=None):
        for attempt in range(3):
            result = self.validate_testcases(request, testcases, work_dir)
            if result.get('valid') is True:
                return testcases
            errors = result.get('errors') or []
            if attempt == 2:
                raise TestcaseValidationError(errors)
            testcases = TestcaseCreator(rules).repair_validation_errors(testcases, errors)

    def analyze_failure(
        self,
        request: Any,
        testcases: list[dict[str, Any]],
        results: list[dict[str, Any]],
    ) -> ResultAnalysis:
        requirements = self._load_source_documents(request)
        prompt = FAILURE_PROMPT.format(
            requirements=requirements,
            testcases=json.dumps(testcases, ensure_ascii=False, indent=2),
            results=json.dumps(results, ensure_ascii=False, indent=2),
        )
        response = Client('gpt-6-luna').chat.create(
            prompt, response_format=ResultAnalysis
        )
        return ResultAnalysis.model_validate(response.content)

    def repair_testcases(
        self,
        request: Any,
        testcases: list[dict[str, Any]],
        analysis: ResultAnalysis,
        work_dir: Path,
    ) -> list[dict[str, Any]]:
        creator = TestcaseCreator(self._interface_document(request, work_dir))
        repaired = creator.repair(testcases, analysis.model_dump(mode='json'))
        return self._validate_additional_tests(request, self._interface_document(request, work_dir), repaired, work_dir)

    def _load_source_documents(self, request: Any) -> str:
        if request.source_documents:
            return '\n\n'.join(
                self._render_source_document(document)
                for document in request.source_documents
            )
        return self._load_requirements(self.resolver.resolve(request.requirements))

    def _render_source_document(self, document: Any) -> str:
        path = self.resolver.resolve(document.artifact)
        title = document.title or path.name
        content = self._load_requirements(path)
        return f'## {document.type.value}: {title}\n出典: {path}\n\n{content}'

    def _interface_document(self, request: Any, work_dir: Path) -> str:
        path = work_dir / 'inputs' / 'mcp-interface.md'
        if not path.exists():
            uri, content = self.interface_provider(request.test_environment_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
            self._append_resource_manifest(work_dir, uri, path)
        contract = self._environment_contract(request, work_dir)
        content = path.read_text(encoding='utf-8')
        return contract.prompt(content) if contract else content

    def _environment_contract(self, request: Any, work_dir: Path) -> EnvironmentContract | None:
        contract = load_contract(work_dir)
        if contract is not None:
            return contract
        legacy_marker = work_dir / 'inputs' / 'legacy-environment.json'
        if legacy_marker.exists():
            return None
        resource = self.contract_provider(request.test_environment_id) if self.contract_provider else None
        if resource is None:
            legacy_marker.parent.mkdir(parents=True, exist_ok=True)
            legacy_marker.write_text('{"validation_mode":"legacy-docs-only"}', encoding='utf-8')
            self._append_resource_manifest(work_dir, '', legacy_marker, 'environment_contract_legacy')
            return None
        uri, content = resource
        contract = EnvironmentContract.model_validate_json(content)
        path = work_dir / 'inputs' / 'environment-contract.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contract.model_dump_json(indent=2), encoding='utf-8')
        self._append_resource_manifest(work_dir, uri, path, 'environment_contract', contract.environment_version)
        return contract

    @staticmethod
    def _append_resource_manifest(
        work_dir: Path, uri: str, path: Path, role: str = 'test_case_rules', version: str | None = None,
    ) -> None:
        manifest_path = work_dir / 'source-manifest.json'
        entries = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else []
        entries.append({
            'role': role,
            'source_uri': uri,
            'snapshot_path': str(path),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            **({'environment_version': version} if version is not None else {}),
        })
        manifest_path.write_text(
            json.dumps(entries, ensure_ascii=False, indent=2), encoding='utf-8'
        )

    def _snapshot_inputs(self, request: Any, work_dir: Path) -> Path:
        snapshot_root = work_dir / 'inputs'
        snapshot_root.mkdir(parents=True, exist_ok=True)
        references = self._input_references(request)
        entries = [
            entry
            for index, (role, reference) in enumerate(references, start=1)
            for entry in self._snapshot_reference(
                role, self.resolver.resolve(reference), snapshot_root / str(index)
            )
        ]
        path = work_dir / 'source-manifest.json'
        path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding='utf-8')
        return path

    @staticmethod
    def _input_references(request: Any) -> list[tuple[str, Any]]:
        documents = [
            (document.type.value, document.artifact)
            for document in request.source_documents
        ]
        if not documents:
            documents.append(('requirements', request.requirements))
        return documents

    @staticmethod
    def _snapshot_reference(role: str, source: Path, target: Path) -> list[dict]:
        paths = [source] if source.is_file() else [
            path for path in sorted(source.rglob('*')) if path.is_file()
        ]
        entries = []
        for path in paths:
            relative = Path(path.name) if source.is_file() else path.relative_to(source)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
            entries.append({
                'role': role,
                'source_path': str(path),
                'snapshot_path': str(destination),
                'sha256': hashlib.sha256(destination.read_bytes()).hexdigest(),
            })
        return entries

    @staticmethod
    def _remove_duplicates(
        existing: list[dict[str, Any]], additional: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        names = {str(testcase.get('name', '')) for testcase in existing}
        return [
            testcase for testcase in additional
            if testcase.get('name') and str(testcase['name']) not in names
        ]

    @staticmethod
    def append_failure_interpretation(
        execution_path: Path, judgment_path: Path
    ) -> None:
        results = json.loads(execution_path.read_text(encoding='utf-8'))
        failures = GenerationPipeline._failure_results(results)
        if not failures:
            return
        prompt = FAILURE_PROMPT.format(
            results=json.dumps(failures, ensure_ascii=False, indent=2)
        )
        response = Client('gpt-6-luna').chat.create(prompt)
        judgments = json.loads(judgment_path.read_text(encoding='utf-8'))
        judgments.append({'failure_interpretation': response.content})
        judgment_path.write_text(
            json.dumps(judgments, ensure_ascii=False, indent=2), encoding='utf-8'
        )

    @staticmethod
    def _failure_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        failures = []
        for item in results:
            scenarios = (item.get('result') or {}).get('scenarios')
            if scenarios is not None:
                failures.extend(
                    scenario for scenario in scenarios
                    if str(scenario.get('status')).lower() not in {'pass', 'passed'}
                )
            elif str(item.get('status')).lower() not in {'pass', 'passed'}:
                failures.append(item)
        return failures

    @staticmethod
    def _load_requirements(path: Path) -> str:
        if path.suffix.lower() != '.pdf':
            return path.read_text(encoding='utf-8')
        upload = UploadFile(file=BytesIO(path.read_bytes()), filename=path.name)
        requirements = parse_pdf([upload])
        return '\n'.join(GenerationPipeline._render_requirements(requirements.items))

    @staticmethod
    def _render_requirements(items: list[Requirement], depth: int = 0) -> list[str]:
        lines: list[str] = []
        for requirement in items:
            lines.append(f'{"  " * depth}- {requirement.text}')
            lines.extend(
                GenerationPipeline._render_requirements(
                    requirement.sub_requirements, depth + 1
                )
            )
        return lines

    @staticmethod
    def _write_judgments(work_dir: Path, scenarios: list[dict[str, Any]]) -> Path:
        judgments = [
            {'scenario': item['summary'], 'reason': item['viewpoints']}
            for item in scenarios
        ]
        path = work_dir / 'llm-judgments.json'
        path.write_text(
            json.dumps(judgments, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        return path


@dataclass(frozen=True)
class EnvironmentConfig:
    id: str
    name: str
    backend: str = 'command'
    command: list[str] | None = None
    url: str | None = None
    resource_url: str | None = None
    interface_resource_uri: str = 'pot-sim://docs/test-case-rules'
    contract_resource_uri: str | None = None
    base_revision: str = 'baseline'
    max_rounds: int = 3
    poll_interval_seconds: float = 0.5
    timeout_seconds: float = 300.0
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.backend == 'command' and not self.command:
            raise ValueError(f'command 環境には command が必要です: {self.id}')
        if self.backend == 'ai-gen-test' and not self.url:
            raise ValueError(f'ai-gen-test 環境には url が必要です: {self.id}')
        if self.backend == 'mcp-contract' and not all([self.url, self.contract_resource_uri]):
            raise ValueError(f'mcp-contract 環境には url と contract_resource_uri が必要です: {self.id}')
        if not self.resource_url and not self.url:
            raise ValueError(f'テスト環境には resource_url または url が必要です: {self.id}')
        if self.backend not in {'command', 'ai-gen-test', 'mcp-contract'}:
            raise ValueError(f'未対応の環境 backend です: {self.backend}')
        if self.max_rounds < 1:
            raise ValueError('max_rounds は1以上である必要があります')


class EnvironmentRegistry:
    def __init__(self, config_path: Path, repository: VerificationRepository):
        self.repository = repository
        self.environments = self._load(config_path)

    @staticmethod
    def _load(path: Path) -> dict[str, EnvironmentConfig]:
        if not path.exists():
            return {}
        data = tomllib.loads(path.read_text(encoding='utf-8'))
        configs = [EnvironmentConfig(**item) for item in data.get('environments', [])]
        return {config.id: config for config in configs}

    def get(self, environment_id: str) -> EnvironmentConfig:
        config = self.environments.get(environment_id)
        if not config or not config.enabled:
            raise KeyError(environment_id)
        return config

    def list(self) -> list[TestEnvironment]:
        return [self._to_model(config) for config in self.environments.values()]

    def _to_model(self, config: EnvironmentConfig) -> TestEnvironment:
        if not config.enabled:
            state = TestEnvironmentState.UNAVAILABLE
        elif self.repository.environment_in_use(config.id):
            state = TestEnvironmentState.IN_USE
        else:
            state = TestEnvironmentState.AVAILABLE
        return TestEnvironment(id=config.id, name=config.name, state=state)


class CommandTestRunner:
    def __init__(self, resolver: ArtifactResolver):
        self.resolver = resolver

    def run(
        self,
        config: EnvironmentConfig,
        product: ArtifactReference,
        testcases_path: Path,
        work_dir: Path,
        progress: Callable[[int, int], None],
        canceled: Callable[[], bool],
    ) -> tuple[dict[str, Any], Path]:
        testcases = json.loads(testcases_path.read_text(encoding='utf-8'))
        product_path = self.resolver.resolve(product)
        results = self._run_all(
            config, product_path, testcases, work_dir, progress, canceled
        )
        log_path = work_dir / 'execution-log.json'
        log_path.write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8'
        )
        counts = self._count(results)
        verdict = (
            Verdict.PASS if counts.failed == 0 and counts.unable == 0 else Verdict.FAIL
        )
        return {'verdict': verdict, 'counts': counts.model_dump()}, log_path

    def _run_all(self, config, product_path, testcases, work_dir, progress, canceled):
        results = []
        total = len(testcases)
        for index, testcase in enumerate(testcases, start=1):
            if canceled():
                raise ExecutionCanceled()
            results.append(
                self._run_one(config, product_path, testcase, work_dir, index, canceled)
            )
            progress(index, total)
        return results

    def _run_one(self, config, product, testcase, work_dir, index, canceled):
        testcase_path = work_dir / f'testcase-{index}.json'
        result_path = work_dir / f'result-{index}.json'
        testcase_path.write_text(
            json.dumps(executable_testcase(testcase), ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        values = {
            'product_path': product,
            'testcase_path': testcase_path,
            'result_path': result_path,
            'work_dir': work_dir,
        }
        command = [part.format_map(values) for part in config.command or []]
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        stdout, stderr = self._wait(process, canceled)
        if process.returncode != 0 or not result_path.exists():
            return {
                'name': testcase.get('name', str(index)),
                'status': 'unable',
                'detail': stderr or stdout,
            }
        result = json.loads(result_path.read_text(encoding='utf-8'))
        result.setdefault('name', testcase.get('name', str(index)))
        return result

    @staticmethod
    def _wait(
        process: subprocess.Popen, canceled: Callable[[], bool]
    ) -> tuple[str, str]:
        while True:
            try:
                return process.communicate(timeout=0.2)
            except subprocess.TimeoutExpired:
                if canceled():
                    process.terminate()
                    process.communicate()
                    raise ExecutionCanceled()

    @staticmethod
    def _count(results: list[dict[str, Any]]) -> TestCounts:
        statuses = [str(result.get('status', 'unable')).lower() for result in results]
        return TestCounts(
            passed=statuses.count('pass'),
            failed=statuses.count('fail'),
            unable=len(statuses) - statuses.count('pass') - statuses.count('fail'),
        )
