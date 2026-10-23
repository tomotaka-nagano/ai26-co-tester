from __future__ import annotations
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


class Scenarios(BaseModel):

    items: list[Scenario]


class Scenario(BaseModel):

    scenario_id: str = Field(default_factory=lambda: str(uuid4()), description='安定シナリオID')
    summary: str = Field(description='テストシナリオの概要 (事前に設定する条件、操作)')
    viewpoints: list[str] = Field(description='テストシナリオにおいて検証する観点のリスト')
    viewpoint_ids: list[str] = Field(default_factory=list, description='viewpointsと同順の安定観点ID')

    @model_validator(mode='after')
    def ensure_viewpoint_ids(self) -> Scenario:
        missing = len(self.viewpoints) - len(self.viewpoint_ids)
        if missing > 0:
            self.viewpoint_ids.extend(str(uuid4()) for _ in range(missing))
        elif missing < 0:
            self.viewpoint_ids = self.viewpoint_ids[:len(self.viewpoints)]
        return self


class ScenarioRefinement(BaseModel):

    reply: str = Field(description='ユーザーへの回答')
    reason: str = Field(description='変更案の理由と影響')
    scenarios: list[Scenario] = Field(description='変更後のシナリオ案')
