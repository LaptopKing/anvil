"""SQLite queue and proposal store for Anvil."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

STAGES = ("demand", "build", "content", "iterate")
PIPELINES: dict[str, tuple[str, ...]] = {
    "feature": ("build", "iterate"),
    "product": ("demand", "build", "content", "iterate"),
}


@dataclass(frozen=True)
class Job:
    id: int
    idea: str
    stage: str
    status: str
    work_dir: str
    last_output: str
    created_at: str
    updated_at: str
    progress_message_id: int | None = None
    pipeline: str = "feature"


@dataclass(frozen=True)
class Proposal:
    id: int
    project_dir: str
    title: str
    rationale: str
    proposed_change: str
    status: str
    created_at: str
    updated_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class QueueDB:
    """Persistent SQLite store for queued ideas and autonomous improvement proposals."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idea TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    status TEXT NOT NULL,
                    work_dir TEXT NOT NULL,
                    last_output TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    progress_message_id INTEGER,
                    pipeline TEXT NOT NULL DEFAULT 'feature'
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "progress_message_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN progress_message_id INTEGER")
            if "pipeline" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN pipeline TEXT NOT NULL DEFAULT 'product'")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_dir TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    proposed_change TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            idea=row["idea"],
            stage=row["stage"],
            status=row["status"],
            work_dir=row["work_dir"],
            last_output=row["last_output"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            progress_message_id=row["progress_message_id"],
            pipeline=row["pipeline"],
        )

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> Proposal:
        return Proposal(
            id=row["id"],
            project_dir=row["project_dir"],
            title=row["title"],
            rationale=row["rationale"],
            proposed_change=row["proposed_change"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def enqueue(
        self,
        idea: str,
        work_dir: str,
        stage: str | None = None,
        pipeline: str = "feature",
    ) -> Job:
        if pipeline not in PIPELINES:
            raise ValueError(f"Unknown pipeline: {pipeline}")
        stages = PIPELINES[pipeline]
        chosen_stage = stage if stage is not None else stages[0]
        if chosen_stage not in stages:
            raise ValueError(f"Stage '{chosen_stage}' not in pipeline '{pipeline}'")
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (idea, stage, status, work_dir, last_output, created_at, updated_at, pipeline)
                VALUES (?, ?, 'queued', ?, '', ?, ?, ?)
                """,
                (idea.strip(), chosen_stage, work_dir, now, now, pipeline),
            )
            job_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def get(self, job_id: int) -> Job | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def claim_next_queued(self) -> Job | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            now = _now()
            conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._row_to_job(updated)

    def set_progress_message_id(self, job_id: int, message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET progress_message_id = ?, updated_at = ? WHERE id = ?",
                (message_id, _now(), job_id),
            )

    def mark_awaiting_approval(self, job_id: int, output: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'awaiting_approval', last_output = ?, updated_at = ?
                WHERE id = ?
                """,
                (output, _now(), job_id),
            )

    def mark_failed(self, job_id: int, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', last_output = ?, updated_at = ?
                WHERE id = ?
                """,
                (error, _now(), job_id),
            )

    def approve(self, job_id: int) -> Job | None:
        job = self.get(job_id)
        if not job or job.status != "awaiting_approval":
            return None

        stages = PIPELINES.get(job.pipeline, STAGES)
        idx = stages.index(job.stage)
        if idx + 1 >= len(stages):
            next_stage = job.stage
            next_status = "done"
        else:
            next_stage = stages[idx + 1]
            next_status = "queued"

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET stage = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_stage, next_status, _now(), job_id),
            )
        return self.get(job_id)

    def reject(self, job_id: int, reason: str = "") -> Job | None:
        job = self.get(job_id)
        if not job or job.status != "awaiting_approval":
            return None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'rejected', last_output = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason or job.last_output, _now(), job_id),
            )
        return self.get(job_id)

    def create_proposal(
        self,
        project_dir: str,
        title: str,
        rationale: str,
        proposed_change: str,
    ) -> Proposal:
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO proposals (project_dir, title, rationale, proposed_change, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                """,
                (project_dir, title.strip(), rationale.strip(), proposed_change.strip(), now, now),
            )
            prop_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (prop_id,)).fetchone()
        return self._row_to_proposal(row)

    def get_proposal(self, proposal_id: int) -> Proposal | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        return self._row_to_proposal(row) if row else None

    def approve_proposal(self, proposal_id: int) -> tuple[Proposal, Job] | None:
        prop = self.get_proposal(proposal_id)
        if not prop or prop.status != "pending":
            return None
        with self._connect() as conn:
            conn.execute(
                "UPDATE proposals SET status = 'approved', updated_at = ? WHERE id = ?",
                (_now(), proposal_id),
            )
        job = self.enqueue(
            idea=f"[Proposal #{prop.id}] {prop.title}: {prop.proposed_change}",
            work_dir=prop.project_dir,
            stage="iterate",
            pipeline="feature",
        )
        updated_prop = self.get_proposal(proposal_id)
        assert updated_prop is not None
        return updated_prop, job

    def reject_proposal(self, proposal_id: int) -> Proposal | None:
        prop = self.get_proposal(proposal_id)
        if not prop or prop.status != "pending":
            return None
        with self._connect() as conn:
            conn.execute(
                "UPDATE proposals SET status = 'rejected', updated_at = ? WHERE id = ?",
                (_now(), proposal_id),
            )
        return self.get_proposal(proposal_id)
