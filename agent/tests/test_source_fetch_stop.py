"""A failed source call ends this run; a later healthy run can still recover."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.announcement_source import AnnouncementSearchResult
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document


class ControlledSource:
    source_id = "controlled-fetch-stop"
    policy_id = "controlled-fetch-stop-v1"

    def __init__(self, *, failed=False, gap=""):
        self.failed = failed
        self.gap = gap
        self.calls = 0
        self.document = Document(doc_id="neutral-body", source_id=self.source_id,
            policy_id=self.policy_id, company_id="huaxi", project_id="huaxi-p1",
            published_at="2026-10-18", title="Neutral parser fixture",
            content="This complete neutral body contains no financial or production assertion. " * 2)

    def search(self, company_id="", since="", limit=20, timeout=None):
        self.calls += 1
        if self.failed:
            raise PermissionError("controlled index write denied")
        return AnnouncementSearchResult([self.document], {"window_complete": not self.gap}, self.gap)

    def get(self, doc_id, timeout=None):
        if doc_id != self.document.doc_id:
            raise KeyError(doc_id)
        return self.document


class SourceFetchStop(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ctx = fresh_ctx(temporary.name, framework_mode="builtin", model_profile="",
            max_react_rounds=8, max_tool_calls=12)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)

    def test_source_failure_stops_after_one_attempt_and_keeps_retry(self):
        self.ctx.source = source = ControlledSource(failed=True)
        run = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(source.calls, 1)
        self.assertEqual(len(run.tool_trace), 1)
        self.assertEqual((run.status, run.source_status), ("failed", "failed"))
        self.assertEqual(run.error, "controlled index write denied")
        self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id), [])
        task = self.ctx.store.get_task(run.task_id)
        self.assertFalse(task.last_success_at)
        self.assertFalse(task.source_cursors_by_provider)
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.kind == "check.requested" and e.payload.get("retry")]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].available_at, task.next_run_at)

    def test_later_normal_check_recovers_without_reusing_failed_state(self):
        self.ctx.source = source = ControlledSource(failed=True)
        first = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        source.failed = False
        recovered = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(source.calls, 2, "one failed search, then one healthy search")
        self.assertNotEqual(first.run_id, recovered.run_id)
        self.assertEqual((recovered.status, recovered.source_status), ("committed", "ok"))
        self.assertEqual(recovered.unread_documents, 0)
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)
        self.assertTrue(self.ctx.store.get_task(recovered.task_id).last_success_at)

    def test_partial_search_reads_available_body_before_incomplete_exit(self):
        self.ctx.source = source = ControlledSource(gap="another document was unavailable")
        run = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(source.calls, 1)
        self.assertTrue(any(call["tool"] == "read_project_evidence" and call["ok"]
                            for call in run.tool_trace))
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertIn("another document was unavailable", run.error)
        self.assertFalse(self.ctx.store.get_task(run.task_id).last_success_at)


if __name__ == "__main__":
    unittest.main()
