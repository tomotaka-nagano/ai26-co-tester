from __future__ import annotations
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


TRACEABILITY_FIELDS = {'testcase_id', 'scenario_id', 'viewpoint_ids'}


def executable_testcase(testcase: dict) -> dict:
    if 'payload' in testcase:
        return testcase['payload']
    executable = {
        key: value for key, value in testcase.items()
        if key not in TRACEABILITY_FIELDS
    }
    return _without_none(executable)


def _without_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_none(item) for item in value]
    return value


class Testcases(BaseModel):

    items: list[Testcase]


class Assertion(BaseModel):

    field: str = Field(description='検証対象のフィールド名')
    op: str = Field(description='比較演算子 (==, !=, >, <, >=, <=, in_range)')
    expected: int | float | str | bool | list[float] = Field(description='期待値')


class Action(BaseModel):

    type: str = Field(description='アクション種別')
    value: int | float | None = Field(default=None, description='アクションの値 (該当する場合)')
    temperature: float | None = Field(default=None, description='温度指定 (該当する場合)')
    target: str | None = Field(default=None, description='故障注入対象 (該当する場合)')
    mode: str | None = Field(default=None, description='故障注入モード (該当する場合)')


class Condition(BaseModel):

    field: str = Field(description='監視するフィールド名')
    op: str = Field(description='比較演算子')
    value: int | float | str | bool | list[float] = Field(description='期待値')


class Trigger(BaseModel):

    type: Literal['time', 'wait']
    seconds: float | None = Field(default=None, description='発火する経過時間')
    condition: Condition | None = Field(default=None, description='待機条件')

    @model_validator(mode='after')
    def validate_trigger(self) -> Trigger:
        if self.type == 'time' and self.seconds is None:
            raise ValueError('timeトリガーにはsecondsが必要です')
        if self.type == 'wait' and self.condition is None:
            raise ValueError('waitトリガーにはconditionが必要です')
        self.condition = None if self.type == 'time' else self.condition
        self.seconds = None if self.type == 'wait' else self.seconds
        return self


class Step(BaseModel):

    description: str = Field(description='ステップの説明')
    trigger: Trigger = Field(description='ステップのトリガー')
    actions: list[Action] = Field(default_factory=list, description='実行するアクションのリスト')
    assertions: list[Assertion] = Field(default_factory=list, description='検証するアサーションのリスト')


class Setup(BaseModel):

    water_ml: float = Field(default=0, description='初期水量 (ml)')
    water_temperature: float = Field(default=25.0, description='初期水温 (℃)')
    lid_closed: bool = Field(default=False, description='蓋の初期状態')


class Testcase(BaseModel):

    testcase_id: str = Field(default_factory=lambda: str(uuid4()), description='安定テストケースID')
    scenario_id: str | None = Field(default=None, description='親シナリオID')
    viewpoint_ids: list[str] = Field(default_factory=list, description='対応する観点ID')
    name: str = Field(description='テストケースの識別名')
    description: str = Field(default='', description='テストケースの説明')
    speed: int = Field(default=5, description='シミュレーション速度倍率')
    timeout: int = Field(default=30, description='タイムアウト秒数')
    setup: Setup = Field(default_factory=Setup, description='初期状態')
    steps: list[Step] = Field(description='テストステップの配列')
