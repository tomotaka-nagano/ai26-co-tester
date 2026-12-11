import json
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from exmgai import Client
from openai import APIConnectionError, APITimeoutError
from src.schemas.scenario import Scenario
from src.schemas.environment import GeneratedCases


GENERATION_TIMEOUT_SECONDS = 120.0
GENERATION_RETRY_LIMIT = 2
GENERATION_DEADLINE_SECONDS = 15 * 60


BOUNDARY_OBSERVATION_INSTRUCTIONS = """\
- 不具合をテスト対象側とテスト環境側で切り分けるため、I/F資料で観測できる対象境界の信号を使用してください。
- 同じテストケース実行の操作前後に、対象が実際に受け取った入力と対象が実際に出した出力を観測する手順を組み込んでください。
- 要求に沿って観測時点を決め、環境で対応するアサーション・観測機能を使い、信号名・時点・実際値を実行結果に残せるようにしてください。
- 操作指示・シミュレータの設定値・期待値は対象境界の実測値として扱わないでください。
- 観測できない信号や未対応の観測点を捏造しないでください。観測可能な側は残し、仕様が許す説明欄に観測の制約を記載してください。
- 環境が対応する場合は、最初の判定がNGでも切り分けに必要な後続の観測を失わない手順にしてください。"""

_PRESERVE_BOUNDARY_OBSERVATIONS = """\
- 修正の影響を受けない境界観測を維持してください。修正が必要な観測は、対象境界で実測できるI/F仕様上の方法で置き換えてください。
- 未対応の信号や観測点を追加せず、操作指示や期待値を対象境界の観測の代わりにしないでください。"""


class TestcaseGenerationError(Exception):
    def __init__(
        self, scenario_number: int, cause: Exception, attempts: int, retryable: bool
    ):
        message = f'シナリオ{scenario_number}のテストケース生成が{attempts}回失敗しました'
        super().__init__(message)
        self.code = 'TESTCASE_GENERATION_FAILED'
        self.message = message
        self.retryable = retryable
        self.details = {
            'scenario_number': scenario_number,
            'attempts': attempts,
            'reason': str(cause),
        }


class TestcaseGenerationTimeout(TimeoutError):
    code = 'TESTCASE_GENERATION_TIMEOUT'
    message = 'テストケース生成が15分の上限を超えました'
    retryable = True
    details = None


CREATE_PROMPT = """\
あなたはテストエンジニアです。
以下のテストシナリオとインターフェース資料に基づき、シミュレータに投入可能な具体的なテストケースを生成してください。

## 指示
- テストシナリオの summary と viewpoints を網羅するテストケースを作成してください。
- 各 viewpoint に対して、1つ以上のテストケースを作成してください。
- 各テストケースの viewpoint_ids には、対応するテストシナリオの観点IDを設定してください。
- テストケースはインターフェース資料に記載された構造・フィールド・値の仕様に厳密に準拠してください。
- 環境の仕様に従った具体的な値と型を設定してください。
- 境界値や異常系も viewpoints に含まれている場合は適切にテストケース化してください。
{boundary_observation}
- itemsの各要素はname、payload_json、追跡用IDを持ち、payload_jsonに環境固有の1ケースをJSON文字列で格納してください。
- 各payload_jsonは単一のJSONオブジェクトだけを含めてください。複数ケースはitemsの別々の要素に分けてください。
- payload_jsonに追跡用メタデータを混入させず、配列要素の型やnullを仕様どおり保持してください。
- JSON 以外のテキストは出力しないでください。

# テストシナリオ
{scenario}

# インターフェース資料
{api_doc}
"""


DESCRIBE_PROMPT = """\
あなたはテストエンジニアです。
以下のテストシナリオ、テストケース (JSON)、およびインターフェース資料に基づき、人間が理解可能なテストケースの記述を Markdown 形式で作成してください。

## 指示
- テストシナリオとの対応関係が明確にわかるように、シナリオ番号・概要を見出しとして含めてください。
- 各テストケースについて以下を記述してください:
  - テストケース名
  - 目的 (どの検証観点に対応するか)
  - 前提条件 (初期状態の内容を自然言語で記述、具体的な数値を含む)
  - 操作手順 (各ステップの操作を自然言語で記述、タイミング・具体的な値を含む)
  - 期待結果 (検証内容を自然言語で記述、定量的な判断基準を含む)
- ケースに記載された境界観測の信号・時点と、観測できない箇所を区別して示してください。記載がなければ補わないでください。
- 定量的な操作・判断基準 (温度、水量、時間、on/off 等) は省略せず明記してください。
- 出力は Markdown テキストのみとし、コードブロックで囲まないでください。

# テストシナリオ
{scenario}

# テストケース (JSON)
{testcases}

# インターフェース資料
{api_doc}
"""


