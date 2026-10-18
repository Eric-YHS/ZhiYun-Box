"""Dependent verify/notify work must not bypass retrieval's retry deadline."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.models import TaskStatus
from zhiyunbox.runtime import SchedulerService, recover


class RetryBackoff(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ctx = fresh_ctx(directory.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)

    def configure(self, retrieval_status, retrieval_time, dependent_status=TaskStatus.PENDING):
        for task in self.ctx.store.list_tasks(self.watch.watch_id):
            if task.kind.value == "retrieval":
                task.status, task.next_run_at = retrieval_status, retrieval_time
            else:
                task.status, task.next_run_at = dependent_status, "2000-01-01T00:00:00+08:00"
            self.ctx.store.save_task(task)

    def test_due_scan_respects_future_retrieval_backoff(self):
        self.configure(TaskStatus.FAILED, "2099-01-01T00:00:00+08:00")
        self.assertEqual(SchedulerService(self.ctx).enqueue_due_checks(), 0)

    def test_restart_respects_future_retrieval_backoff(self):
        self.configure(TaskStatus.FAILED, "2099-01-01T00:00:00+08:00")
        self.assertEqual(recover(self.ctx)["requeued_checks"], 0)

    def test_due_retrieval_still_registers_one_check(self):
        self.configure(TaskStatus.FAILED, "2000-01-01T00:00:00+08:00")
        self.assertEqual(SchedulerService(self.ctx).enqueue_due_checks(), 1)
        self.assertEqual(SchedulerService(self.ctx).enqueue_due_checks(), 0,
                         "Same due retrieval must not be enqueued twice")

    def test_failed_notification_does_not_requery_disclosures(self):
        self.configure(TaskStatus.DONE, "2000-01-01T00:00:00+08:00", TaskStatus.FAILED)
        self.assertEqual(SchedulerService(self.ctx).enqueue_due_checks(), 0)
        self.assertEqual(recover(self.ctx)["requeued_checks"], 0)


if __name__ == "__main__":
    unittest.main()
