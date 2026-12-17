import tempfile
import unittest
from pathlib import Path

from db import QueueDB


class TestQueueDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = QueueDB(Path(self.tmp.name) / "queue.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_enqueue_claim_approve_flow(self) -> None:
        job = self.db.enqueue(
            "VAT invoice sync for Hungarian freelancers",
            "/tmp/vat-sync",
            pipeline="product",
        )
        self.assertEqual(job.stage, "demand")
        self.assertEqual(job.status, "queued")

        claimed = self.db.claim_next_queued()
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed.status, "running")

        self.db.mark_awaiting_approval(job.id, "Demand brief ready.")
        awaiting = self.db.get(job.id)
        assert awaiting is not None
        self.assertEqual(awaiting.status, "awaiting_approval")

        for expected_stage in ("build", "content", "iterate"):
            nxt = self.db.approve(job.id)
            assert nxt is not None
            self.assertEqual(nxt.stage, expected_stage)
            self.assertEqual(nxt.status, "queued")
            self.db.claim_next_queued()
            self.db.mark_awaiting_approval(job.id, f"{expected_stage} done")

        finished = self.db.approve(job.id)
        assert finished is not None
        self.assertEqual(finished.status, "done")

    def test_default_feature_pipeline_skips_demand_and_content(self) -> None:
        job = self.db.enqueue("Simplify RSS form", "/tmp/getmynews")
        self.assertEqual(job.pipeline, "feature")
        self.assertEqual(job.stage, "build")

        self.db.claim_next_queued()
        self.db.mark_awaiting_approval(job.id, "Built feature")
        nxt = self.db.approve(job.id)
        assert nxt is not None
        self.assertEqual(nxt.stage, "iterate")

        self.db.claim_next_queued()
        self.db.mark_awaiting_approval(job.id, "Iterated")
        done = self.db.approve(job.id)
        assert done is not None
        self.assertEqual(done.status, "done")

    def test_reject_stops_job(self) -> None:
        job = self.db.enqueue("Bad idea", "/tmp/bad")
        self.db.claim_next_queued()
        self.db.mark_awaiting_approval(job.id, "No demand found.")
        rejected = self.db.reject(job.id, "Low willingness to pay")
        assert rejected is not None
        self.assertEqual(rejected.status, "rejected")
        self.assertIsNone(self.db.approve(job.id))

    def test_proposal_approval_enqueues_iterate_job(self) -> None:
        prop = self.db.create_proposal(
            project_dir="/tmp/vat-sync",
            title="Add webhook signature check",
            rationale="Stripe webhook handler accepts unverified payloads.",
            proposed_change="Verify Stripe-Signature header before creating invoices.",
        )
        self.assertEqual(prop.status, "pending")

        approved = self.db.approve_proposal(prop.id)
        assert approved is not None
        updated_prop, job = approved
        self.assertEqual(updated_prop.status, "approved")
        self.assertEqual(job.stage, "iterate")
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.work_dir, "/tmp/vat-sync")
        self.assertIsNone(self.db.approve_proposal(prop.id))

    def test_proposal_reject_does_not_enqueue(self) -> None:
        prop = self.db.create_proposal(
            project_dir="/tmp/vat-sync",
            title="Rewrite CSS",
            rationale="Minor spacing tweak.",
            proposed_change="Adjust padding by 2px.",
        )
        self.assertTrue(self.db.has_pending_proposal("/tmp/vat-sync"))
        rejected = self.db.reject_proposal(prop.id)
        assert rejected is not None
        self.assertEqual(rejected.status, "rejected")
        self.assertFalse(self.db.has_pending_proposal("/tmp/vat-sync"))
        self.assertIsNone(self.db.claim_next_queued())

    def test_scan_state_and_interrupted_job_recovery(self) -> None:
        self.assertIsNone(self.db.get_project_scan("/tmp/demo"))
        self.db.record_project_scan("/tmp/demo", "git:abc123")
        recorded = self.db.get_project_scan("/tmp/demo")
        assert recorded is not None
        self.assertEqual(recorded[0], "git:abc123")

        j1 = self.db.enqueue("Build feature", "/tmp/demo")
        self.db.claim_next_queued()
        recovered = self.db.fail_interrupted_running_jobs("Restarted")
        self.assertEqual([j.id for j in recovered], [j1.id])
        refreshed = self.db.get(j1.id)
        assert refreshed is not None
        self.assertEqual(refreshed.status, "failed")
        counts = self.db.status_counts()
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["running"], 0)

    def test_thread_conversation_followup_and_recent_titles(self) -> None:
        job = self.db.enqueue("Improve RSS UX", "/tmp/getmynews", effort="high")
        self.assertEqual(job.effort, "high")
        self.db.set_thread_id(job.id, 999111)
        self.db.set_conversation_id(job.id, "conv-abc-123")

        by_thread = self.db.get_by_thread(999111)
        assert by_thread is not None
        self.assertEqual(by_thread.id, job.id)
        self.assertEqual(by_thread.conversation_id, "conv-abc-123")

        self.db.claim_next_queued()
        self.assertIsNone(self.db.queue_followup(job.id, "Should wait"))
        self.db.mark_awaiting_approval(job.id, "Done")
        followed = self.db.queue_followup(job.id, "Also add OPML import")
        assert followed is not None
        self.assertEqual(followed.status, "queued")
        self.assertEqual(followed.idea, "Also add OPML import")

        self.db.create_proposal("/tmp/getmynews", "Idea One", "Why", "Change")
        self.db.create_proposal("/tmp/getmynews", "Idea Two", "Why", "Change")
        titles = self.db.recent_proposal_titles("/tmp/getmynews")
        self.assertEqual(titles, ["Idea Two", "Idea One"])

        ui_prop = self.db.create_proposal(
            "/tmp/getmynews",
            "Header overlaps on mobile",
            "Nav wraps below 375px",
            "Fix flex wrap",
            category="ui_ux",
            evidence_paths=["/tmp/getmynews/.anvil-proposals/nav.png"],
        )
        self.assertEqual(ui_prop.category, "ui_ux")
        self.assertEqual(ui_prop.evidence_paths, ("/tmp/getmynews/.anvil-proposals/nav.png",))
        approved_ui = self.db.approve_proposal(ui_prop.id)
        assert approved_ui is not None
        self.assertIn("/tmp/getmynews/.anvil-proposals/nav.png", approved_ui[1].idea)

    def test_awaiting_project_is_not_claimed_until_assigned(self) -> None:
        pending = self.db.enqueue(
            idea="Fix dark mode contrast",
            work_dir="",
            pipeline="feature",
            status="awaiting_project",
        )
        self.assertEqual(pending.status, "awaiting_project")
        self.assertIsNone(self.db.claim_next_queued())

        assigned = self.db.assign_project(pending.id, "/tmp/notex")
        assert assigned is not None
        self.assertEqual(assigned.status, "queued")
        self.assertEqual(assigned.work_dir, "/tmp/notex")

        claimed = self.db.claim_next_queued()
        assert claimed is not None
        self.assertEqual(claimed.id, pending.id)

        pending2 = self.db.enqueue(
            idea="Discard this",
            work_dir="",
            pipeline="feature",
            status="awaiting_project",
        )
        cancelled = self.db.cancel_awaiting_project(pending2.id)
        assert cancelled is not None
        self.assertEqual(cancelled.status, "rejected")

    def test_claim_next_queued_excludes_busy_work_dirs(self) -> None:
        j1 = self.db.enqueue("Task 1", "/tmp/proj-a", thread_id=55)
        j2 = self.db.enqueue("Task 2", "/tmp/proj-a", thread_id=55)
        j3 = self.db.enqueue("Task 3", "/tmp/proj-b", thread_id=66)

        c1 = self.db.claim_next_queued()
        assert c1 is not None
        self.assertEqual(c1.id, j1.id)
        self.db.set_conversation_id(c1.id, "conv-55")

        c2 = self.db.claim_next_queued(exclude_work_dirs={"/tmp/proj-a"})
        assert c2 is not None
        self.assertEqual(c2.id, j3.id)

        self.assertIsNone(self.db.claim_next_queued(exclude_work_dirs={"/tmp/proj-a", "/tmp/proj-b"}))
        self.assertEqual(self.db.latest_thread_conversation_id(55), "conv-55")

        c3 = self.db.claim_next_queued()
        assert c3 is not None
        self.assertEqual(c3.id, j2.id)


    def test_requeue_job_and_interrupted_running_jobs_and_bot_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            j1 = db.enqueue("Running job", "/tmp/a", pipeline="feature", stage="build")
            j2 = db.enqueue("Queued job", "/tmp/b", pipeline="feature", stage="build")
            c1 = db.claim_next_queued()
            assert c1 is not None
            self.assertEqual(c1.status, "running")

            requeued = db.requeue_interrupted_running_jobs("Re-queued by test.")
            self.assertEqual([j.id for j in requeued], [j1.id])
            j1_after = db.get(j1.id)
            j2_after = db.get(j2.id)
            assert j1_after is not None and j2_after is not None
            self.assertEqual(j1_after.status, "queued")
            self.assertEqual(j1_after.last_output, "Re-queued by test.")
            self.assertEqual(j2_after.status, "queued")

            c1_again = db.claim_next_queued()
            assert c1_again is not None
            db.requeue_job(c1_again.id, reason="Quota pause")
            j1_quota = db.get(j1.id)
            assert j1_quota is not None
            self.assertEqual(j1_quota.status, "queued")
            self.assertEqual(j1_quota.last_output, "Quota pause")

            self.assertIsNone(db.get_state("quota_backoff_until"))
            db.set_state("quota_backoff_until", "2026-12-02T12:00:00+00:00")
            self.assertEqual(db.get_state("quota_backoff_until"), "2026-12-02T12:00:00+00:00")
            db.set_state("quota_backoff_until", None)
            self.assertIsNone(db.get_state("quota_backoff_until"))

    def test_atomic_proposal_approval_and_unknown_stage_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = QueueDB(Path(tmp) / "queue.db")
            prop = db.create_proposal("/tmp/app", "Fix bug", "Why", "Change")
            first = db.approve_proposal(prop.id)
            self.assertIsNotNone(first)
            second = db.approve_proposal(prop.id)
            self.assertIsNone(second)
            self.assertEqual(len(db.list_jobs(limit=10)), 1)

            job = db.enqueue("Test", "/tmp/app")
            db.mark_awaiting_approval(job.id, "done")
            with db._connect() as conn:
                conn.execute("UPDATE jobs SET stage = 'unknown_stage' WHERE id = ?", (job.id,))
            self.assertIsNone(db.approve(job.id))


if __name__ == "__main__":
    unittest.main()
