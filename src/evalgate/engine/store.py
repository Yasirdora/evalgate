"""SQLite persistence layer for evaluation runs and case traces."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from evalgate.domain.models import EvaluationRun, RunSummary


class SQLiteRunStore:
    """Thread-safe SQLite repository storing evaluation summaries and full traces."""

    def __init__(self, db_path: str | Path = "evalgate.db") -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS evaluation_runs (
                    run_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    provider_name TEXT NOT NULL,
                    model_profile TEXT NOT NULL,
                    dataset_name TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    run_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_evaluation_runs_created_at
                ON evaluation_runs (created_at DESC)
                """
            )

    def save_run(self, run: EvaluationRun) -> None:
        """Persist a completed EvaluationRun."""
        summary = run.summary
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO evaluation_runs (
                    run_id, created_at, provider_name, model_profile,
                    dataset_name, summary_json, run_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    summary.run_id,
                    summary.created_at.isoformat(),
                    summary.provider_name,
                    summary.model_profile,
                    summary.dataset_name,
                    summary.model_dump_json(),
                    run.model_dump_json(),
                ),
            )

    def list_runs(self, limit: int = 50) -> list[RunSummary]:
        """List recent run summaries ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT summary_json
                FROM evaluation_runs
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [RunSummary.model_validate_json(row["summary_json"]) for row in rows]

    def get_run(self, run_id: str) -> EvaluationRun | None:
        """Fetch a full EvaluationRun including per-case traces by run_id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_json FROM evaluation_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return EvaluationRun.model_validate_json(row["run_json"])

    def delete_run(self, run_id: str) -> bool:
        """Delete a stored run by ID. Returns True if a row was removed."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM evaluation_runs WHERE run_id = ?",
                (run_id,),
            )
            return cursor.rowcount > 0
