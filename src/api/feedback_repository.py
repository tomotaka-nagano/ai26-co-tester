import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from src.api.errors import ConflictError, NotFoundError
from src.api.feedback_models import FeedbackReportState


class FeedbackRepository:
    def __init__(self, database_path: Path):
        self.database_path = database_path
        with self._connect() as connection:
            connection.execute(_CREATE_TABLE)
            connection.execute(_ACTIVE_INDEX)
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(feedback_reports)')}
            if 'progress_message' not in columns:
                connection.execute('ALTER TABLE feedback_reports ADD COLUMN progress_message TEXT')
            connection.execute(
                "UPDATE feedback_reports SET status = 'failed', error = ?, finished_at = ? "
                "WHERE status = 'generating'",
                ('サーバー再起動によりレポート生成が中断されました。再生成してください。', _now()),
            )

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create(self, row: dict) -> FeedbackReportState:
        values = (str(uuid4()), row['id'], _now(), row['updated_at'], row['status'], row['cycle_number'])
        try:
            with self._connect() as connection:
                connection.execute(_INSERT, values)
        except sqlite3.IntegrityError as error:
            raise ConflictError('この検証のレポートを生成中です') from error
        return self.get(row['id'], values[0])

    def get(self, verification_id: str, report_id: str) -> FeedbackReportState:
        with self._connect() as connection:
            row = connection.execute(
                'SELECT * FROM feedback_reports WHERE verification_id = ? AND report_id = ?',
                (verification_id, report_id),
            ).fetchone()
        if row is None:
            raise NotFoundError('レポートが見つかりません')
        return FeedbackReportState.model_validate(dict(row))

    def list(self, verification_id: str) -> list[FeedbackReportState]:
        with self._connect() as connection:
            rows = connection.execute(
                'SELECT * FROM feedback_reports WHERE verification_id = ? ORDER BY created_at DESC, report_id',
                (verification_id,),
            ).fetchall()
        return [FeedbackReportState.model_validate(dict(row)) for row in rows]

    def record_snapshot(self, report_id: str, digest: str) -> None:
        with self._connect() as connection:
            connection.execute(
                'UPDATE feedback_reports SET snapshot_sha256 = ? WHERE report_id = ?', (digest, report_id)
            )

    def finish(self, report_id: str, error: str | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                'UPDATE feedback_reports SET status = ?, error = ?, finished_at = ?, progress_message = ? '
                'WHERE report_id = ?',
                ('failed' if error else 'completed', error, _now(),
                 'レポート生成に失敗しました' if error else 'レポートを生成しました', report_id),
            )

    def progress(self, report_id: str, message: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE feedback_reports SET progress_message = ? WHERE report_id = ? AND status = 'generating'",
                (message, report_id),
            )


def _now() -> str:
    return datetime.now(UTC).isoformat()


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS feedback_reports (
    report_id TEXT PRIMARY KEY,
    verification_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    source_updated_at TEXT NOT NULL,
    source_status TEXT NOT NULL,
    cycle_number INTEGER NOT NULL,
    snapshot_sha256 TEXT,
    error TEXT,
    progress_message TEXT,
    FOREIGN KEY (verification_id) REFERENCES verifications(id)
)
"""

_ACTIVE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS feedback_reports_active
ON feedback_reports(verification_id) WHERE status = 'generating'
"""

_INSERT = """
INSERT INTO feedback_reports (
    report_id, verification_id, status, created_at, source_updated_at, source_status, cycle_number
) VALUES (?, ?, 'generating', ?, ?, ?, ?)
"""
