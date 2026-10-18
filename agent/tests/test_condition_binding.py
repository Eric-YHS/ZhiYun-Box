"""条件动作绑定与理由/问题的共同准入，使用原始用户出处及真实业务状态。"""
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


class ConditionBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-binding-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        self.orch.executor.wake = lambda *a, **kw: {"status":"not_run"}

    def candidate(self, text, mode, **fields):
        return parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
                                    "condition":{"mode":mode, "raw_text":text, "source_span":text}, **fields}, self.ctx.registry, text)

    def test_relation_denial_has_no_preposition_requirement_and_does_not_kill_replacement(self):
        for text, candidate, expected in [("不要投产就提醒我", "production", None),
                                           ("别投产就提醒我", "production", None),
                                           ("不要投产就提醒，有收入再提醒", "income_evidence", "income_evidence"),
                                           ("不要收入就提醒，正式投产再提醒", "production", "production")]:
            with self.subTest(text=text):
                u = validate_user_condition(self.candidate(text, candidate), text)
                self.assertEqual(u.condition.mode.value if u.condition.mode else None, expected)

    def test_scope_exclusions_need_no_punctuation_and_attention_commands_are_positive(self):
        for text, mode in [("有项目收入时提醒我但别用预测收入", "income_evidence"),
                           ("正式投产时提醒我但不要把试生产当投产", "production"),
                           ("别忘了投产时提醒我", "production"),
                           ("不要忽略明确收入证据", "income_evidence")]:
            with self.subTest(text=text):
                u = validate_user_condition(self.candidate(text, mode), text)
                self.assertEqual(u.condition.mode.value, mode)
                self.assertEqual(u.unknown_conditions, [])

    def test_zero_amount_noun_binding_stays_unsupported(self):
        for phrase in ("收入金额为零", "收入数额仅为0万元", "营业收入实现了0万元"):
            text = "帮我盯住华曦新材料的一期项目，" + phrase + "时提醒我"
            saved = DraftService(self.ctx).save(self.ctx.owner_id, text, self.candidate(text, "income_evidence"))
            draft = self.ctx.store.get_draft(saved.draft_id)
            self.assertIsNone(draft.condition)
            self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
            self.assertTrue(any(phrase in item.text for item in draft.unknown_conditions))

    def test_revenue_threshold_blocks_creation_and_survives_as_original_requirement(self):
        for suffix in ("有项目收入超过1000万元时提醒我", "有项目收入时提醒我但收入超过1000万元"):
            text = "帮我盯住华曦新材料的一期项目，" + suffix
            saved = DraftService(self.ctx).save(self.ctx.owner_id, text, self.candidate(text, "income_evidence"))
            draft = self.ctx.store.get_draft(saved.draft_id)
            self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
            self.assertTrue(any("超过1000万元" in item.text for item in draft.unknown_conditions))
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_actual_misplaced_reason_payload_is_grounded_as_reason_not_question(self):
        text = "帮我盯住远澜智控的精密结构件扩产项目，担心客户集中风险"
        u = parse_understanding({"intent":"create_watch", "company_ref":"远澜智控", "project_ref":"精密结构件扩产项目",
                                 "question":"担心客户集中风险", "question_source_span":"担心客户集中风险", "reason":""}, self.ctx.registry, text)
        draft = DraftService(self.ctx).save(self.ctx.owner_id, text, u)
        self.assertEqual((draft.reason, draft.reason_source_span), ("担心客户集中风险", "担心客户集中风险"))
        self.assertEqual((draft.question, draft.question_source_span), ("", ""))
        self.assertIn("condition", draft.missing_required_fields)

    def test_unfounded_model_reason_and_patch_cannot_override_current_reason(self):
        reply = self.orch.handle("帮我盯住华曦新材料的一期项目，看好新增产能")
        did = reply.data["draft_id"]
        class Model:
            def complete_json(self, *a, **kw):
                return {"intent":"create_watch", "reason":"盈利将翻倍", "reason_source_span":"正式投产",
                        "condition":{"mode":"production", "source_span":"正式投产"},
                        "explicit_patch":[{"field":"reason", "after":"盈利将翻倍", "source_span":"正式投产"}]}
        self.ctx.model = Model()
        answer = self.orch.handle("正式投产", draft_id=did)
        watch = self.ctx.store.get_watch(answer.data["watch_id"])
        self.assertEqual(watch.reason_current, "看好新增产能")
        checked = validate_user_condition(self.candidate("正式投产", "production", reason="看好新增产能", reason_source_span="看好新增产能"), "正式投产", answer_context=True)
        self.assertEqual((checked.reason, checked.reason_source_span), ("", ""))

    def test_explicit_question_cannot_be_reclassified_as_reason(self):
        text = "帮我盯住华曦新材料的一期项目能否贡献收入"
        checked = validate_user_condition(self.candidate(text, "income_evidence", question="一期项目能否贡献收入", question_source_span=text,
                                                        reason="能否贡献收入", reason_source_span="能否贡献收入"), text)
        self.assertEqual(checked.question, "一期项目能否贡献收入")
        self.assertEqual(checked.reason, "")
        question = "你觉得这个项目能否贡献收入？"
        self.assertEqual(validate_user_condition(self.candidate(question, None, reason="觉得这个项目能否贡献收入"), question).reason, "")

    def test_existing_watch_threshold_correction_requires_confirmation_without_changing_rule(self):
        watch = seed_watch(self.ctx)
        class Model:
            def complete_json(self, *a, **kw):
                return {"intent":"correct_watch", "condition":{"mode":"income_evidence", "source_span":"收入超过1000万元时提醒"},
                        "explicit_patch":[{"field":"condition", "after":"income_evidence", "source_span":"收入超过1000万元时提醒"}]}
        self.ctx.model = Model()
        with patch.object(self.orch.executor, "wake") as wake:
            reply = self.orch.handle("把条件改成项目收入超过1000万元时提醒", active_watch_id=watch.watch_id)
        current = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual((current.version, current.condition.mode.value), (1, "production"))
        self.assertTrue(reply.data["pending"])
        self.assertTrue(self.ctx.store.get_change(reply.data["change_id"]).unknown_conditions)
        wake.assert_not_called()

    def test_invented_reason_patch_cannot_change_an_existing_watch(self):
        watch = seed_watch(self.ctx)
        before = self.ctx.store.get_watch(watch.watch_id).model_dump()
        class Model:
            def complete_json(self, *a, **kw):
                return {"intent":"correct_watch", "reason":"盈利将翻倍", "reason_source_span":"提醒条件保持不变",
                        "explicit_patch":[{"field":"reason", "after":"盈利将翻倍", "source_span":"提醒条件保持不变"}]}
        self.ctx.model = Model()
        self.orch.handle("提醒条件保持不变", active_watch_id=watch.watch_id)
        self.assertEqual(self.ctx.store.get_watch(watch.watch_id).model_dump(), before)


if __name__ == "__main__":
    unittest.main()
