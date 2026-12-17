import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
