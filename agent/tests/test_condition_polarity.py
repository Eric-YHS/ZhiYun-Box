"""事件与提醒分别定肯否；来源排除不能否定正向条件，负向要求留在业务状态。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.models import DraftStatus
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import DraftService
from zhiyunbox.understand import parse_understanding, validate_user_condition


class ConditionPolarityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-polarity-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        self.orch.executor.wake = lambda *a, **kw: {"status":"not_run"}

    def candidate(self, text, mode):
        return parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
                                    "condition":{"mode":mode, "raw_text":text, "source_span":text}}, self.ctx.registry, text)

    def test_negative_missing_zero_requests_remain_unsupported_with_original_requirement(self):
        for clause, mode in [("如果项目还没有收入就提醒我", "income_evidence"),
                             ("尚未正式投产时提醒我", "production"),
                             ("项目收入为零时提醒我", "income_evidence"),
                             ("项目收入证据缺失时提醒我", "income_evidence")]:
            with self.subTest(clause=clause):
                text = "帮我盯住华曦新材料的一期项目，" + clause
                draft = DraftService(self.ctx).save(self.ctx.owner_id, text, self.candidate(text, mode))
                self.assertIsNone(draft.condition)
                self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
                self.assertIn(clause, [u.text for u in draft.unknown_conditions])
                self.assertIn("不支持负向", draft.next_question)
                self.assertEqual(draft.original_user_text, text)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_source_exclusion_and_earlier_negative_reminder_do_not_kill_positive_condition(self):
        for text, mode in [("有收入时提醒，不要拿公司整体收入", "income_evidence"),
                           ("有项目收入证据时提醒，别用预测收入", "income_evidence"),
                           ("正式投产时提醒，不要把试生产当投产", "production"),
                           ("还没有收入先不用提醒，等有项目收入再提醒我", "income_evidence"),
                           ("不是公司收入，而是有项目收入时提醒", "income_evidence")]:
            with self.subTest(text=text):
                u = self.candidate(text, mode)
                # Even if a model invents an unknown from the exclusion, it grants no new requirement.
                from zhiyunbox.models import UnknownCondition
                exclusion = text.split("，")[0 if text.startswith("不是公司") else -1]
                u.unknown_conditions = [UnknownCondition(text=exclusion, source_span=exclusion)]
                checked = validate_user_condition(u, text)
                self.assertEqual(checked.condition.mode.value, mode)
                if "不用提醒" not in text:
                    self.assertEqual(checked.unknown_conditions, [])

    def test_positive_and_negative_additional_trigger_cannot_be_silently_reduced_to_positive(self):
        text = "帮我盯住华曦新材料的一期项目，有项目收入时提醒，收入为零也提醒"
        draft = DraftService(self.ctx).save(self.ctx.owner_id, text, self.candidate(text, "income_evidence"))
        self.assertEqual(draft.condition.mode.value, "income_evidence")
        self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
        self.assertIn("收入为零也提醒", [u.text for u in draft.unknown_conditions])

    def test_negative_watch_correction_keeps_current_rule_and_records_requirement(self):
        watch = seed_watch(self.ctx)
        before = self.ctx.store.get_watch(watch.watch_id)
        tasks = [t.model_dump() for t in self.ctx.store.list_tasks(watch.watch_id)]
        class Model:
            def complete_json(self, *a, **kw):
                return {"intent":"correct_watch", "condition":{"mode":"income_evidence", "source_span":"没有收入"},
                        "explicit_patch":[{"field":"condition", "after":"income_evidence", "source_span":"没有收入"}]}
        self.ctx.model = Model()
        with patch.object(self.orch.executor, "wake") as wake:
            reply = self.orch.handle("把提醒条件改成如果项目还没有收入就提醒我", active_watch_id=watch.watch_id)
        current = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual((current.version, current.condition), (before.version, before.condition))
        self.assertTrue(current.unknown_conditions)
        self.assertIn("还没有收入", current.unknown_conditions[0].text)
        self.assertEqual([t.model_dump() for t in self.ctx.store.list_tasks(watch.watch_id)], tasks)
        self.assertTrue(reply.data["pending_requirement"])
        wake.assert_not_called()

    def test_bound_positive_answer_replaces_negative_condition_but_keeps_other_unknowns(self):
        reply = self.orch.handle("帮我盯住华曦新材料的一期项目，没有项目收入时提醒我，如果延期超过3个月也提醒我")
        did = reply.data["draft_id"]
        self.orch.handle("正式投产", draft_id=did, clarification_answer="正式投产")
        draft = self.ctx.store.get_draft(did)
        self.assertEqual(draft.condition.mode.value, "production")
        self.assertEqual([u.text for u in draft.unknown_conditions], ["延期超过3个月"])
        self.assertIn("没有项目收入", draft.original_user_text)
        final = self.orch.handle("删除延期条件", draft_id=did)
        self.assertIn("watch_id", final.data)

    def test_draft_reminder_cancellation_then_bound_short_answer(self):
        service = DraftService(self.ctx)
        text = "帮我盯住华曦新材料的一期项目，正式投产时提醒我"
        draft = service.save(self.ctx.owner_id, text, self.candidate(text, "production"))
        cancelled = service.save(self.ctx.owner_id, "不要提醒我", self.candidate("不要提醒我", "production"), draft_id=draft.draft_id)
        self.assertIsNone(cancelled.condition)
        self.assertEqual(cancelled.status, DraftStatus.NEEDS_CLARIFICATION)
        chosen = service.save(self.ctx.owner_id, "有项目收入证据", self.candidate("有项目收入证据", "income_evidence"), draft_id=draft.draft_id)
        self.assertEqual(chosen.condition.mode.value, "income_evidence")
        self.assertEqual(chosen.status, DraftStatus.READY)


if __name__ == "__main__":
    unittest.main()
