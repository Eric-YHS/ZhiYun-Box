"""Committed progress with unread documents cannot satisfy a whole initial request."""
import tempfile
import unittest

from test_business_rules import CREATE_A, fresh_ctx
from test_coverage_and_authorization import LocalSource, doc
from test_source_revision import RevisionExtractor
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer


class InitialCoverage(unittest.TestCase):
    def test_budget_limited_committed_prefix_is_not_reused_as_complete_request(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = fresh_ctx(directory, framework_mode="builtin", max_react_rounds=2,
                            max_tool_calls=2, max_tool_concurrency=1)
            try:
                ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。"),
                                          doc(2, "一期项目已于2026年6月30日正式投产。")])
                ctx.extractor = RevisionExtractor()
                reply = Orchestrator(ctx).handle(CREATE_A)
                wid = reply.data["watch_id"]
                first = ctx.store.get_run(reply.data["first_check"]["run_id"])
                self.assertEqual((first.status, first.source_status), ("committed", "ok"),
                                 "Existing bounded-prefix commit semantics stay available")
                retrieval = next(t for t in ctx.store.list_tasks(wid) if t.kind.value == "retrieval")
                self.assertEqual(retrieval.coverage["unfinished_documents"], 1)
                self.assertEqual(len(ctx.store.list_runs(wid)), 1)
                results = OutboxConsumer(ctx).process()
                self.assertFalse(any(r.get("request_reused") for r in results),
                                 "Accepted prefix is not a complete successful initial request")
                self.assertEqual(len(ctx.store.list_runs(wid)), 2)
                retrieval = next(t for t in ctx.store.list_tasks(wid) if t.kind.value == "retrieval")
                self.assertEqual(retrieval.coverage["unfinished_documents"], 0)
                self.assertEqual(len(ctx.store.list_current_evidence(ctx.owner_id, wid)), 2)
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
