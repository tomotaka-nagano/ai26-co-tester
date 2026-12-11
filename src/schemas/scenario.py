from __future__ import annotations
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints, model_validator


NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RequirementQuestion(BaseModel):
    kind: Literal['ambiguity', 'contradiction']
    requirement: NonBlankText = Field(description='対象の要求ID、章節、または該当する記述')
    question: NonBlankText = Field(description='ユーザーが判断すべき具体的な質問')
    options: list[NonBlankText] = Field(description='相互に区別できる回答案')


class Scenarios(BaseModel):

    items: list[Scenario]
    questions: list[RequirementQuestion] = Field(default_factory=list)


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
    questions: list[RequirementQuestion] = Field(default_factory=list)
