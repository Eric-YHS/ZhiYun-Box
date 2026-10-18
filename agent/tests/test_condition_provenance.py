"""候选条件须有用户语义支持，不能从关注理由猜测；模型与直接业务入口相同。"""
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_business_rules import fresh_ctx
from zhiyunbox.models import ConditionProposal, DraftStatus, FieldPatch, UnderstandingResult, UnknownCondition
from zhiyunbox.services import DraftService
from zhiyunbox.understand import parse_understanding, validate_user_condition


class ConditionProvenanceTests(unittest.TestCase):
    def test_complete_input_support_and_negation_controls(self):
        cases = [
            ("帮我盯住华曦新材料的一期项目，看好它的新增产能", "income_evidence", False, None),
            ("帮我盯住远澜智控的精密结构件扩产项目，担心客户集中风险", "income_evidence", False, None),
            ("帮我盯住华曦新材料的一期项目，因为看好正式投产后的新增产能", "production", False, None),
            ("帮我盯住华曦新材料的一期项目，因为看好它未来的收入增长", "income_evidence", False, None),
            ("不要在正式投产时提醒我", "production", False, None),
            ("不要在有项目收入证据时提醒我", "income_evidence", False, None),
            ("有人说‘正式投产时提醒我’，这里只记录这句话", "production", False, None),
            ("正式投产时提醒我", "production", False, "production"),
            ("有已实现的项目营业收入证据时提醒我", "income_evidence", False, "income_evidence"),
            ("等这条产线正式投产再告诉我", "production", False, "production"),
            ("这条产线有了营业收入再叫我", "income_evidence", False, "income_evidence"),
            ("不是投产就提醒，而是有项目收入证据时才通知我", "income_evidence", False, "income_evidence"),
            ("不是投产就提醒，而是有项目收入证据时才通知我", "production", False, None),
            ("把条件改成有项目收入证据", "income_evidence", False, "income_evidence"),
            ("正式投产", "production", True, "production"),
            ("有项目收入证据", "income_evidence", True, "income_evidence"),
            ("收入证据", "income_evidence", False, None),
            ("帮我盯住这条产线能否贡献收入", "income_evidence", False, "income_evidence"),
            ("正式投产时提醒，有收入证据也提醒", "income_evidence", False, None),
        ]
        for text, candidate, answer_context, expected in cases:
            with self.subTest(text=text, candidate=candidate):
                u = UnderstandingResult(condition=ConditionProposal(mode=candidate, source_span=text))
                result = validate_user_condition(u, text, answer_context=answer_context)
                self.assertEqual(result.condition.mode.value if result.condition.mode else None, expected)

    def test_rejected_candidate_cannot_survive_as_patch_or_invented_question(self):
        text = "帮我盯住华曦新材料的一期项目，看好它的新增产能"
        u = UnderstandingResult(condition=ConditionProposal(mode="income_evidence", source_span="看好它的新增产能"),
                                question="一期项目是否已经贡献收入", question_source_span="帮我盯住华曦新材料的一期项目",
                                explicit_patch=[FieldPatch(field="condition", after="income_evidence"),
                                                FieldPatch(field="question", after="是否贡献收入")])
        checked = validate_user_condition(u, text)
        self.assertIsNone(checked.condition.mode)
        self.assertEqual((checked.question, checked.question_source_span, checked.explicit_patch), ("", "", []))
        self.assertEqual(u.condition.mode.value, "income_evidence")  # 校验不篡改原始模型候选。

    def test_explicit_user_question_is_retained(self):
        text = "帮我盯住这条产线能否贡献收入"
        u = UnderstandingResult(question="这条产线是否贡献收入", question_source_span=text,
                                condition=ConditionProposal(mode="income_evidence"))
        self.assertEqual(validate_user_condition(u, text).question, u.question)

    def test_reason_is_not_an_unknown_condition_but_explicit_unsupported_trigger_remains(self):
        u = UnderstandingResult(unknown_conditions=[
            UnknownCondition(text="客户集中风险", source_span="担心客户集中风险"),
            UnknownCondition(text="延期超过3个月", source_span="如果延期超过3个月也提醒我")])
        text = "帮我盯住远澜智控的精密结构件扩产项目，担心客户集中风险，如果延期超过3个月也提醒我"
        self.assertEqual([item.text for item in validate_user_condition(u, text).unknown_conditions], ["延期超过3个月"])
        self.assertEqual(validate_user_condition(u, "正式投产", answer_context=True).unknown_conditions, [])

    def test_explicit_condition_patch_keeps_supported_mode_with_model_chinese_label(self):
        u = UnderstandingResult(condition=ConditionProposal(mode="income_evidence"),
                                explicit_patch=[FieldPatch(field="condition", after="项目收入证据"),
                                                FieldPatch(field="reason", after="现金回款")])
        checked = validate_user_condition(u, "改成有项目收入证据时提醒，理由改为现金回款")
        self.assertEqual([patch.field for patch in checked.explicit_patch], ["condition", "reason"])

    def test_forged_business_candidate_stays_pending_and_preserves_reason(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as cleanup:
            ctx = fresh_ctx(folder, framework_mode="builtin")
            cleanup.callback(ctx.close)
            text = "帮我盯住华曦新材料的一期项目，看好它的新增产能"
            u = parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
                                     "question":"一期项目是否贡献收入", "question_source_span":"帮我盯住华曦新材料的一期项目",
                                     "reason":"看好它的新增产能", "reason_source_span":"看好它的新增产能",
                                     "condition":{"mode":"income_evidence", "source_span":"看好它的新增产能"}}, ctx.registry, text)
            service = DraftService(ctx)
            draft = service.save(ctx.owner_id, text, u)
            self.assertEqual(draft.status, DraftStatus.NEEDS_CLARIFICATION)
            self.assertIn("condition", draft.missing_required_fields)
            self.assertIsNone(draft.condition)
            self.assertEqual((draft.reason, draft.original_user_text, draft.question), ("看好它的新增产能", text, ""))
            self.assertEqual(ctx.store.list_watches(ctx.owner_id), [])
            answer = UnderstandingResult(condition=ConditionProposal(mode="production", source_span="正式投产"))
            completed = service.save(ctx.owner_id, "补充上一条草稿", answer, draft_id=draft.draft_id, clarification_answer="正式投产")
            self.assertEqual(completed.status, DraftStatus.READY)
            self.assertEqual((completed.condition.mode.value, completed.reason), ("production", draft.reason))
            negative = UnderstandingResult(condition=ConditionProposal(mode="production", source_span="投产"))
            stopped = service.save(ctx.owner_id, "不要在投产时提醒我", negative, draft_id=draft.draft_id)
            self.assertIsNone(stopped.condition)
            self.assertEqual(stopped.status, DraftStatus.NEEDS_CLARIFICATION)


if __name__ == "__main__":
    unittest.main()
