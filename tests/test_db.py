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
        rejected = self.db.reject_proposal(prop.id)
        assert rejected is not None
        self.assertEqual(rejected.status, "rejected")
        self.assertIsNone(self.db.claim_next_queued())


if __name__ == "__main__":
    unittest.main()
