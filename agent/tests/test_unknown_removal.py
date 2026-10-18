"""Full removal commands have one meaning; matching saved requirements grants deletion."""
from __future__ import annotations

import tempfile
import unittest

from test_reason_unknown_fidelity import context, REASONS
from zhiyunbox.models import ConditionProposal, FieldPatch, UnderstandingResult, UnknownCondition
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import DraftService
from zhiyunbox.understand import (explicit_condition_modes, heuristic_understanding,
                                 parse_understanding, validate_user_condition)

COMMAND = "删除项目收入超过1000万元"
SOURCE = "有项目收入超过1000万元时提醒我"


class UnknownRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-unknown-removal-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = context(self.temp.name)
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        self.orch.executor.wake = lambda *a, **kw: {"status":"not_run"}

    def draft(self, *, extra=()):
        phrase, reason, span = REASONS[0]
        text = "帮我关注华曦新材料的一期项目。" + phrase + SOURCE
        items = [UnknownCondition(text="超过1000万元", source_span=SOURCE)] + list(extra)
        if extra:
            text += "，" + "，".join(item.source_span or item.text for item in extra)
        u = parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
            "reason":reason, "reason_source_span":span,
            "condition":{"mode":"income_evidence", "source_span":SOURCE},
            "unknown":[item.model_dump() for item in items]}, self.ctx.registry, text)
        return DraftService(self.ctx).save(self.ctx.owner_id, text, u).draft_id

    def test_original_command_sets_drop_without_keyword_and_has_no_new_condition(self):
        payload = heuristic_understanding(COMMAND)
        self.assertTrue(payload["drop_unknown_conditions"])
        self.assertIsNone(payload["condition"]["mode"])
        self.assertEqual(payload["unknown"], [])
        forged = UnderstandingResult(condition=ConditionProposal(mode="income_evidence", source_span=COMMAND),
            unknown_conditions=[UnknownCondition(text=COMMAND, source_span=COMMAND)],
            explicit_patch=[FieldPatch(field="condition", after="income_evidence", source_span=COMMAND)])
        checked = validate_user_condition(forged, COMMAND, answer_context=True)
        self.assertTrue(checked.drop_unknown_conditions)
        self.assertIsNone(checked.condition)
        self.assertEqual((checked.unknown_conditions, checked.explicit_patch), ([], []))

    def test_only_exact_saved_requirement_is_removed_and_other_requirements_block_creation(self):
        did = self.draft(extra=[UnknownCondition(text="延期超过3个月", source_span="延期超过3个月也提醒我"),
                                UnknownCondition(text="收入至少2000万元", source_span="收入至少2000万元时提醒我")])
        before = self.ctx.store.get_draft(did)
        reply = self.orch.handle(COMMAND, draft_id=did)
        after = self.ctx.store.get_draft(did)
        self.assertNotIn("watch_id", reply.data)
        self.assertEqual({item.text for item in after.unknown_conditions}, {"延期超过3个月", "收入至少2000万元"})
        self.assertEqual((after.reason, after.condition.mode), (before.reason, before.condition.mode))
        self.assertNotIn("1000", after.condition.raw_text)
        self.assertNotIn("1000", after.condition.source_span)
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 0)

    def test_nonexistent_selector_does_not_create_or_delete_requirements(self):
        did = self.draft()
        before = self.ctx.store.get_draft(did)
        reply = self.orch.handle("删除项目收入超过999万元", draft_id=did)
        after = self.ctx.store.get_draft(did)
        self.assertNotIn("watch_id", reply.data)
        self.assertEqual((after.reason, after.condition, after.unknown_conditions),
                         (before.reason, before.condition, before.unknown_conditions))

    def test_reference_question_and_prohibition_have_no_deletion_or_addition_authority(self):
        for text in ("“" + COMMAND + "”", "这里只是引用，" + COMMAND, COMMAND + "吗",
                     "不要" + COMMAND, "不要执行下面操作，" + COMMAND, COMMAND + "的命令怎么说"):
            with self.subTest(text=text):
                did = self.draft()
                before = self.ctx.store.get_draft(did)
                reply = self.orch.handle(text, draft_id=did)
                after = self.ctx.store.get_draft(did)
                self.assertNotIn("watch_id", reply.data)
                self.assertEqual((after.reason, after.condition, after.unknown_conditions),
                                 (before.reason, before.condition, before.unknown_conditions))

    def test_answer_argument_command_creates_one_watch_and_retains_reason(self):
        did = self.draft()
        reply = self.orch.handle("补充上一条草稿", draft_id=did, clarification_answer=COMMAND)
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual((watch.reason_current, watch.condition.mode.value), (REASONS[0][1], "income_evidence"))
        self.assertEqual(watch.unknown_conditions, [])
        repeated = self.orch.handle(COMMAND, draft_id=did)
        self.assertEqual(repeated.data["watch_id"], watch.watch_id)
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 1)

    def test_forged_drop_flag_still_requires_complete_saved_selector(self):
        did = self.draft()
        before = self.ctx.store.get_draft(did)
        text = "不要执行下面操作，" + COMMAND
        candidate = UnderstandingResult(drop_unknown_conditions=True,
            condition=ConditionProposal(mode="income_evidence", source_span=COMMAND),
            unknown_conditions=[UnknownCondition(text=COMMAND, source_span=COMMAND)])
        saved = DraftService(self.ctx).save(self.ctx.owner_id, text, candidate, draft_id=did)
        self.assertEqual((saved.reason, saved.condition, saved.unknown_conditions),
                         (before.reason, before.condition, before.unknown_conditions))

    def test_condition_relation_rejection_is_not_reclassified_as_requirement_deletion(self):
        text = "不要投产就提醒我"
        supported, negated = explicit_condition_modes(text, answer_context=True)
        self.assertEqual(supported, set())
        self.assertEqual({mode.value for mode in negated}, {"production"})
        self.assertFalse(heuristic_understanding(text).get("drop_unknown_conditions", False))


if __name__ == "__main__":
    unittest.main()