REPAIR_PROMPT = """\
あなたはシミュレーション用テストケースを修正するテストエンジニアです。
原因分析に基づき、誤りのあるテストケースだけを修正してください。

## 指示
- 全テストケースを含む修正後の完全な一覧を返してください。
- 原因分析で影響対象とされていないケースは変更しないでください。
- インターフェース資料に記載された構造、フィールド、値に厳密に準拠してください。
- 製品不具合を隠すために期待値を実行結果へ合わせてはなりません。
{preserve_boundary_observations}

# 現在のテストケース
{testcases}

# 原因分析
{analysis}

# インターフェース資料
{api_doc}
"""


VALIDATION_REPAIR_PROMPT = """\
あなたはシミュレーション用テストケースを修正するテストエンジニアです。
MCPスキーマ検証エラーに基づき、不正な項目だけを修正してください。

## 指示
- 全テストケースを含む修正後の完全な一覧を返してください。
- エラーに関係しないテストケースの内容は変更しないでください。
- JSONパス、受信値、エラーメッセージをすべて考慮してください。
- インターフェース資料の構造、フィールド、値に厳密に準拠してください。
{preserve_boundary_observations}

# 現在のテストケース
{testcases}

# MCPスキーマ検証エラー
{errors}

# インターフェース資料
{api_doc}
"""


