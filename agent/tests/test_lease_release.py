"""Released or expired holders cannot commit, including the same wall-clock second."""
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.checks import CheckService
from zhiyunbox.models import CheckRun

NOW = "2026-10-18T02:00:00+08:00"


class LeaseRelease(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ctx = fresh_ctx(directory.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.checks = CheckService(self.ctx)

    def acquire(self, holder="holder-first", ttl=60):
        ok, generation, _ = self.ctx.store.acquire_lease(
            self.ctx.owner_id, self.watch.watch_id, holder, ttl, NOW)
        self.assertTrue(ok)
        run = CheckRun(run_id=f"run-{generation}", task_id="lease-review-task",
                       owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                       rule_version=self.watch.version, lease_owner=holder, lease_generation=generation)
        self.ctx.store.save_run(run)
        return run

    def commit(self, run):
        with patch("zhiyunbox.checks.now_iso", return_value=NOW):
            return self.checks.commit(run, self.watch, self.watch.version, [])

    def test_release_rejects_commit_in_same_second_without_business_side_effects(self):
        run = self.acquire()
        tasks_before = [t.model_dump(mode="json") for t in self.ctx.store.list_tasks(self.watch.watch_id)]
        outbox_before = len(self.ctx.store.list_outbox(self.ctx.owner_id))
        self.assertTrue(self.ctx.store.release_lease(self.ctx.owner_id, self.watch.watch_id, run.lease_owner, NOW))
        result = self.commit(run)
        self.assertFalse(result["accepted"])
        self.assertTrue(result["stale_reason"])
        self.assertEqual(tasks_before, [t.model_dump(mode="json") for t in self.ctx.store.list_tasks(self.watch.watch_id)])
        self.assertEqual(outbox_before, len(self.ctx.store.list_outbox(self.ctx.owner_id)))
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))

    def test_exact_expiry_is_rejected_even_without_explicit_release(self):
        run = self.acquire(ttl=0)
        self.assertFalse(self.commit(run)["accepted"])

    def test_new_generation_can_commit_after_release(self):
        old = self.acquire()
        self.ctx.store.release_lease(self.ctx.owner_id, self.watch.watch_id, old.lease_owner, NOW)
        fresh = self.acquire("holder-second")
        self.assertGreater(fresh.lease_generation, old.lease_generation)
        self.assertFalse(self.commit(old)["accepted"])
        self.assertTrue(self.commit(fresh)["accepted"])

    def test_old_holder_cannot_release_new_holder(self):
        old = self.acquire()
        self.ctx.store.release_lease(self.ctx.owner_id, self.watch.watch_id, old.lease_owner, NOW)
        fresh = self.acquire("holder-second")
        self.assertFalse(self.ctx.store.release_lease(self.ctx.owner_id, self.watch.watch_id, old.lease_owner, NOW))
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id, self.watch.watch_id).lease_owner,
                         fresh.lease_owner)
        self.assertTrue(self.commit(fresh)["accepted"])


if __name__ == "__main__":
    unittest.main()
