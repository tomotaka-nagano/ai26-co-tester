import json

from src.api.feedback_models import ApplicationBehavior, EvidenceReference, FeedbackFinding, FeedbackReport, SupportedFact


_APPLICATION_VERDICTS = {
    'observed_defect': 'アプリケーションの振る舞いに不具合を観測',
    'likely_defect': 'アプリケーション側の不具合の可能性が高い',
    'as_expected': '観測範囲では要求どおり',
    'inconclusive': '判定保留',
}


def render_markdown(report: FeedbackReport) -> str:
    lines = ['# 検証フィードバックレポート', '', *_overview(report), '## 分析の要約', '', report.analysis.summary, '']
    for audience, title in [('product', 'テスト対象ソフトウェアへのフィードバック'), ('environment', 'テスト環境へのフィードバック')]:
        findings = [(index, finding) for index, finding in enumerate(report.analysis.findings, 1)
                    if audience in finding.audiences and finding.category not in {'requirement', 'unknown'}]
        lines.extend(_section(title, findings))
    pending = [(index, finding) for index, finding in enumerate(report.analysis.findings, 1)
               if finding.category in {'requirement', 'unknown'}]
    lines.extend(_section('要求の曖昧さ・判断保留事項', pending))
    lines.extend(_history(report))
    lines.extend(['## 未検証事項・制約', '', *_bullets(report.analysis.unverified + report.snapshot.limitations)])
    lines.extend(_evidence_index(report))
    return '\n'.join(lines) + '\n'


def _overview(report: FeedbackReport) -> list[str]:
    snapshot = report.snapshot
    counts = snapshot.counts
    approval = snapshot.approval
    return [
        '## 検証の概要', '',
        f'- 検証ID: `{snapshot.verification_id}` / cycle: {snapshot.cycle_number}',
        f'- レポートID: `{report.report_id}` / スキーマ版: {report.schema_version}',
        f'- 証拠固定日時: {snapshot.captured_at.isoformat()} / 生成日時: {report.generated_at.isoformat()}',
        f'- 生成時点の検証状態: {snapshot.source_status}',
        f'- テスト対象（登録情報）: {_json(snapshot.product)}',
        '- 製品コミットID・ビルド版: 記録なし（登録されたversionは上記参照。実行時コミットを保証しません）',
        f'- ソースセットID: {snapshot.source_set_id or "記録なし"}',
        f'- テスト環境ID: {snapshot.test_environment_id}',
        f'- 実行判定: {snapshot.execution_verdict or "記録なし・未完了"}',
        f'- 最終記録の件数: {_json(counts) if counts is not None else "記録なし（0件とはみなしません）"}',
        f'- 人による承認: {_json(approval) if approval else "この結果の承認記録なし（承認前または承認不要）"}',
        f'- AIモデル: {report.model} / プロンプト版: {report.prompt_version}',
        f'- 入力スナップショットSHA-256: `{report.snapshot_sha256}`', '',
        '> AIによる提案です。観測事実と原因仮説は別記しています。原因・修正内容は担当者が確認してください。', '',
    ]


def _section(title: str, findings: list[tuple[int, FeedbackFinding]]) -> list[str]:
    lines = [f'## {title}', '']
    if not findings:
        return [*lines, '該当する指摘なし。対象に問題がないことや要求の網羅を保証するものではありません。', '']
    for index, finding in findings:
        lines.extend(_finding(index, finding))
    return lines


def _finding(index: int, finding: FeedbackFinding) -> list[str]:
    lines = [
        f'### F{index:03}: {finding.title.replace(chr(10), " ")}', '',
        f'- 分類: {finding.category} / 提出先: {", ".join(finding.audiences)}',
        f'- 優先度: {finding.priority} — {finding.priority_reason}',
        f'- 状態: {finding.resolution} / 原因仮説の信頼度: {finding.confidence:.0%}', '',
        *_application_behavior(finding.application_behavior),
        '**観測事実と証拠**', '', *_cited_facts(finding.facts),
    ]
    lines.extend(['', '**関連する要求**', '', *(_reference(ref) for ref in finding.requirements)])
    if not finding.requirements:
        lines.append('要求との対応付けは未確認。')
    return [*lines, '', '**再現条件・手順**', '', *_bullets(finding.reproduction),
            '**期待動作（根拠は上記要求・事実を参照）**', '', finding.expected, '',
            '**観測された実際の動作**', '', finding.actual, '',
            '**原因の仮説（未確定）**', '', *_bullets(finding.hypotheses),
            '**不足情報・確認事項**', '', *_bullets(finding.missing_information),
            '**修正・調査の提案**', '', *_bullets(finding.recommendations),
            '**再検証条件・回帰テスト**', '', *_bullets(finding.retest)]


def _application_behavior(behavior: ApplicationBehavior | None) -> list[str]:
    if behavior is None:
        return []
    return [
        '**アプリケーション境界の入出力と切り分け**', '',
        f'- アプリケーション側の判定: {_APPLICATION_VERDICTS[behavior.verdict]}',
        f'- 判定理由: {behavior.rationale}', '',
        '観測された入力:', '', *(_cited_facts(behavior.observed_inputs) or ['- 記録なし／未確認']), '',
        '観測された出力:', '', *(_cited_facts(behavior.observed_outputs) or ['- 記録なし／未確認']), '',
        f'テスト環境・ケース側の切り分け: {behavior.environment_check}',
        *(_cited_facts(behavior.test_side_facts) or ['- 引用できるテスト側の事実なし']), '',
    ]


def _cited_facts(facts: list[SupportedFact]) -> list[str]:
    return [line for fact in facts for line in [f'- {fact.text}', *(f'  - {_reference(ref)}' for ref in fact.evidence)]]


def _reference(reference: EvidenceReference) -> str:
    quote = reference.quote.replace('\n', ' ')
    return f'`{reference.evidence_id}#{reference.pointer}` 引用: {quote}'


def _bullets(values: list[str]) -> list[str]:
    return [*[f'- {value}' for value in values], ''] if values else ['- 記載なし', '']


def _history(report: FeedbackReport) -> list[str]:
    lines = ['## 修正・再実行・承認の経緯（記録値）', '']
    for evidence in report.snapshot.evidence:
        if evidence.kind in {'rounds', 'revisions', 'approvals'} and evidence.format == 'json':
            lines.extend([f'### {evidence.label}', '', '```json', evidence.content, '```', ''])
    lines.extend(['ケース変更後の成功だけでは、製品不具合が解消したとは判断しません。', ''])
    return lines


def _evidence_index(report: FeedbackReport) -> list[str]:
    lines = ['## 証拠一覧', '', '参照先の内容は同時に出力するJSONの snapshot.evidence に収録しています。', '']
    for evidence in report.snapshot.evidence:
        lines.extend([f'### {evidence.evidence_id}: {evidence.label}', '',
                      f'- 種別: {evidence.kind} / cycle: {evidence.cycle_number or "検証全体"}',
                      f'- 元記録: {evidence.source_path or "データベースの記録"}',
                      f'- SHA-256（元ファイル）: {evidence.sha256 or "該当なし"}',
                      f'- 取得上の問題: {evidence.problem or "なし"}', ''])
    return lines


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)
