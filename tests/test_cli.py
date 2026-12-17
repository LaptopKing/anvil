import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cli
from db import QueueDB


class TestAnvilCLI(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = cli.main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_db_list_jobs_and_proposals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qdb = QueueDB(Path(tmp) / "queue.db")
            j1 = qdb.enqueue("first", "/tmp/p1")
            j2 = qdb.enqueue("second", "/tmp/p2")
            qdb.mark_failed(j1.id, "boom")

            all_jobs = qdb.list_jobs()
            self.assertEqual([j.id for j in all_jobs], [j2.id, j1.id])
            failed_jobs = qdb.list_jobs(status="failed")
            self.assertEqual([j.id for j in failed_jobs], [j1.id])

            p1 = qdb.create_proposal("/tmp/p1", "Fix bug", "Why", "Change")
            p2 = qdb.create_proposal("/tmp/p2", "Add cache", "Why", "Change")
            qdb.reject_proposal(p1.id)
            self.assertEqual([p.id for p in qdb.list_proposals()], [p2.id, p1.id])
            self.assertEqual([p.id for p in qdb.list_proposals(status="pending")], [p2.id])

    def test_demo_runs_without_touching_real_db(self) -> None:
        code, out, err = self._run_cli(["demo"])
        self.assertEqual(code, 0, err)
        self.assertIn("ANVIL DEMO", out)
        self.assertIn("IDEA ROUTING", out)
        self.assertIn("QUEUE & STAGE APPROVAL", out)

    def test_route_matches_project_and_product_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "projects"
            (root / "billing-api").mkdir(parents=True)
            (root / "billing-api" / "README.md").write_text(
                "# billing-api\nStripe webhook and invoicing service.\n",
                encoding="utf-8",
            )
            code, out, _ = self._run_cli(
                ["--projects-root", str(root), "--json", "route", "$ fix stripe webhook in billing-api"]
            )
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["pipeline"], "product")
            self.assertTrue(data["project_dir"].endswith("billing-api"))

    def test_enqueue_status_show_approve_reject_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            root = Path(tmp) / "projects"
            (root / "billing-api").mkdir(parents=True)

            code, out, _ = self._run_cli(
                ["--db", str(db_path), "--projects-root", str(root), "--json", "enqueue", "--project", "billing-api", "add retry"]
            )
            self.assertEqual(code, 0)
            job = json.loads(out)
            self.assertEqual(job["status"], "queued")

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "status"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["counts"]["queued"], 1)

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "jobs", "--status", "queued"])
            self.assertEqual(code, 0)
            self.assertEqual(len(json.loads(out)), 1)

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "show", str(job["id"])])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["idea"], "add retry")

            qdb = QueueDB(db_path)
            qdb.claim_next_queued()
            qdb.mark_awaiting_approval(job["id"], "done build")

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "approve", str(job["id"])])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["stage"], "iterate")

            j2 = qdb.enqueue("another task", str(root / "billing-api"))
            qdb.claim_next_queued()
            qdb.mark_awaiting_approval(j2.id, "ready")
            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "reject", str(j2.id), "--reason", "nope"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "rejected")

    def test_enqueue_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            root = Path(tmp) / "projects"
            root.mkdir()
            code, _, err = self._run_cli(
                ["--db", str(db_path), "--projects-root", str(root), "enqueue", "--project", "../escape", "bad"]
            )
            self.assertEqual(code, 1)
            self.assertIn("Invalid project name", err)

    def test_invalid_db_directory_returns_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = self._run_cli(["--db", tmp, "status"])
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)

    def test_proposals_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            root = Path(tmp) / "projects"
            root.mkdir()
            qdb = QueueDB(db_path)
            p1 = qdb.create_proposal(str(root / "app"), "Speed up", "Slow", "Cache it")
            p2 = qdb.create_proposal(str(root / "app"), "Skip this", "No", "No")

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "approve-proposal", str(p1.id)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["proposal"]["status"], "approved")

            code, out, _ = self._run_cli(["--db", str(db_path), "--json", "reject-proposal", str(p2.id)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "rejected")

            code, out, _ = self._run_cli(["--db", str(db_path), "--projects-root", str(root), "--json", "doctor"])
            self.assertEqual(code, 0)
            doc = json.loads(out)
            self.assertTrue(doc["projects_root_exists"])
            self.assertIn("db_counts", doc)

    def test_empty_idea_and_non_positive_limit_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            root = Path(tmp) / "projects"
            root.mkdir()

            code, _, err = self._run_cli(["--db", str(db_path), "--projects-root", str(root), "route", "   "])
            self.assertEqual(code, 1)
            self.assertIn("Idea text cannot be empty", err)

            code, _, err = self._run_cli(["--db", str(db_path), "--projects-root", str(root), "enqueue", "   "])
            self.assertEqual(code, 1)
            self.assertIn("Idea text cannot be empty", err)
            self.assertEqual(QueueDB(db_path).list_jobs(limit=10), [])

            code, _, err = self._run_cli(["--db", str(db_path), "jobs", "--limit", "0"])
            self.assertEqual(code, 1)
            self.assertIn("--limit must be a positive integer", err)

    def test_global_flags_after_subcommand_and_reject_queued_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            root = Path(tmp) / "projects"
            root.mkdir()
            qdb = QueueDB(db_path)
            job = qdb.enqueue("queued task", str(root / "app"))

            code, out, _ = self._run_cli(
                ["doctor", "--db", str(db_path), "--projects-root", str(root), "--json"]
            )
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["projects_root_exists"])

            code, out, _ = self._run_cli(["status", "--db", str(db_path), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["counts"]["queued"], 1)

            code, _, err = self._run_cli(["reject", str(job.id), "--db", str(db_path)])
            self.assertEqual(code, 1)
            self.assertIn("not awaiting_approval", err)

    def test_run_dry_run_success_failure_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            work_dir = Path(tmp) / "projects" / "app"
            work_dir.mkdir(parents=True)
            qdb = QueueDB(db_path)
            job = qdb.enqueue("add healthcheck", str(work_dir))

            code, out, err = self._run_cli(
                ["--db", str(db_path), "--json", "run", str(job.id), "--harness", "claude", "--dry-run"]
            )
            self.assertEqual(code, 0, err)
            dry = json.loads(out)
            self.assertEqual(dry["harness"], "claude")
            self.assertEqual(dry["command"][0], "claude")
            self.assertEqual(qdb.get(job.id).status, "queued")  # type: ignore[union-attr]

            ok_cmd = f"{sys.executable} -c \"print('stage complete')\""
            with patch.dict(os.environ, {"AGENT_CMD": ok_cmd}):
                code, out, err = self._run_cli(
                    ["--db", str(db_path), "run", str(job.id), "--harness", "custom"]
                )
            self.assertEqual(code, 0, err)
            self.assertIn("stage complete", out)
            self.assertIn("awaiting_approval", out)
            updated = qdb.get(job.id)
            assert updated is not None
            self.assertEqual(updated.status, "awaiting_approval")
            self.assertIn("stage complete", updated.last_output)

            # Re-running a non-queued job fails cleanly
            code, _, err = self._run_cli(["--db", str(db_path), "run", str(job.id)])
            self.assertEqual(code, 1)
            self.assertIn("not queued", err)

            # Missing job fails cleanly
            code, _, err = self._run_cli(["--db", str(db_path), "run", "9999"])
            self.assertEqual(code, 1)
            self.assertIn("not found", err)

            # Failing custom command marks job as failed
            bad_job = qdb.enqueue("broken task", str(work_dir))
            fail_cmd = f"{sys.executable} -c \"import sys; print('boom'); sys.exit(2)\""
            with patch.dict(os.environ, {"AGENT_CMD": fail_cmd}):
                code, out, err = self._run_cli(
                    ["--db", str(db_path), "run", str(bad_job.id), "--harness", "custom"]
                )
            self.assertEqual(code, 2)
            self.assertIn("boom", out)
            failed = qdb.get(bad_job.id)
            assert failed is not None
            self.assertEqual(failed.status, "failed")
            self.assertIn("boom", failed.last_output)

            # Uncreatable work_dir (regular file at work_dir path) marks job failed cleanly
            blocking_file = Path(tmp) / "not-a-dir"
            blocking_file.write_text("x", encoding="utf-8")
            blocked_job = qdb.enqueue("blocked workdir task", str(blocking_file))
            with patch.dict(os.environ, {"AGENT_CMD": "echo hi"}):
                code, _, err = self._run_cli(
                    ["--db", str(db_path), "run", str(blocked_job.id), "--harness", "custom"]
                )
            self.assertEqual(code, 1)
            blocked_after = qdb.get(blocked_job.id)
            assert blocked_after is not None
            self.assertEqual(blocked_after.status, "failed")

    def test_cmd_run_handles_keyboard_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            work_dir = Path(tmp) / "proj"
            work_dir.mkdir()
            qdb = QueueDB(db_path)
            job = qdb.enqueue("interruptible task", str(work_dir))

            class FakeProc:
                def __init__(self) -> None:
                    self.terminated = False
                    self.killed = False
                    self.returncode = 0
                    self.stdout = self._iter_lines()

                def _iter_lines(self):
                    yield "starting...\n"
                    raise KeyboardInterrupt()

                def terminate(self) -> None:
                    self.terminated = True

                def kill(self) -> None:
                    self.killed = True

                def wait(self, timeout=None) -> int:
                    return 0

            fake_proc = FakeProc()
            with (
                patch.dict(os.environ, {"AGENT_CMD": "echo hi"}),
                patch("cli.subprocess.Popen", return_value=fake_proc),
            ):
                code, _, err = self._run_cli(
                    ["--db", str(db_path), "run", str(job.id), "--harness", "custom"]
                )
            self.assertEqual(code, 130)
            self.assertTrue(fake_proc.terminated)
            self.assertIn("interrupted", err)
            updated = qdb.get(job.id)
            assert updated is not None
            self.assertEqual(updated.status, "failed")
            self.assertIn("Interrupted", updated.last_output)

    def test_headless_run_once_watch_auto_approve_and_worker_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            work_dir = Path(tmp) / "proj"
            work_dir.mkdir()
            qdb = QueueDB(db_path)
            job = qdb.enqueue("headless pipeline", str(work_dir))

            ok_cmd = f"{sys.executable} -c \"print('ok')\""
            with patch.dict(os.environ, {"AGENT_CMD": ok_cmd}):
                # --job-id + --auto-approve advances stage to next queued stage
                code, out, err = self._run_cli(
                    ["--db", str(db_path), "run", "--job-id", str(job.id), "--harness", "custom", "--auto-approve"]
                )
                self.assertEqual(code, 0, err)
                self.assertIn("auto-approved", out)
                after_first = qdb.get(job.id)
                assert after_first is not None
                self.assertEqual(after_first.status, "queued")
                self.assertNotEqual(after_first.stage, job.stage)

                # worker alias + --watch --auto-approve --max-jobs 2 advances 2 more stages
                code, _, err = self._run_cli(
                    [
                        "--db",
                        str(db_path),
                        "worker",
                        "--watch",
                        "--auto-approve",
                        "--max-jobs",
                        "1",
                        "--poll-interval",
                        "0.01",
                        "--harness",
                        "custom",
                    ]
                )
                self.assertEqual(code, 0, err)

            # --once on empty queue (after draining remaining stage if any) exits 0 cleanly
            while qdb.claim_next_queued() is not None:
                pass
            code, out, err = self._run_cli(["--db", str(db_path), "--json", "run", "--once"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {"ran": False, "job": None})

            # Invalid mode combinations fail cleanly
            code, _, err = self._run_cli(["--db", str(db_path), "run"])
            self.assertEqual(code, 1)
            self.assertIn("Specify exactly one", err)

            code, _, err = self._run_cli(["--db", str(db_path), "run", "--once", "--watch"])
            self.assertEqual(code, 1)
            self.assertIn("Specify exactly one", err)

    def test_run_once_marks_claimed_job_failed_on_invalid_harness_and_rejects_nan_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "queue.db"
            work_dir = Path(tmp) / "projects" / "app"
            work_dir.mkdir(parents=True)
            qdb = QueueDB(db_path)
            job = qdb.enqueue("test pre-spawn failure", str(work_dir))

            code, _, err = self._run_cli(
                ["--db", str(db_path), "run", "--once", "--harness", "invalid_harness"]
            )
            self.assertEqual(code, 1)
            self.assertIn("Unsupported AGENT_HARNESS", err)
            updated = qdb.get(job.id)
            assert updated is not None
            self.assertEqual(updated.status, "failed")

            code, _, err = self._run_cli(
                ["--db", str(db_path), "run", "--watch", "--poll-interval", "nan"]
            )
            self.assertEqual(code, 1)
            self.assertIn("--poll-interval", err)


if __name__ == "__main__":
    unittest.main()
