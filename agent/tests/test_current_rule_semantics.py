"""Derived questions and current rule provenance change together, without touching reasons."""
from __future__ import annotations

import json
import tempfile
import unittest

from test_business_rules import fresh_ctx
from zhiyunbox.models import UnknownCondition, WatchDraft
from zhiyunbox.services import ChangeService, DraftService, WatchService
from zhiyunbox.understand import heuristic_understanding, parse_understanding

FIRST = ("帮我关注华曦新材料的一期项目，正式投产时提醒我。"
         "由于我需要评估新增产能兑现进度，我想持续关注这个项目。")
CORRECTION = "改为有项目收入证据时提醒我"
THRESHOLD = "帮我盯住华曦新材料的一期项目，有项目收入超过1000万元时提醒我"
DELETION = "删除项目收入超过1000万元"


class CurrentRuleSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-current-rule-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.changes = ChangeService(self.ctx)

    def watch(self, question="", source=""):
        u = parse_understanding(heuristic_understanding(FIRST), self.ctx.registry, FIRST)
        draft = DraftService(self.ctx).save(self.ctx.owner_id, FIRST, u)
        if question:
            draft.question, draft.question_source_span = question, source
            self.ctx.store.save_draft(draft)
        return WatchService(self.ctx).create_from_draft(draft)[0]

    def change(self, watch, patch=None, sources=None):
        change = self.changes.propose(watch.watch_id, patch or {"condition":"income_evidence"},
                                      sources or {"condition":CORRECTION})
        return self.changes.apply(change.change_id)

    def test_actual_derived_question_and_condition_source_update_and_undo_exactly(self):
        watch = self.watch()
        original = watch.model_dump(mode="json")
        change, applied = self.change(watch)
        self.assertIn("收入", applied.question)
        self.assertNotIn("投产", applied.question)
        self.assertEqual(applied.question_source, "derived_from_condition")
        self.assertEqual(applied.condition.raw_text, applied.condition.label())
        self.assertEqual(applied.condition.source_span, CORRECTION)
        self.assertEqual(change.after, {"condition":"income_evidence"})
        self.assertEqual((applied.reason_current, applied.reason_source),
                         (watch.reason_current, watch.reason_source))
        loaded = self.ctx.store.get_change(change.change_id)
        self.assertEqual(loaded.field_states_by_watch[watch.watch_id]["before"]["condition"], original["condition"])
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual((restored.question, restored.question_source, restored.condition.model_dump(mode="json")),
                         (original["question"], original["question_source"], original["condition"]))

    def test_independent_question_and_reason_are_not_changed_or_locked_by_condition_undo(self):
        watch = self.watch("该项目订单兑现速度如何", "我想知道该项目订单兑现速度如何")
        change, applied = self.change(watch)
        self.assertNotIn("question", change.field_states_by_watch[watch.watch_id]["after"])
        self.assertEqual((applied.question, applied.question_source), (watch.question, watch.question_source))
        self.change(applied, {"question":"该项目回款怎样"}, {"question":"我想知道该项目回款怎样"})
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual((restored.question, restored.question_source), ("该项目回款怎样", "我想知道该项目回款怎样"))
        self.assertEqual((restored.reason_current, restored.reason_source), (watch.reason_current, watch.reason_source))

    def test_explicit_question_with_missing_span_is_not_mislabeled_as_derived(self):
        watch = self.watch("该项目订单兑现速度如何")
        self.assertEqual(watch.question_source, "")
        _, applied = self.change(watch)
        self.assertEqual((applied.question, applied.question_source), (watch.question, ""))

    def test_later_explicit_question_prevents_undo_of_the_derived_question(self):
        watch = self.watch()
        change, applied = self.change(watch)
        _, latest = self.change(applied, {"question":"该项目订单兑现怎样"}, {"question":"我想知道该项目订单兑现怎样"})
        state = latest.model_dump(mode="json")
        _, current, conflicts = self.changes.undo(change.change_id)
        self.assertTrue(conflicts)
        self.assertEqual(current.model_dump(mode="json"), state)
        self.assertEqual(self.ctx.store.get_change(change.change_id).status, "applied")

    def test_source_only_conflict_prevents_undo_without_overwriting_a_later_source(self):
        watch = self.watch()
        change, applied = self.change(watch)
        applied.condition.source_span = "后来单独确认的收入要求"
        self.ctx.store.save_watch(applied)
        _, current, conflicts = self.changes.undo(change.change_id)
        self.assertTrue(conflicts)
        self.assertEqual(current.condition.source_span, "后来单独确认的收入要求")
        self.assertEqual(current.condition.mode.value, "income_evidence")

    def test_same_question_text_can_become_explicit_and_undo_restores_derived_source(self):
        watch = self.watch()
        question = watch.question
        source = "我的独立问题就是" + question
        change, applied = self.change(watch, {"question":question}, {"question":source})
        self.assertEqual(applied.question_source, source)
        self.assertEqual(applied.version, watch.version + 1)
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual((restored.question, restored.question_source), (question, "derived_from_condition"))

    def test_batch_derived_questions_use_each_project_and_preserve_explicit_target(self):
        first = self.watch()
        second_draft = WatchDraft(draft_id="draft-other", owner_id=self.ctx.owner_id, status="ready",
            resolved_company_id="yuanlan", resolved_project_id="yuanlan-p2",
            resolved_project_name="精密结构件扩产项目", question="该项目客户结构如何",
            question_source_span="我想知道该项目客户结构如何", condition={"mode":"production"})
        second = WatchService(self.ctx).create_from_draft(second_draft)[0]
        change = self.changes.propose(first.watch_id, {"condition":"income_evidence"}, {"condition":CORRECTION},
                                      target_watch_ids=[first.watch_id, second.watch_id])
        self.changes.apply(change.change_id, confirmation_token=change.confirmation_token)
        first_current, second_current = (self.ctx.store.get_watch(w.watch_id) for w in (first,second))
        self.assertEqual(first_current.question, first.project_name + "是否已产生可核实的收入证据")
        self.assertEqual((second_current.question, second_current.question_source),
                         (second.question, second.question_source))
        self.changes.undo(change.change_id)
        self.assertEqual(self.ctx.store.get_watch(first.watch_id).condition, first.condition)
        self.assertEqual(self.ctx.store.get_watch(second.watch_id).condition, second.condition)

    def test_legacy_change_without_field_snapshots_still_undoes_mode(self):
        watch = self.watch()
        change, _ = self.change(watch)
        change.field_states_by_watch = {}
        self.ctx.store.save_change(change)
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual(restored.condition.mode.value, "production")
        self.assertEqual((restored.question, restored.question_source), (watch.question, "derived_from_condition"))
        self.assertEqual(restored.condition.source_span, "")  # old missing history cannot be invented

    def test_legacy_preview_changes_derived_question_in_both_directions(self):
        watch = self.watch()
        change = self.changes.propose(watch.watch_id, {"condition":"income_evidence"}, {"condition":CORRECTION})
        change.field_states_by_watch = {}
        self.ctx.store.save_change(change)
        _, applied = self.changes.apply(change.change_id)
        self.assertEqual(applied.question, watch.project_name + "是否已产生可核实的收入证据")
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual(restored.question, watch.question)
        independent = self.watch("该项目订单兑现速度如何", "订单兑现问题原话")
        change = self.changes.propose(independent.watch_id, {"condition":"income_evidence"}, {"condition":CORRECTION})
        change.field_states_by_watch = {}
        self.ctx.store.save_change(change)
        _, applied = self.changes.apply(change.change_id)
        self.assertEqual((applied.question, applied.question_source), (independent.question, independent.question_source))

    def test_batch_two_derived_projects_keep_their_own_questions(self):
        first = self.watch()
        second_draft = WatchDraft(draft_id="draft-second-derived", owner_id=self.ctx.owner_id, status="ready",
            resolved_company_id="yuanlan", resolved_project_id="yuanlan-p2",
            resolved_project_name="精密结构件扩产项目", condition={"mode":"production"})
        second = WatchService(self.ctx).create_from_draft(second_draft)[0]
        change = self.changes.propose(first.watch_id, {"condition":"income_evidence"}, {"condition":CORRECTION},
                                      target_watch_ids=[first.watch_id, second.watch_id])
        self.changes.apply(change.change_id, confirmation_token=change.confirmation_token)
        for original in (first, second):
            self.assertEqual(self.ctx.store.get_watch(original.watch_id).question,
                             original.project_name + "是否已产生可核实的收入证据")
        self.changes.undo(change.change_id)
        for original in (first, second):
            self.assertEqual(self.ctx.store.get_watch(original.watch_id).question, original.question)

    def test_batch_noop_target_preserves_later_rule_but_restores_removed_requirement(self):
        first = self.watch()
        _, first = self.change(first)
        second_draft = WatchDraft(draft_id="draft-noop", owner_id=self.ctx.owner_id, status="ready",
            resolved_company_id="yuanlan", resolved_project_id="yuanlan-p2",
            resolved_project_name="精密结构件扩产项目", condition={"mode":"production"})
        second = WatchService(self.ctx).create_from_draft(second_draft)[0]
        second.unknown_conditions = [UnknownCondition(text="延期超过3个月", source_span="延期超过3个月也提醒我")]
        self.ctx.store.save_watch(second)
        change = self.changes.propose(first.watch_id, {"condition":"production"}, {"condition":"改回正式投产"},
            target_watch_ids=[first.watch_id, second.watch_id], drop_unknown_texts=["延期超过3个月"])
        applied, _ = self.changes.apply(change.change_id, confirmation_token=change.confirmation_token)
        self.assertEqual(applied.changed_watch_ids, [first.watch_id])
        _, later = self.change(self.ctx.store.get_watch(second.watch_id))
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual(restored.condition.mode.value, "income_evidence")
        other = self.ctx.store.get_watch(second.watch_id)
        self.assertEqual((other.condition, other.question, other.question_source),
                         (later.condition, later.question, later.question_source))
        self.assertEqual([item.text for item in other.unknown_conditions], ["延期超过3个月"])
        undo_requests = [event for event in self.ctx.store.list_outbox(self.ctx.owner_id)
                        if event.kind == "check.requested" and event.payload.get("change_id") == change.change_id
                        and event.payload.get("undo")]
        self.assertEqual([event.watch_id for event in undo_requests], [first.watch_id])

    def test_cancel_preview_and_repeat_apply_keep_state_and_event_counts(self):
        watch = self.watch()
        change = self.changes.propose(watch.watch_id, {"condition":"income_evidence"}, {"condition":CORRECTION},
                                      force_confirmation=True)
        state = watch.model_dump(mode="json")
        count = len(self.ctx.store.list_outbox(self.ctx.owner_id))
        self.changes.reject(change.change_id)
        with self.assertRaises(ValueError):
            self.changes.apply(change.change_id, confirmation_token=change.confirmation_token)
        self.assertEqual(self.ctx.store.get_watch(watch.watch_id).model_dump(mode="json"), state)
        self.assertEqual(len(self.ctx.store.list_outbox(self.ctx.owner_id)), count)

    def test_removed_threshold_has_current_semantics_and_saved_original_authorization(self):
        source = "有项目收入超过1000万元时提醒我"
        u = parse_understanding({"intent":"create_watch", "company_ref":"华曦新材料", "project_ref":"一期项目",
            "condition":{"mode":"income_evidence", "raw_text":"有项目收入超过1000万元", "source_span":source},
            "unknown":[{"text":"超过1000万元", "source_span":source}]}, self.ctx.registry, THRESHOLD)
        draft = DraftService(self.ctx).save(self.ctx.owner_id, THRESHOLD, u)
        reply = parse_understanding(heuristic_understanding(DELETION), self.ctx.registry, DELETION)
        completed = DraftService(self.ctx).save(self.ctx.owner_id, DELETION, reply, draft_id=draft.draft_id)
        self.assertEqual(completed.original_user_text, THRESHOLD)
        self.assertEqual(completed.clarification_answers[-1]["answer"], DELETION)
        self.assertIn("项目收入超过1000万元", completed.clarification_answers[-1]["removed_unknown"])
        self.assertEqual(completed.condition.raw_text, completed.condition.label())
        self.assertEqual(completed.condition.source_span, "")  # derived, no fabricated literal evidence
        created = WatchService(self.ctx).create_from_draft(completed)[0]
        record = json.loads(self.ctx.store.conn.execute("SELECT data FROM business_event WHERE object_id=?", (created.watch_id,)).fetchone()[0])
        self.assertEqual(record["original_user_text"], THRESHOLD)
        self.assertEqual(record["confirmed_fields"]["clarification_answers"][-1]["answer"], DELETION)
        self.assertEqual(created.reason_current, "")

    def test_repeated_apply_keeps_one_cause_event_and_unrelated_field_undo_is_safe(self):
        watch = self.watch()
        change, applied = self.change(watch)
        self.changes.apply(change.change_id)
        events = [event for event in self.ctx.store.list_outbox(self.ctx.owner_id)
                  if event.kind == "check.requested" and event.payload.get("change_id") == change.change_id]
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].watch_id, events[0].version), (watch.watch_id, applied.version))
        self.change(applied, {"reason":"关注现金回收"}, {"reason":"关注现金回收"})
        _, restored, conflicts = self.changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual(restored.reason_current, "关注现金回收")


if __name__ == "__main__":
    unittest.main()
