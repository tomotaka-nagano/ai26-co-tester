import hashlib
import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTContainer, LTText
from pdfminer.pdfexceptions import PDFException

from src.api.feedback_models import Evidence, ReportSnapshot
from src.api.repository import VerificationRepository


class EvidenceCollector:
    def __init__(self, repository: VerificationRepository, job_root: Path, destination: Path):
        self.repository = repository
        self.job_root = job_root.resolve()
        self.destination = destination
        self.evidence: list[Evidence] = []
        self.limitations: list[str] = []
        self._files: dict[Path, Evidence] = {}
        self._expected_hashes: dict[Path, str] = {}

    def collect(self, row: dict) -> ReportSnapshot:
        request = json.loads(row['request_json'])
        result = json.loads(row['result_json'] or '{}')
        self._add_json('verification', '検証時点の記録', self._verification_record(row, request))
        self._collect_history(row['id'])
        self._collect_current(row)
        self._collect_historical_inputs(row['cycle_number'])
        manifests = [item for item in self.evidence if item.kind == 'manifest' and item.format == 'json']
        for manifest in manifests:
            self._collect_sources(json.loads(manifest.content))
        approval = result.get('approval')
        return ReportSnapshot(
            verification_id=row['id'], captured_at=datetime.now(UTC),
            source_updated_at=row['updated_at'], source_status=row['status'], cycle_number=row['cycle_number'],
            product=request['product'], test_environment_id=request['test_environment_id'],
            source_set_id=row.get('source_set_id'), execution_verdict=result.get('verdict'),
            counts=result.get('counts'), approval=approval, evidence=self.evidence,
            limitations=[*self.limitations, *_LIMITATIONS],
        )

    @staticmethod
    def _verification_record(row: dict, request: dict) -> dict:
        names = ('id', 'status', 'cycle_number', 'created_at', 'updated_at', 'error', 'source_set_id')
        return {
            **{name: row.get(name) for name in names},
            'product': request['product'], 'test_environment_id': request['test_environment_id'],
            'source_documents': request.get('source_documents', []),
            'error_details': json.loads(row.get('error_details_json') or 'null'),
            'result': json.loads(row['result_json'] or 'null'),
        }

    def _add_json(self, kind: str, label: str, value: object) -> None:
        self.evidence.append(Evidence(
            evidence_id=f'E{len(self.evidence) + 1:04}', kind=kind, label=label,
            format='json', content=json.dumps(value, ensure_ascii=False, indent=2, default=str),
        ))

    def _collect_history(self, verification_id: str) -> None:
        revisions = self.repository.testcase_revisions(verification_id)
        rounds = self.repository.execution_rounds(verification_id)
        self._expected_hashes = {Path(item['path']).resolve(): item['sha256'] for item in revisions}
        self._add_json('revisions', 'ケース改訂履歴（cycleは保存先から識別）', self._tag_cycles(revisions, 'path'))
        self._add_json('rounds', '実行履歴（件数は各実行の記録値）', self._tag_cycles(rounds, 'log_path'))
        self._add_json('analyses', '既存AI分析（確定事実ではない）', self.repository.result_analyses(verification_id))
        self._add_json('approvals', '承認履歴（検証全体）', self.repository.approval_events(verification_id))
        for item in revisions:
            self._add_file(Path(item['path']), 'testcases', f'ケース版 {item["revision"]}')
        for item in rounds:
            self._add_file(Path(item['log_path']), 'execution', f'実行ラウンド {item["round_number"]}')

    def _tag_cycles(self, records: list[dict], path_field: str) -> list[dict]:
        return [{**record, 'cycle_number': self._cycle(Path(record[path_field]))} for record in records]

    def _cycle(self, path: Path) -> int | None:
        if not path.resolve().is_relative_to(self.job_root):
            return None
        relative = path.resolve().relative_to(self.job_root)
        first = relative.parts[0] if relative.parts else ''
        return int(first[6:]) if first.startswith('cycle-') and first[6:].isdigit() else 1

    def _collect_current(self, row: dict) -> None:
        current = self.job_root if row['cycle_number'] == 1 else self.job_root / f'cycle-{row["cycle_number"]}'
        paths = json.loads(row['artifacts_json'] or '{}')
        for field, kind, filename in _CURRENT_FILES:
            recorded = paths.get(field)
            matches = recorded and self._cycle(Path(recorded)) == row['cycle_number']
            path = Path(recorded) if matches else current / filename
            self._add_file(path, kind, filename)
        for pattern, kind in _PARTIAL_FILES:
            for path in sorted(current.glob(pattern)):
                self._add_file(path, kind, path.name)

    def _collect_historical_inputs(self, current_cycle: int) -> None:
        roots = [self.job_root, *sorted(self.job_root.glob('cycle-*'))]
        for root in roots:
            cycle = self._cycle(root)
            if cycle is None or cycle >= current_cycle or not root.is_dir():
                continue
            for _, kind, filename in _CURRENT_FILES:
                if kind in {'manifest', 'scenarios', 'environment_contract', 'test_case_rules'}:
                    self._add_file(root / filename, kind, f'cycle {cycle}: {filename}')

    def _collect_sources(self, manifest: object) -> None:
        if not isinstance(manifest, list):
            self.limitations.append('入力マニフェストが配列ではないため、要求資料を収集できません')
            return
        for entry in manifest:
            if not isinstance(entry, dict) or not entry.get('snapshot_path'):
                self.limitations.append('入力マニフェストにスナップショットパスのない項目があります')
                continue
            path = Path(entry['snapshot_path']).resolve()
            if entry.get('sha256'):
                self._expected_hashes[path] = entry['sha256']
            label = str(entry.get('source_path') or entry.get('source_uri') or path.name)
            self._add_file(path, entry.get('role', 'source'), label)

    def _add_file(self, path: Path, kind: str, label: str) -> None:
        path = path.resolve()
        if path in self._files:
            self._verify_existing(path)
            return
        evidence = Evidence(
            evidence_id=f'E{len(self.evidence) + 1:04}', kind=kind, label=label,
            source_path=str(path), cycle_number=self._cycle(path), format='unavailable', content='',
        )
        self.evidence.append(evidence)
        self._files[path] = evidence
        self._capture_file(path, evidence)

    def _verify_existing(self, path: Path) -> None:
        evidence = self._files[path]
        expected = self._expected_hashes.get(path)
        if expected and evidence.sha256 and expected.lower() != evidence.sha256:
            self._unavailable(evidence, '保存済みハッシュと一致しません。分析根拠には使用しません')

    def _capture_file(self, path: Path, evidence: Evidence) -> None:
        if not path.is_relative_to(self.job_root):
            self._unavailable(evidence, '検証フォルダー外のファイルは収集しません')
            return
        try:
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, PermissionError) as error:
            self._unavailable(evidence, f'ファイルを取得できません: {error}')
            return
        evidence.sha256 = hashlib.sha256(data).hexdigest()
        relative = Path('inputs') / f'{evidence.evidence_id}{path.suffix}'
        target = self.destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        evidence.snapshot_path = str(relative)
        self._verify_existing(path)
        if not evidence.problem:
            self._extract(data, path.suffix.lower(), evidence)

    def _extract(self, data: bytes, suffix: str, evidence: Evidence) -> None:
        try:
            if suffix == '.pdf':
                pages = [{'page': number, 'text': _layout_text(page)}
                         for number, page in enumerate(extract_pages(BytesIO(data)), start=1)]
                if not any(page['text'].strip() for page in pages):
                    raise ValueError('PDFから文字を抽出できません。画像PDFのOCRには対応していません')
                evidence.format, evidence.content = 'json', json.dumps({'pages': pages}, ensure_ascii=False)
            else:
                evidence.content = data.decode('utf-8-sig')
                evidence.format = 'json' if suffix == '.json' else 'text'
                if evidence.format == 'json':
                    json.loads(evidence.content)
        except (UnicodeError, ValueError, PDFException) as error:
            self._unavailable(evidence, f'内容を読み取れません: {error}')

    def _unavailable(self, evidence: Evidence, problem: str) -> None:
        evidence.format, evidence.content, evidence.problem = 'unavailable', '', problem
        self.limitations.append(f'{evidence.evidence_id} {evidence.label}: {problem}')


