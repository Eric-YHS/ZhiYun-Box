"""Real persistence/decision faults cannot turn a requested read into success.

Controlled local model/source only; real Store, CheckService and QwenPaw.
"""
import tempfile
import unittest
from unittest.mock import patch

from test_initial_request import CountingSource
from test_business_rules import fresh_ctx, seed_watch
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import Budget, CheckService
from zhiyunbox.llm import ModelError
from zhiyunbox.models import Document
from zhiyunbox.react import unread_document_ids
from zhiyunbox.runtime import WatchExecutor


class Planner:
    name = "controlled-fault-planner"
    model = "controlled-local-model"

    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    def plan_tool_call(self, *args, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return [dict(tool="fetch_disclosures", arguments={"company_id": "huaxi"}),
                dict(tool="read_project_evidence", arguments={"document_ids": ["fault-doc"]}),
                dict(stop="controlled stop")][min(self.calls - 1, 2)]


class RetrievalFaultBoundary(unittest.TestCase):
    def setup_case(self, mode="builtin", documents=True):
        temp = tempfile.TemporaryDirectory(prefix="zyb-fault-boundary-")
        self.addCleanup(temp.cleanup)
        ctx = fresh_ctx(temp.name, model_profile="", framework_mode=mode,
                        framework_model="bridge", max_react_rounds=8)
        self.addCleanup(ctx.close)
        ctx.source = CountingSource()
        ctx.extractor = RevisionExtractor()
        ctx.model = Planner()
        if documents:
            ctx.source.docs["fault-doc"] = Document(doc_id="fault-doc", company_id="huaxi",
                project_id="huaxi-p1", source_id=ctx.source.source_id, published_at="2026-07-01",
                title="controlled source", content="一期项目已于2026年6月30日正式投产。")
        watch = seed_watch(ctx)
        request = ctx.store.find_initial_request(ctx.owner_id, watch.watch_id, watch.version)
        return ctx, watch, request

    def run_root(self, ctx, watch, request):
        return CheckService(ctx).run(watch.watch_id, "initial", request_event_id=request.event_id)

    def retrieval(self, ctx, watch):
        return next(t for t in ctx.store.list_tasks(watch.watch_id) if t.kind.value == "retrieval")

    def assert_retry(self, ctx, watch, request, run):
        retry = ctx.store.get_outbox_event(f"out-incomplete-{watch.watch_id}-{run.run_id}")
        self.assertEqual(retry.payload["origin_run_id"], run.run_id)
        self.assertEqual(retry.payload["origin_request_event_id"], request.event_id)
        self.assertEqual(ctx.store.retry_origin(retry)[1].run_id, run.run_id)
        self.assertTrue(self.retrieval(ctx, watch).next_run_at)
        self.assertIsNone(ctx.store.find_completed_request(ctx.owner_id, watch.watch_id,
                                                         request.event_id, watch.version))
        self.assertFalse(ctx.store.get_execution(ctx.owner_id, watch.watch_id).lease_owner)
        return retry

    def test_persistence_failure_retains_unread_and_same_root_recovers_in_both_frameworks(self):
        for mode in ("builtin", "qwenpaw"):
            with self.subTest(mode=mode):
                ctx, watch, request = self.setup_case(mode)
                with patch.object(ctx.store, "save_fact", side_effect=PermissionError("controlled write denied")):
                    first = self.run_root(ctx, watch, request)
                self.assertEqual((first.status, first.source_status, first.unread_documents),
                                 ("failed", "incomplete", 1))
                self.assertIn("controlled write denied", first.error)
                self.assertTrue(any(c["tool"] == "read_project_evidence" and not c["ok"]
                                    for c in first.tool_trace))
                task = self.retrieval(ctx, watch)
                self.assertFalse(task.last_success_at)
                self.assertEqual(task.source_cursors_by_provider, {})
                self.assertEqual(task.coverage["unfinished_documents"], 1)
                self.assertEqual(ctx.store.list_evidence(ctx.owner_id, watch.watch_id), [])
                retry = self.assert_retry(ctx, watch, request, first)
                ctx.model = Planner()
                recovered = self.run_root(ctx, watch, request)
                self.assertNotEqual(recovered.run_id, first.run_id)
                self.assertFalse(recovered._request_reused)
                self.assertEqual((recovered.status, recovered.source_status, recovered.decision.value,
                                  recovered.unread_documents), ("committed", "ok", "matched", 0))
                self.assertEqual(len(ctx.store.list_notifications(ctx.owner_id, watch.watch_id)), 1)
                self.assertEqual(ctx.store.get_outbox_event(retry.event_id).status, "cancelled")
                counts = ctx.source.search_calls, ctx.model.calls
                replay = self.run_root(ctx, watch, request)
                self.assertTrue(replay._request_reused)
                self.assertEqual((ctx.source.search_calls, ctx.model.calls), counts)

    def test_unexpected_post_read_errors_are_terminal_and_recover_same_root(self):
        for function in ("reconcile_income_facts", "decide", "commit"):
            with self.subTest(function=function):
                ctx, watch, request = self.setup_case()
                target = (patch.object(CheckService, "commit", side_effect=RuntimeError("controlled commit fault"))
                          if function == "commit" else
                          patch("zhiyunbox.checks." + function, side_effect=RuntimeError("controlled " + function + " fault")))
                with target:
                    response = WatchExecutor(ctx).wake(watch.watch_id, "initial", request_event_id=request.event_id)
                self.assertEqual(response["status"], "error")
                failed = ctx.store.list_runs(watch.watch_id)[0]
                self.assertEqual((failed.status, failed.source_status), ("failed", "error"))
                self.assertIn("controlled", failed.error)
                self.assertTrue(failed.finished_at)
                self.assertEqual(failed.runtime["model"], Planner.name)
                self.assertEqual(failed.runtime["model_requests"], 2)
                task = self.retrieval(ctx, watch)
                self.assertFalse(task.last_success_at)
                self.assertEqual(task.source_cursors_by_provider, {})
                self.assert_retry(ctx, watch, request, failed)
                ctx.model = Planner()
                recovered = self.run_root(ctx, watch, request)
                self.assertEqual((recovered.status, recovered.decision.value), ("committed", "matched"))
                self.assertEqual(ctx.store.get_run(failed.run_id).status, "failed")

    def test_error_after_durable_commit_does_not_downgrade_or_repeat_success(self):
        ctx, watch, request = self.setup_case()
        commit = CheckService.commit
        def commit_then_fail(service, *args, **kwargs):
            commit(service, *args, **kwargs)
            raise RuntimeError("controlled caller failure after durable commit")
        with patch.object(CheckService, "commit", new=commit_then_fail):
            with self.assertRaisesRegex(RuntimeError, "after durable commit"):
                self.run_root(ctx, watch, request)
        committed = ctx.store.list_runs(watch.watch_id)[0]
        self.assertEqual((committed.status, committed.source_status), ("committed", "ok"))
        self.assertEqual(len(ctx.store.list_notifications(ctx.owner_id, watch.watch_id)), 1)
        counts = ctx.source.search_calls, ctx.model.calls
        replay = self.run_root(ctx, watch, request)
        self.assertTrue(replay._request_reused)
        self.assertEqual((ctx.source.search_calls, ctx.model.calls), counts)
        self.assertFalse(ctx.store.get_execution(ctx.owner_id, watch.watch_id).lease_owner)

    def test_audit_write_failure_is_reported_and_does_not_claim_terminal_persistence(self):
        ctx, watch, request = self.setup_case()
        real_save = ctx.store.save_run
        calls = []
        def save_initial_only(run):
            calls.append(run.run_id)
            if len(calls) > 1:
                raise PermissionError("controlled audit storage unwritable")
            return real_save(run)
        with patch.object(ctx.store, "save_run", side_effect=save_initial_only):
            with self.assertRaisesRegex(RuntimeError, "异常收尾无法持久化"):
                self.run_root(ctx, watch, request)
        run = ctx.store.list_runs(watch.watch_id)[0]
        self.assertEqual(run.status, "running", "Only the initial record was writable; do not invent a saved terminal")
        self.assertFalse(ctx.store.get_execution(ctx.owner_id, watch.watch_id).lease_owner)
        self.assertFalse(self.retrieval(ctx, watch).last_success_at)
        self.assertIsNone(ctx.store.find_completed_request(ctx.owner_id, watch.watch_id, request.event_id, watch.version))

    def test_database_fully_readonly_reports_audit_and_release_failures(self):
        ctx, watch, request = self.setup_case()
        save = ctx.store.save_run
        def save_initial_then_readonly(run):
            save(run)
            ctx.store.conn.execute("PRAGMA query_only=ON")
        try:
            with patch.object(ctx.store, "save_run", side_effect=save_initial_then_readonly):
                with self.assertRaises(RuntimeError) as caught:
                    self.run_root(ctx, watch, request)
            message = str(caught.exception)
            self.assertIn("异常收尾无法持久化", message)
            self.assertIn("租约释放失败", message)
            run = ctx.store.list_runs(watch.watch_id)[0]
            self.assertEqual(run.status, "running")
            self.assertFalse(self.retrieval(ctx, watch).last_success_at)
            self.assertIsNone(ctx.store.find_completed_request(ctx.owner_id, watch.watch_id,
                                                             request.event_id, watch.version))
            self.assertTrue(ctx.store.get_execution(ctx.owner_id, watch.watch_id).lease_owner,
                            "Read-only storage cannot release a persisted lease; report it honestly")
        finally:
            ctx.store.conn.execute("PRAGMA query_only=OFF")
            execution = ctx.store.get_execution(ctx.owner_id, watch.watch_id)
            CheckService(ctx).release_lease(watch.watch_id, execution.lease_owner)
        ctx.model = Planner()
        recovered = self.run_root(ctx, watch, request)
        self.assertEqual((recovered.status, recovered.decision.value), ("committed", "matched"))

    def test_real_model_error_never_uses_offline_fallback_to_claim_success(self):
        for mode in ("builtin", "qwenpaw"):
            with self.subTest(mode=mode):
                ctx, watch, request = self.setup_case(mode, documents=False)
                ctx.model = Planner(ModelError("controlled request timed out", category="request_timeout"))
                failed = self.run_root(ctx, watch, request)
                self.assertEqual((failed.status, failed.source_status), ("failed", "incomplete"))
                self.assertEqual(ctx.source.search_calls, 0)
                self.assertEqual(failed.runtime["model_name"], Planner.model)
                self.assertEqual(failed.runtime["model_requests"], 1)
                self.assertIn("controlled request timed out", failed.error)
                if mode == "builtin":
                    self.assertEqual(failed.runtime["error_category"], "request_timeout")
                    self.assertEqual(failed.runtime["offline_planning_reasons"], [])
                self.assert_retry(ctx, watch, request, failed)

    def test_non_timeout_model_error_keeps_actual_category(self):
        ctx, watch, request = self.setup_case(documents=False)
        ctx.model = Planner(ModelError("controlled malformed model response", category="response_truncated"))
        result = self.run_root(ctx, watch, request)
        self.assertEqual((result.status, result.source_status), ("failed", "incomplete"))
        self.assertEqual(result.runtime["error_category"], "response_truncated")
        self.assertEqual(ctx.source.search_calls, 0)

    def test_explicit_offline_planner_remains_valid_and_diagnostic(self):
        ctx, watch, request = self.setup_case(documents=False)
        class Offline:
            name = "explicit-offline"
            def plan_tool_call(self, *args, **kwargs):
                return None
        ctx.model = Offline()
        result = self.run_root(ctx, watch, request)
        self.assertEqual((result.status, result.source_status), ("committed", "no_material"))
        self.assertEqual(ctx.source.search_calls, 1)
        self.assertEqual(result.runtime["planner_failures"], [])
        self.assertTrue(result.runtime["offline_planning_reasons"])

    def test_missing_receipt_cannot_be_hidden_by_empty_queue_or_budget(self):
        ctx, watch, _request = self.setup_case()
        state = {"window_docs": list(ctx.source.docs.values()), "document_states": {},
                 "pending_documents": [], "done_doc_ids": []}
        self.assertEqual(unread_document_ids(state), {"fault-doc"})
        budget = Budget(2, 2, 10, 3, 1)
        budget.rounds = budget.tool_calls = 2
        trace = [{"tool": "fetch_disclosures", "ok": True},
                 {"tool": "read_project_evidence", "ok": False, "error": "write failed"}]
        self.assertTrue(CheckService(ctx)._note_completion_gap(state, trace, budget))
        self.assertTrue(state["incomplete"])


if __name__ == "__main__":
    unittest.main()