class TestcaseCreator:

    def __init__(self, api_doc: str):
        if not api_doc.strip():
            raise ValueError('MCPから取得したI/F資料が空です')
        self._api_doc = api_doc
        self._api_doc += (
            '\n\n出力契約: nameは表示名、payload_jsonは環境固有の1ケースのJSONオブジェクト文字列です。'
            '追跡用IDはpayload_jsonの外に置き、修正時は既存IDを維持してください。'
        )

    def generate(
        self,
        scenario_path: str | Path,
        progress: Callable[[int, int], None] | None = None,
        canceled: Callable[[], bool] | None = None,
        checkpoint_path: Path | None = None,
    ) -> list[list[dict]]:
        """シナリオごとにテストケースを生成し、シナリオ単位のリストで返す。"""
        scenario_path = Path(scenario_path)
        scenarios = self._load_scenarios(scenario_path)

        all_groups: list[list[dict]] = []
        client = self._generation_client()
        deadline = time.monotonic() + GENERATION_DEADLINE_SECONDS
        self._notify(progress, 0, len(scenarios))

        for i, item in enumerate(scenarios, start=1):
            self._check_generation(canceled, deadline)
            scenario = Scenario.model_validate(item)
            prompt = CREATE_PROMPT.format(
                scenario=json.dumps(item, ensure_ascii=False, indent=2),
                api_doc=self._api_doc,
                boundary_observation=BOUNDARY_OBSERVATION_INSTRUCTIONS,
            )

            testcases = self._generate_scenario(
                client, prompt, canceled, deadline, i
            )
            result = [
                {
                    **testcase,
                    'testcase_id': str(uuid4()),
                    'scenario_id': scenario.scenario_id,
                    'viewpoint_ids': testcase['viewpoint_ids'] or scenario.viewpoint_ids,
                }
                for testcase in testcases
            ]
            all_groups.append(result)
            self._write_checkpoint(checkpoint_path, all_groups, i, len(scenarios))
            self._notify(progress, i, len(scenarios))

            print(f'シナリオ {i} ({scenario.summary[:30]}...) → {len(result)} テストケース生成')

        return all_groups

    @staticmethod
    def _generation_client():
        client = Client('gpt-6-luna')
        provider = getattr(client, '_provider', None)
        sdk_client = getattr(provider, '_client', None)
        if sdk_client is not None and hasattr(sdk_client, 'with_options'):
            provider._client = sdk_client.with_options(
                timeout=GENERATION_TIMEOUT_SECONDS, max_retries=0
            )
        return client

    @staticmethod
    def _generate_scenario(client, prompt, canceled, deadline, scenario_number) -> list[dict]:
        for attempt in range(GENERATION_RETRY_LIMIT + 1):
            TestcaseCreator._check_generation(canceled, deadline)
            try:
                response = client.chat.create(prompt, response_format=GeneratedCases)
                return GeneratedCases.model_validate(response.content).to_testcases()
            except Exception as error:
                retryable = TestcaseCreator._is_retryable(error)
                if not retryable or attempt == GENERATION_RETRY_LIMIT:
                    raise TestcaseGenerationError(
                        scenario_number, error, attempt + 1, retryable
                    ) from error

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        status_code = getattr(error, 'status_code', None)
        if status_code is not None:
            return status_code == 429 or status_code >= 500
        return isinstance(
            error, (TimeoutError, ConnectionError, APITimeoutError, APIConnectionError, json.JSONDecodeError)
        )

    @staticmethod
    def _check_generation(canceled, deadline):
        if canceled and canceled():
            raise RuntimeError('テストケース生成がキャンセルされました')
        if time.monotonic() >= deadline:
            raise TestcaseGenerationTimeout

    @staticmethod
    def _notify(progress, completed, total):
        if progress:
            progress(completed, total)

    @staticmethod
    def _write_checkpoint(path, groups, completed, total):
        if path is None:
            return
        payload = {'completed': completed, 'total': total, 'groups': groups}
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8'
        )

    def describe(self, scenario_path: str | Path, testcase_groups: list[list[dict]]) -> str:
        """シナリオとテストケースグループの対応からMarkdown記述を生成する。"""
        scenario_path = Path(scenario_path)
        scenarios = self._load_scenarios(scenario_path)

        md_parts: list[str] = []
        client = Client('gpt-6-luna')

        for i, (item, group) in enumerate(zip(scenarios, testcase_groups), start=1):
            scenario = Scenario.model_validate(item)
            if not group:
                continue

            prompt = DESCRIBE_PROMPT.format(
                scenario=json.dumps(item, ensure_ascii=False, indent=2),
                testcases=json.dumps(group, ensure_ascii=False, indent=2),
                api_doc=self._api_doc,
            )

            response = client.chat.create(prompt)
            md_parts.append(response.content)
            print(f'シナリオ {i} ({scenario.summary[:30]}...) → 記述生成完了')

        return '\n\n'.join(md_parts)

    def repair(
        self, testcases: list[dict], analysis: dict
    ) -> list[dict]:
        prompt = REPAIR_PROMPT.format(
            testcases=json.dumps(testcases, ensure_ascii=False, indent=2),
            analysis=json.dumps(analysis, ensure_ascii=False, indent=2),
            api_doc=self._api_doc,
            preserve_boundary_observations=_PRESERVE_BOUNDARY_OBSERVATIONS,
        )
        response = Client('gpt-6-luna').chat.create(
            prompt, response_format=GeneratedCases
        )
        items = GeneratedCases.model_validate(response.content).to_testcases()
        return self._preserve_traceability(testcases, items)

    def repair_validation_errors(
        self, testcases: list[dict], errors: list[dict]
    ) -> list[dict]:
        prompt = VALIDATION_REPAIR_PROMPT.format(
            testcases=json.dumps(testcases, ensure_ascii=False, indent=2),
            errors=json.dumps(errors, ensure_ascii=False, indent=2),
            api_doc=self._api_doc,
            preserve_boundary_observations=_PRESERVE_BOUNDARY_OBSERVATIONS,
        )
        response = Client('gpt-6-luna').chat.create(
            prompt, response_format=GeneratedCases
        )
        items = GeneratedCases.model_validate(response.content).to_testcases()
        return self._preserve_traceability(testcases, items)

    @staticmethod
    def _preserve_traceability(
        current: list[dict], repaired: list[dict]
    ) -> list[dict]:
        by_name = {item.get('name'): item for item in current}
        by_id = {item.get('testcase_id'): item for item in current if item.get('testcase_id')}
        for index, testcase in enumerate(repaired):
            previous = by_id.get(testcase.get('testcase_id')) or by_name.get(testcase.get('name'))
            if previous is None and index < len(current):
                previous = current[index]
            if previous is None:
                continue
            for field in ('testcase_id', 'scenario_id', 'viewpoint_ids'):
                if field in previous:
                    testcase[field] = previous[field]
        return repaired

    @staticmethod
    def _extract_list(data: list | dict) -> list[dict]:
        """JSON データからリスト部分を抽出する。

        配列ならそのまま、オブジェクトなら最初のリスト型の値を返す。
        """
        if isinstance(data, list):
            return data
        for v in data.values():
            if isinstance(v, list):
                return v
        return []

    def _load_scenarios(self, path: Path) -> list[dict]:
        data = json.loads(path.read_text(encoding='utf-8'))
        return self._extract_list(data)
