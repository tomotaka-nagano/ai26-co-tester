from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


REQUIREMENT_KINDS = frozenset({'requirements', 'requirement_spec', 'product_spec', 'change_spec', 'other'})


class Evidence(BaseModel):
    evidence_id: str
    kind: str
    label: str
    source_path: str | None = None
    snapshot_path: str | None = None
    sha256: str | None = None
    cycle_number: int | None = None
    format: Literal['json', 'text', 'unavailable']
    content: str
    problem: str | None = None


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra='forbid')

    evidence_id: str
    pointer: str = Field(description='JSON Pointer。テキスト全体の場合は空文字')
    quote: str = Field(description='参照位置に実在する引用。文字列は原文どおり、オブジェクト・配列全体はJSON表記')


class SupportedFact(BaseModel):
    model_config = ConfigDict(extra='forbid')

    text: str
    evidence: list[EvidenceReference] = Field(min_length=1)


class ApplicationAssessment(BaseModel):
    model_config = ConfigDict(extra='forbid')

    verdict: Literal['observed_defect', 'likely_defect', 'as_expected', 'inconclusive']
    rationale: str = Field(description='要求と境界I/Oを比較した判定理由。不足する観測や時点も記載')
    environment_check: str = Field(description='環境・ケース・観測方法の影響と、除外できない要因')


class ApplicationBehavior(ApplicationAssessment):
    observed_inputs: list[SupportedFact]
    observed_outputs: list[SupportedFact]
    test_side_facts: list[SupportedFact]


class FindingDetails(BaseModel):
    model_config = ConfigDict(extra='forbid')

    title: str
    category: Literal['product', 'environment', 'testcase', 'requirement', 'unknown']
    audiences: list[Literal['product', 'environment']] = Field(min_length=1)
    priority: Literal['high', 'medium', 'low']
    priority_reason: str
    resolution: Literal['open', 'resolved', 'needs_confirmation']
    confidence: float = Field(ge=0, le=1)
    reproduction: list[str]
    expected: str
    actual: str
    hypotheses: list[str]
    missing_information: list[str]
    recommendations: list[str]
    retest: list[str]


class FeedbackFinding(FindingDetails):
    facts: list[SupportedFact] = Field(min_length=1)
    requirements: list[EvidenceReference] = Field(
        description='requirement_eligible=trueの要求資料だけを引用。シナリオ・ケース・実行ログは不可。なければ空配列',
    )
    application_behavior: ApplicationBehavior | None = None


class FeedbackAnalysis(BaseModel):
    model_config = ConfigDict(extra='forbid')

    summary: str
    findings: list[FeedbackFinding]
    unverified: list[str]


class CitationSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')

    citation_id: str = Field(description='この分割の各値に付いた引用候補IDだけを選択')


class SelectedFact(BaseModel):
    model_config = ConfigDict(extra='forbid')

    text: str
    evidence: list[CitationSelection] = Field(min_length=1)


class SelectedApplicationBehavior(ApplicationAssessment):
    observed_inputs: list[SelectedFact] = Field(description='アプリ境界で実測された入力と変化を時系列に。なければ空配列')
    observed_outputs: list[SelectedFact] = Field(description='アプリ境界で実測された出力と変化を時系列に。なければ空配列')
    test_side_facts: list[SelectedFact] = Field(description='実行条件、設定、操作指示や観測方法について引用できる事実')


class SelectedFinding(FindingDetails):
    facts: list[SelectedFact] = Field(min_length=1)
    requirements: list[CitationSelection] = Field(
        description='requirement_eligible=trueの抜粋内の候補IDだけを選択。該当する要求がなければ空配列',
    )
    application_behavior: SelectedApplicationBehavior


class SelectedAnalysis(BaseModel):
    model_config = ConfigDict(extra='forbid')

    summary: str
    findings: list[SelectedFinding]
    unverified: list[str]


class ReportSnapshot(BaseModel):
    schema_version: Literal['1'] = '1'
    verification_id: str
    captured_at: datetime
    source_updated_at: str
    source_status: str
    cycle_number: int
    product: dict[str, str | None]
    test_environment_id: str
    source_set_id: str | None
    execution_verdict: str | None
    counts: dict[str, int] | None
    approval: dict[str, str | int | None] | None
    evidence: list[Evidence]
    limitations: list[str]


class FeedbackReport(BaseModel):
    schema_version: Literal['1'] = '1'
    report_id: str
    generated_at: datetime
    model: str
    prompt_version: Literal['1', '2', '3', '4', '5'] = '5'
    snapshot_sha256: str
    snapshot: ReportSnapshot
    analysis: FeedbackAnalysis


class FeedbackReportState(BaseModel):
    report_id: str
    verification_id: str
    status: Literal['generating', 'completed', 'failed']
    created_at: datetime
    finished_at: datetime | None
    source_updated_at: str
    source_status: str
    cycle_number: int
    snapshot_sha256: str | None
    error: str | None
    progress_message: str | None = None
    stale: bool = False