def _layout_text(layout: LTContainer) -> str:
    return ''.join(
        item.get_text() if isinstance(item, LTText) else _layout_text(item)
        for item in layout if isinstance(item, (LTText, LTContainer))
    )


_CURRENT_FILES = [
    ('source_manifest_path', 'manifest', 'source-manifest.json'),
    ('scenarios_path', 'scenarios', 'scenarios.json'),
    ('testcases_path', 'testcases', 'testcases.json'),
    ('execution_log_path', 'execution', 'execution-log.json'),
    ('agent_decision_log_path', 'decisions', 'agent-decisions.json'),
    ('llm_judgment_log_path', 'judgments', 'llm-judgments.json'),
    ('result_analysis_log_path', 'analyses', 'result-analyses.json'),
    ('environment_contract_path', 'environment_contract', 'inputs/environment-contract.json'),
    ('interface_path', 'test_case_rules', 'inputs/mcp-interface.md'),
]

_PARTIAL_FILES = [
    ('testcase-validation-attempt-*.json', 'validation'),
    ('testcases-generation-progress.json', 'generation_progress'),
    ('execution-log-round-*.json', 'execution'),
    ('inputs/legacy-environment.json', 'environment_contract_legacy'),
]

_LIMITATIONS = [
    '要求との対応付けは引用できた範囲のみ。網羅率や未記録の実際値は推定しません。',
    'ソースコードは解析対象外です。コミットID・ビルド版が検証記録にない場合は記録なしとして扱います。',
    '過去のAI分析は参考情報です。原因の断定や製品不具合の解消には独立した根拠が必要です。',
]
