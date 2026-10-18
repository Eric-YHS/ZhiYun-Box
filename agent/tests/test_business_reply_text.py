"""Human replies over actual isolated business operations, without model/source calls."""
import tempfile
import unittest

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.models import UnknownCondition
from zhiyunbox.orchestrator import Orchestrator, format_change_lines
from zhiyunbox.services import ChangeService


class BusinessReplyTextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zyb-human-reply-")
        self.addCleanup(temporary.cleanup)
        self.ctx = fresh_ctx(temporary.name, framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.calls = []

        def wake(*args, **kwargs):
            self.calls.append((args, kwargs))
            return {"status":"committed", "decision":"unresolved",
                    "decision_reason":"隔离展示验证", "documents":0}

        self.orch.executor.wake = wake
        self.orch.executor.initial_check = lambda *args, **kwargs: {"status":"not_run"}

    def test_actual_correction_keeps_reason_and_exact_reevaluation_root(self):
        created = self.orch.handle("帮我关注华曦新材料的一期项目，正式投产时提醒我。"
            "由于我需要评估新增产能兑现进度，我想持续关注这个项目。")
        watch_id = created.data["watch_id"]
        reply = self.orch.handle("改为有项目收入证据时提醒我，关注理由保持不变", active_watch_id=watch_id)
        current = self.ctx.store.get_watch(watch_id)
        self.assertIn("正式投产时提醒 → 有项目收入证据时提醒", reply.text)
        self.assertIn(current.question, reply.text)
        self.assertIn(current.reason_current, reply.text)
        self.assertNotIn("income_evidence", reply.text)
        self.assertNotIn("unresolved", reply.text)
        self.assertEqual(reply.data["version"], current.version)
        self.assertEqual(reply.data["reevaluation"]["decision"], "unresolved")
        roots = [event for event in self.ctx.store.list_outbox(self.ctx.owner_id)
                 if event.kind == "check.requested" and event.payload.get("change_id") == reply.data["change_id"]]
        self.assertEqual(len(roots), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]["request_event_id"], roots[0].event_id)

    def test_batch_preview_is_readonly_and_generated_commands_remain_usable(self):
        first, second = seed_watch(self.ctx), seed_watch(self.ctx, "yuanlan-p2", "income_evidence")
        second.question = "该项目客户结构如何"
        second.question_source = "我想知道该项目客户结构如何"
        self.ctx.store.save_watch(second)
        change = self.orch.changes.propose(first.watch_id, {"condition":"income_evidence"},
            {"condition":"改为有项目收入证据时提醒"}, target_watch_ids=[first.watch_id, second.watch_id])
        before = [self.ctx.store.get_watch(w.watch_id).model_dump(mode="json") for w in (first,second)]
        reply = self.orch._show_preview(change.change_id)
        self.assertIn(first.company_name, reply.text)
        self.assertIn(second.company_name, reply.text)
        self.assertIn(second.question, reply.text)
        self.assertIn("保持不变", reply.text)
        self.assertNotIn("income_evidence", reply.text)
        self.assertEqual(before, [self.ctx.store.get_watch(w.watch_id).model_dump(mode="json") for w in (first,second)])
        command = next(line.split("：",1)[1] for line in reply.text.splitlines() if line.startswith("确认生效："))
        confirmed = self.orch.handle(command)
        self.assertEqual(self.ctx.store.get_change(change.change_id).status, "applied")
        self.assertEqual(len(self.calls), 1)  # second already had the requested rule
        self.assertIn(second.question, confirmed.text)
        self.assertEqual(confirmed.data["targets"], [first.watch_id, second.watch_id])
        repeated = self.orch.handle(command)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(repeated.data["reevaluations"], [])

        cancel = self.orch.changes.propose(first.watch_id, {"condition":"production"}, {}, force_confirmation=True)
        shown = self.orch._show_preview(cancel.change_id)
        command = next(line.split("：",1)[1] for line in shown.text.splitlines() if line.startswith("取消预览："))
        reply = self.orch.handle(command)
        self.assertTrue(reply.data["cancelled"])
        self.assertEqual(self.ctx.store.get_watch(first.watch_id).condition.mode.value, "income_evidence")
        self.assertEqual(len(self.calls), 1)

    def test_undo_noop_target_shows_current_rule_and_only_restored_requirement(self):
        first, second = seed_watch(self.ctx), seed_watch(self.ctx, "yuanlan-p2", "income_evidence")
        second.unknown_conditions = [UnknownCondition(text="延期超过3个月", source_span="延期超过3个月也提醒我")]
        self.ctx.store.save_watch(second)
        changes = ChangeService(self.ctx)
        change = changes.propose(first.watch_id, {"condition":"income_evidence"}, {},
            target_watch_ids=[first.watch_id, second.watch_id], drop_unknown_texts=["延期超过3个月"])
        changes.apply(change.change_id, confirmation_token=change.confirmation_token)
        later = changes.propose(second.watch_id, {"condition":"production"}, {"condition":"改为正式投产时提醒"})
        changes.apply(later.change_id)
        undone, restored, conflicts = changes.undo(change.change_id)
        self.assertEqual(conflicts, [])
        current = self.ctx.store.get_watch(second.watch_id)
        state = current.model_dump(mode="json")
        text = "\n".join(format_change_lines(undone, current, undo=True))
        self.assertIn("提醒条件：正式投产时提醒", text)
        self.assertNotIn("有项目收入证据时提醒", text)
        self.assertNotIn("→", text)
        self.assertIn("已恢复待支持要求：延期超过3个月", text)
        self.assertEqual(state, self.ctx.store.get_watch(second.watch_id).model_dump(mode="json"))
        self.assertIn("有项目收入证据时提醒 → 正式投产时提醒",
                      "\n".join(format_change_lines(undone, restored, undo=True)))


if __name__ == "__main__":
    unittest.main()
