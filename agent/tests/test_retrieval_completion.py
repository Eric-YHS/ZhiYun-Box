"""A tool receipt can end retrieval; absence of a receipt cannot grant success.

No external model/network: real CheckService and QwenPaw use a counted planner.
"""
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource, doc
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import Budget, CheckService
from zhiyunbox.extraction import ExtractionResult
from zhiyunbox.llm import ModelError
from zhiyunbox.react import LoopResult, ToolCall, retrieval_phase_complete


FETCH = {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}}
READ = {"tool": "read_project_evidence", "arguments": {"document_ids": ["d1"]}}
FETCH_TRACE = [{"tool": "fetch_disclosures", "ok": True, "error": ""}]


class CountedPlanner:
    name = "completion-counted-planner"
    model = "controlled-completion-model"

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def plan_tool_call(self, *args, **kwargs):
        self.calls += 1
        if not self.actions:
            raise ModelError("controlled response truncated", category="response_truncated")
        return self.actions.pop(0)


class CompletionPredicate(unittest.TestCase):
    def complete_state(self):
        return {"fetch_done": True, "fetched": [{"doc_id": "d1"}],
                "window_docs": [doc(1)], "done_doc_ids": ["d1"],
                "document_states": {"d1": {"status": "extracted",
                                             "read_coverage": {"complete": True}}}}

    def test_history_without_this_phase_fetch_cannot_complete(self):
        self.assertFalse(retrieval_phase_complete(self.complete_state(), []))
        self.assertFalse(retrieval_phase_complete(self.complete_state(),
                         [{"tool": "read_project_evidence", "ok": True}]))

    def test_fully_read_or_genuinely_empty_query_can_complete(self):
        self.assertTrue(retrieval_phase_complete(self.complete_state(), FETCH_TRACE))
        self.assertTrue(retrieval_phase_complete({"fetch_done": True}, FETCH_TRACE))

    def test_any_gap_pending_partial_failure_or_halt_blocks_local_finish(self):
        for key, value in [("pending_documents", [doc(2)]), ("unfinished_documents", ["d1"]),
                           ("coverage_gap", "missing source page"), ("fetch_error", "offline"),
                           ("incomplete", "partial"), ("_halt", "stale"),
                           ("_budget_stop", "timeout")]:
            with self.subTest(key=key):
                state = self.complete_state()
                state[key] = value
                self.assertFalse(retrieval_phase_complete(state, FETCH_TRACE))
        for report in [{"window_complete": False}, {"errors": ["download failed"]},
                       {"gaps": ["page 4"]}, {"truncated": True}]:
            with self.subTest(report=report):
                state = self.complete_state()
                state["source_report"] = report
                self.assertFalse(retrieval_phase_complete(state, FETCH_TRACE))
        for status in ["extract_failed", "extract_partial", "source_partial", "pending"]:
            with self.subTest(status=status):
                state = self.complete_state()
                state["document_states"]["d1"]["status"] = status
                self.assertFalse(retrieval_phase_complete(state, FETCH_TRACE))
        state = self.complete_state()
        state["document_states"]["d1"]["read_coverage"]["complete"] = False
        self.assertFalse(retrieval_phase_complete(state, FETCH_TRACE))
        self.assertFalse(retrieval_phase_complete(self.complete_state(), FETCH_TRACE +
                         [{"tool": "read_project_evidence", "ok": False, "error": "failed"}]))

    def test_done_id_alone_is_not_a_read_receipt(self):
        state = self.complete_state()
        state["document_states"] = {}
        self.assertFalse(retrieval_phase_complete(state, FETCH_TRACE))

    def test_permitted_budget_prefix_commit_is_not_complete_retrieval(self):
        budget = Budget(2, 2, 10, 3, 1)
        budget.rounds = budget.tool_calls = 2
        state = self.complete_state()
        state["pending_documents"] = [doc(2)]
        trace = FETCH_TRACE + [{"tool": "read_project_evidence", "ok": True}]
        self.assertEqual(CheckService(None)._note_completion_gap(state, trace, budget), "")
        self.assertFalse(retrieval_phase_complete(state, trace))


