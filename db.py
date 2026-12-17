"""SQLite queue and proposal store for Anvil."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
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
    thread_id: int | None = None
    conversation_id: str | None = None
    effort: str = ""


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
    category: str = "improvement"
    evidence_paths: tuple[str, ...] = ()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class QueueDB:
    """Persistent SQLite store for queued ideas and autonomous improvement proposals."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            if str(self.db_path) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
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
                    pipeline TEXT NOT NULL DEFAULT 'feature',
                    thread_id INTEGER,
                    conversation_id TEXT,
                    effort TEXT NOT NULL DEFAULT ''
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
            if "thread_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN thread_id INTEGER")
            if "conversation_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN conversation_id TEXT")
            if "effort" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN effort TEXT NOT NULL DEFAULT ''")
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
                    updated_at TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'improvement',
                    evidence_paths TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            prop_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(proposals)").fetchall()
            }
            if "category" not in prop_cols:
                conn.execute(
                    "ALTER TABLE proposals ADD COLUMN category TEXT NOT NULL DEFAULT 'improvement'"
                )
            if "evidence_paths" not in prop_cols:
                conn.execute(
                    "ALTER TABLE proposals ADD COLUMN evidence_paths TEXT NOT NULL DEFAULT '[]'"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS project_scans (
                    project_dir TEXT PRIMARY KEY,
                    last_fingerprint TEXT NOT NULL DEFAULT '',
                    last_scanned_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_id ON jobs(status, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_thread_id ON jobs(thread_id, id DESC)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proposals_project_status ON proposals(project_dir, status, id DESC)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_proposals_status_id ON proposals(status, id DESC)")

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
            thread_id=row["thread_id"],
            conversation_id=row["conversation_id"],
            effort=row["effort"] or "",
        )

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> Proposal:
        raw_evidence = row["evidence_paths"] if "evidence_paths" in row.keys() else "[]"
        try:
            parsed_evidence = json.loads(raw_evidence or "[]")
            evidence = tuple(str(p) for p in parsed_evidence if isinstance(p, str) and p.strip())
        except json.JSONDecodeError:
            evidence = ()
        category = str(row["category"]) if "category" in row.keys() and row["category"] else "improvement"
        return Proposal(
            id=row["id"],
            project_dir=row["project_dir"],
            title=row["title"],
            rationale=row["rationale"],
            proposed_change=row["proposed_change"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            category=category,
            evidence_paths=evidence,
        )

    def enqueue(
        self,
        idea: str,
        work_dir: str,
        stage: str | None = None,
        pipeline: str = "feature",
        effort: str = "",
        status: str = "queued",
        thread_id: int | None = None,
        conversation_id: str | None = None,
    ) -> Job:
        if pipeline not in PIPELINES:
            raise ValueError(f"Unknown pipeline: {pipeline}")
        if status not in ("queued", "awaiting_project"):
            raise ValueError(f"Invalid initial job status: {status}")
        stages = PIPELINES[pipeline]
        chosen_stage = stage if stage is not None else stages[0]
        if chosen_stage not in stages:
            raise ValueError(f"Stage '{chosen_stage}' not in pipeline '{pipeline}'")
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    idea, stage, status, work_dir, last_output,
                    created_at, updated_at, pipeline, effort, thread_id, conversation_id
                )
                VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    idea.strip(),
                    chosen_stage,
                    status,
                    work_dir,
                    now,
                    now,
                    pipeline,
                    effort.strip(),
                    thread_id,
                    conversation_id.strip() if conversation_id else None,
                ),
            )
            job_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def get(self, job_id: int) -> Job | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def claim_next_queued(self, exclude_work_dirs: set[str] | None = None) -> Job | None:
        excluded = {d for d in (exclude_work_dirs or set()) if d}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY id ASC"
            ).fetchall()
            row = next(
                (r for r in rows if not excluded or r["work_dir"] not in excluded),
                None,
            )
            if not row:
                return None
            now = _now()
            cur = conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            updated = conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._row_to_job(updated)

    def claim_job(self, job_id: int) -> Job | None:
        """Atomically claim a specific queued job by ID."""
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, job_id),
            )
            if cur.rowcount != 1:
                return None
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(updated)

    def latest_thread_conversation_id(self, thread_id: int) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT conversation_id FROM jobs
                WHERE thread_id = ? AND conversation_id IS NOT NULL AND conversation_id != ''
                ORDER BY id DESC LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
        return str(row["conversation_id"]) if row else None

    def set_progress_message_id(self, job_id: int, message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET progress_message_id = ?, updated_at = ? WHERE id = ?",
                (message_id, _now(), job_id),
            )

    def set_thread_id(self, job_id: int, thread_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET thread_id = ?, updated_at = ? WHERE id = ?",
                (thread_id, _now(), job_id),
            )

    def set_conversation_id(self, job_id: int, conversation_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET conversation_id = ?, updated_at = ? WHERE id = ?",
                (conversation_id.strip(), _now(), job_id),
            )

    def get_by_thread(self, thread_id: int) -> Job | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return self._row_to_job(row) if row else None

    def queue_followup(self, job_id: int, followup: str) -> Job | None:
        job = self.get(job_id)
        if not job or job.status in ("queued", "running"):
            return None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET idea = ?, status = 'queued', updated_at = ?
                WHERE id = ?
                """,
                (followup.strip(), _now(), job_id),
            )
        return self.get(job_id)

    def assign_project(
        self, job_id: int, work_dir: str, idea: str | None = None
    ) -> Job | None:
        """Assign a target project directory to an awaiting_project job and queue it."""
        job = self.get(job_id)
        if not job or job.status != "awaiting_project":
            return None
        new_idea = idea.strip() if idea is not None else job.idea
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET work_dir = ?, idea = ?, status = 'queued', updated_at = ?
                WHERE id = ? AND status = 'awaiting_project'
                """,
                (work_dir, new_idea, _now(), job_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get(job_id)

    def cancel_awaiting_project(
        self, job_id: int, reason: str = "Cancelled by user."
    ) -> Job | None:
        """Cancel a job that is waiting for project selection."""
        job = self.get(job_id)
        if not job or job.status != "awaiting_project":
            return None
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'rejected', last_output = ?, updated_at = ?
                WHERE id = ? AND status = 'awaiting_project'
                """,
                (reason, _now(), job_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get(job_id)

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

    def requeue_job(self, job_id: int, reason: str = "") -> Job | None:
        """Return a job to 'queued' status without losing its stage or conversation."""
        with self._connect() as conn:
            if reason:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued', last_output = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (reason, _now(), job_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued', updated_at = ?
                    WHERE id = ?
                    """,
                    (_now(), job_id),
                )
        return self.get(job_id)

    def get_state(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM bot_state WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row else None

    def set_state(self, key: str, value: str | None) -> None:
        with self._connect() as conn:
            if value is None:
                conn.execute("DELETE FROM bot_state WHERE key = ?", (key,))
            else:
                conn.execute(
                    """
                    INSERT INTO bot_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, _now()),
                )

    def approve(self, job_id: int) -> Job | None:
        job = self.get(job_id)
        if not job or job.status != "awaiting_approval":
            return None

        stages = PIPELINES.get(job.pipeline, STAGES)
        if job.stage not in stages:
            return None
        idx = stages.index(job.stage)
        if idx + 1 >= len(stages):
            next_stage = job.stage
            next_status = "done"
        else:
            next_stage = stages[idx + 1]
            next_status = "queued"

        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET stage = ?, status = ?, updated_at = ?
                WHERE id = ? AND status = 'awaiting_approval'
                """,
                (next_stage, next_status, _now(), job_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get(job_id)

    def reject(self, job_id: int, reason: str = "") -> Job | None:
        job = self.get(job_id)
        if not job or job.status != "awaiting_approval":
            return None
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'rejected', last_output = ?, updated_at = ?
                WHERE id = ? AND status = 'awaiting_approval'
                """,
                (reason or job.last_output, _now(), job_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get(job_id)

    def create_proposal(
        self,
        project_dir: str,
        title: str,
        rationale: str,
        proposed_change: str,
        category: str = "improvement",
        evidence_paths: list[str] | tuple[str, ...] = (),
    ) -> Proposal:
        now = _now()
        clean_evidence = [str(p).strip() for p in evidence_paths if str(p).strip()]
        clean_category = category.strip() or "improvement"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO proposals (
                    project_dir, title, rationale, proposed_change, status,
                    created_at, updated_at, category, evidence_paths
                )
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    project_dir,
                    title.strip(),
                    rationale.strip(),
                    proposed_change.strip(),
                    now,
                    now,
                    clean_category,
                    json.dumps(clean_evidence),
                ),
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
        evidence_note = ""
        if prop.evidence_paths:
            refs = "\n".join(f"- {p}" for p in prop.evidence_paths)
            evidence_note = f"\n\nEvidence files (inspect these first):\n{refs}"
        idea = f"[Proposal #{prop.id} | {prop.category}] {prop.title}: {prop.proposed_change}{evidence_note}"
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE proposals SET status = 'approved', updated_at = ? WHERE id = ? AND status = 'pending'",
                (now, proposal_id),
            )
            if cur.rowcount != 1:
                return None
            job_cur = conn.execute(
                """
                INSERT INTO jobs (
                    idea, stage, status, work_dir, last_output,
                    created_at, updated_at, pipeline, effort, thread_id, conversation_id
                )
                VALUES (?, 'iterate', 'queued', ?, '', ?, ?, 'feature', '', NULL, NULL)
                """,
                (idea.strip(), prop.project_dir, now, now),
            )
            job_id = int(job_cur.lastrowid)
            prop_row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        assert prop_row is not None and job_row is not None
        return self._row_to_proposal(prop_row), self._row_to_job(job_row)

    def reject_proposal(self, proposal_id: int) -> Proposal | None:
        prop = self.get_proposal(proposal_id)
        if not prop or prop.status != "pending":
            return None
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE proposals SET status = 'rejected', updated_at = ? WHERE id = ? AND status = 'pending'",
                (_now(), proposal_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get_proposal(proposal_id)

    def has_pending_proposal(self, project_dir: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM proposals WHERE project_dir = ? AND status = 'pending' LIMIT 1",
                (project_dir,),
            ).fetchone()
        return row is not None

    def recent_proposal_titles(self, project_dir: str, limit: int = 12) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT title FROM proposals WHERE project_dir = ? ORDER BY id DESC LIMIT ?",
                (project_dir, limit),
            ).fetchall()
        return [str(r["title"]) for r in rows]

    def get_project_scan(self, project_dir: str) -> tuple[str, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_fingerprint, last_scanned_at FROM project_scans WHERE project_dir = ?",
                (project_dir,),
            ).fetchone()
        if not row:
            return None
        return str(row["last_fingerprint"]), str(row["last_scanned_at"])

    def record_project_scan(self, project_dir: str, fingerprint: str) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO project_scans (project_dir, last_fingerprint, last_scanned_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_dir) DO UPDATE SET
                    last_fingerprint = excluded.last_fingerprint,
                    last_scanned_at = excluded.last_scanned_at
                """,
                (project_dir, fingerprint, now),
            )

    def requeue_interrupted_running_jobs(
        self, reason: str = "Re-queued after Anvil restart."
    ) -> list[Job]:
        """Reset any 'running' jobs back to 'queued' so they resume on startup."""
        now = _now()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'running' ORDER BY id ASC"
            ).fetchall()
            if not rows:
                return []
            conn.execute(
                "UPDATE jobs SET status = 'queued', last_output = ?, updated_at = ? WHERE status = 'running'",
                (reason, now),
            )
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            updated = conn.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            ).fetchall()
        return [self._row_to_job(r) for r in updated]

    def fail_interrupted_running_jobs(
        self, reason: str = "Interrupted by Anvil restart."
    ) -> list[Job]:
        now = _now()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'running' ORDER BY id ASC"
            ).fetchall()
            if not rows:
                return []
            conn.execute(
                "UPDATE jobs SET status = 'failed', last_output = ?, updated_at = ? WHERE status = 'running'",
                (reason, now),
            )
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            updated = conn.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            ).fetchall()
        return [self._row_to_job(r) for r in updated]

    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "queued": 0,
            "running": 0,
            "awaiting_project": 0,
            "awaiting_approval": 0,
            "done": 0,
            "failed": 0,
            "rejected": 0,
            "pending_proposals": 0,
        }
        with self._connect() as conn:
            for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"):
                counts[str(row["status"])] = int(row["cnt"])
            prop_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM proposals WHERE status = 'pending'"
            ).fetchone()
            if prop_row:
                counts["pending_proposals"] = int(prop_row["cnt"])
        return counts

    def list_jobs(self, status: str | None = None, limit: int = 20) -> list[Job]:
        query = "SELECT * FROM jobs"
        params: list[object] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_job(r) for r in rows]

    def list_proposals(self, status: str | None = None, limit: int = 20) -> list[Proposal]:
        query = "SELECT * FROM proposals"
        params: list[object] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_proposal(r) for r in rows]