class RetrievalCompletion(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-completion-test-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="qwenpaw", framework_model="bridge",
                             max_react_rounds=8, max_round_seconds=10, max_tool_seconds=3)
        self.addCleanup(self.ctx.close)
        self.ctx.extractor = RevisionExtractor()
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.watch = seed_watch(self.ctx)

    def run_actions(self, actions):
        self.ctx.model = CountedPlanner(actions)
        return CheckService(self.ctx).run(self.watch.watch_id, "initial")

    def test_full_read_ends_before_extra_formatter_or_model_request(self):
        from zhiyunbox.framework import OpenAIChatFormatter
        formats = []
        original_format = OpenAIChatFormatter.format

        class NativePlanner(CountedPlanner):
            def plan_messages(self, *args, **kwargs):
                return self.plan_tool_call(*args, **kwargs)

        async def format_messages(formatter, messages, *args, **kwargs):
            formats.append(messages)
            return await original_format(formatter, messages, *args, **kwargs)

        self.ctx.model = NativePlanner([FETCH, READ])
        with patch.object(OpenAIChatFormatter, "format", new=format_messages):
            run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual((run.status, run.source_status, run.decision.value),
                         ("committed", "ok", "matched"), run.error)
        self.assertEqual(self.ctx.model.calls, 2)
        self.assertEqual(len(formats), 2)
        self.assertEqual(run.unread_documents, 0)
        self.assertEqual(run.budget["rounds"], 2)
        self.assertEqual(run.runtime["model_requests"], 2)
        self.assertEqual(len(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)

    def test_empty_query_ends_without_terminal_model_request(self):
        self.ctx.source = LocalSource([])
        run = self.run_actions([FETCH])
        self.assertEqual((run.status, run.source_status), ("committed", "no_material"))
        self.assertEqual(self.ctx.model.calls, 1)

    def test_fully_read_document_without_fact_still_uses_business_unresolved(self):
        self.ctx.source = LocalSource([doc(1, "一期项目建设正在进行，尚无新披露。")])
        run = self.run_actions([FETCH, READ])
        self.assertEqual((run.status, run.source_status, run.decision.value),
                         ("committed", "ok", "unresolved"))
        self.assertEqual(self.ctx.model.calls, 2)
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))

    def test_no_query_and_actual_model_error_stay_failed_with_identity_and_cost(self):
        run = self.run_actions([])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertEqual(run.runtime["model_name"], "controlled-completion-model")
        self.assertEqual(run.runtime["model_requests"], 1)
        self.assertEqual(run.budget["rounds"], 1)
        self.assertIn("controlled response truncated", run.error)
        self.assertEqual(run.budget["tool_calls"], 0)

    def test_needed_model_request_after_fetch_can_still_fail(self):
        run = self.run_actions([FETCH])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertEqual(run.runtime["model_name"], "controlled-completion-model")
        self.assertEqual(run.runtime["model_requests"], 2)
        self.assertEqual(run.budget["rounds"], 2)
        self.assertEqual(run.unread_documents, 1)
        self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id))

    def test_model_stops_before_fetch_is_incomplete(self):
        run = self.run_actions([{"stop": "done"}])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertIn("没有执行取数", run.error)

    def test_remaining_budget_with_unread_document_does_not_complete(self):
        run = self.run_actions([FETCH, {"stop": "done"}])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertEqual(run.unread_documents, 1)
        self.assertEqual(self.ctx.model.calls, 2)

    def test_partial_source_does_not_complete(self):
        document = self.ctx.source.docs["d1"]
        document.coverage_complete = False
        run = self.run_actions([FETCH, READ])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertEqual(len(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)), 0)

    def test_partial_extraction_and_failed_fetch_do_not_complete(self):
        with patch.object(self.ctx.extractor, "extract", return_value=ExtractionResult(
                [], {"complete": False, "spans": [[0, 5]], "next_offset": 5}, {})):
            run = self.run_actions([FETCH, READ])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertEqual(run.unread_documents, 1)
        self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id))
        with patch.object(self.ctx.source, "search", side_effect=RuntimeError("source offline")):
            run = self.run_actions([FETCH])
        self.assertEqual(run.status, "failed")
        self.assertIn("source offline", run.error)

    def test_rejected_fetch_arguments_cannot_become_empty_source_success(self):
        run = self.run_actions([{"tool": "fetch_disclosures", "arguments":
                                 {"company_id": "another-company"}}, {"stop": "done"}])
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertIn("未成功执行取数", run.error)
        self.assertEqual(self.ctx.source.queries, [])

    def test_builtin_also_ends_after_read_without_extra_plan(self):
        self.ctx.settings.framework_mode = "builtin"
        run = self.run_actions([FETCH, READ])
        self.assertEqual((run.status, run.decision.value), ("committed", "matched"))
        self.assertEqual(self.ctx.model.calls, 2)
        self.assertEqual(run.budget["rounds"], 2)

    def test_cached_complete_evidence_ends_without_extracting_again(self):
        first = self.run_actions([FETCH, READ])
        self.assertEqual(first.status, "committed")
        with patch.object(self.ctx.extractor, "extract", side_effect=AssertionError("cached evidence")):
            self.ctx.model = CountedPlanner([{"tool": "fetch_disclosures", "arguments":
                                            {"company_id": "huaxi", "since_cursor": ""}}, READ])
            run = CheckService(self.ctx).run(self.watch.watch_id, "source_update")
        self.assertEqual((run.status, run.decision.value), ("committed", "matched"), run.error)
        self.assertEqual(self.ctx.model.calls, 2)
        self.assertEqual(len(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)

    def test_second_phase_cannot_borrow_first_successful_fetch(self):
        retrieval = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id)
                         if t.kind.value == "retrieval")
        retrieval.source_cursors_by_provider[self.ctx.source.source_id] = "2026-08-01|d9"
        self.ctx.store.save_task(retrieval)
        calls = []

        def loop(watch, budget, state, goal, admission=None):
            calls.append(goal)
            if len(calls) == 1:
                state.update(fetch_done=True, pending_documents=[], fetched=[], window_docs=[])
                return LoopResult(calls=[ToolCall("fetch_disclosures", {}, True)], state=state)
            return LoopResult(state=state, stop_reason="model stops without widening query")

        service = CheckService(self.ctx)
        with patch.object(service, "_run_retrieval_loop", side_effect=loop):
            run = service.run(self.watch.watch_id, "initial")
        self.assertEqual(len(calls), 2)
        self.assertEqual((run.status, run.source_status), ("failed", "incomplete"))
        self.assertIn("没有执行取数", run.error)
        updated = self.ctx.store.get_task(retrieval.task_id)
        self.assertFalse(updated.last_success_at)
        self.assertEqual(updated.source_cursors_by_provider, retrieval.source_cursors_by_provider)

    def test_second_phase_actually_widens_then_reads_and_commits(self):
        retrieval = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id)
                         if t.kind.value == "retrieval")
        retrieval.source_cursors_by_provider[self.ctx.source.source_id] = "2026-08-01|d9"
        self.ctx.store.save_task(retrieval)
        run = self.run_actions([FETCH, {"tool": "fetch_disclosures", "arguments":
                                     {"company_id": "huaxi", "since_cursor": ""}}, READ])
        self.assertEqual((run.status, run.decision.value), ("committed", "matched"), run.error)
        self.assertEqual(self.ctx.source.queries, ["2026-08-01|d9", ""])
        self.assertEqual(self.ctx.model.calls, 3)
        self.assertEqual(run.budget["rounds"], 3)


if __name__ == "__main__":
    unittest.main()
