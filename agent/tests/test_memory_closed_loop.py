"""Field-level memory lifecycle through actual change and confirmation services."""
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.memory import MemoryAdapter
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import ChangeService


class MemoryClosedLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.mem = MemoryAdapter(self.ctx)
        self.changes = ChangeService(self.ctx)
        self.mem.record("review original reason", watch_id=self.watch.watch_id,
                        kind="reason", business_version=1)

    def change(self, **fields):
        ch = self.changes.propose(self.watch.watch_id, fields,
                                  {k: "explicit user correction" for k in fields})
        ch, self.watch = self.changes.apply(ch.change_id)
        self.mem.project_change(ch, self.watch)
        return ch

    def test_condition_change_preserves_reason(self):
        self.change(condition="income_evidence")
        hits = self.mem.search("review original reason", watch_id=self.watch.watch_id)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["business_version"], 1)

    def test_explicit_reason_change_supersedes_old_even_when_query_only_matches_old(self):
        self.change(reason="new capacity thesis")
        hits = self.mem.search("review original reason", watch_id=self.watch.watch_id)
        self.assertFalse([s for s in hits if s["kind"] == "reason"])
        history = self.mem.search_history("review original reason", watch_id=self.watch.watch_id)
        self.assertFalse(history[0]["valid"])
        current = self.mem.search("new capacity thesis", watch_id=self.watch.watch_id)
        self.assertEqual(current[0]["kind"], "reason")

    def test_undo_restores_reason_without_erasing_history(self):
        ch = self.change(reason="new capacity thesis")
        ch, self.watch, conflicts = self.changes.undo(ch.change_id)
        self.assertFalse(conflicts)
        self.mem.project_change(ch, self.watch, undo=True)
        current = self.mem.search("new capacity thesis", watch_id=self.watch.watch_id)
        self.assertFalse([s for s in current if s["kind"] == "reason"])
        self.assertTrue(all(s["historical"] for s in current))
        hits = self.mem.search("回归测试", watch_id=self.watch.watch_id)
        self.assertEqual(hits[0]["business_version"], 3)
        self.assertTrue(self.mem.search_history("new capacity thesis", watch_id=self.watch.watch_id))

    def test_confirmed_batch_projects_each_target_before_reevaluation(self):
        other = seed_watch(self.ctx, "yuanlan-p2")
        ch = self.changes.propose(self.watch.watch_id, {"condition": "income_evidence"},
                                  {"condition": "explicit"},
                                  target_watch_ids=[self.watch.watch_id, other.watch_id],
                                  force_confirmation=True)
        orch = Orchestrator(self.ctx)
        with patch.object(orch.executor, "wake", return_value={"status": "coalesced"}) as wake:
            orch._confirm_and_apply(ch.change_id, ch.confirmation_token)
            first_count = len(self.ctx.store.list_projections(self.ctx.owner_id))
            orch._confirm_and_apply(ch.change_id, ch.confirmation_token)
        self.assertEqual(wake.call_count, 2)
        self.assertEqual(first_count, len(self.ctx.store.list_projections(self.ctx.owner_id)))
        for wid in (self.watch.watch_id, other.watch_id):
            rules = [p for p in self.ctx.store.list_projections(self.ctx.owner_id)
                     if p.watch_id == wid and p.kind == "rule"]
            self.assertEqual([p.business_version for p in rules], [2])

    def test_project_change_is_idempotent(self):
        ch = self.change(condition="income_evidence")
        before = len(self.ctx.store.list_projections(self.ctx.owner_id))
        self.mem.project_change(ch, self.watch)
        self.assertEqual(len(self.ctx.store.list_projections(self.ctx.owner_id)), before)

    def test_uncommitted_future_rule_does_not_enter_current_context(self):
        self.mem.record("review future rule", watch_id=self.watch.watch_id, kind="rule",
                        business_version=99)
        hits = self.mem.search("review future rule", watch_id=self.watch.watch_id)
        self.assertFalse([s for s in hits if s["kind"] == "rule"])

    def test_reason_correction_without_projection_does_not_recall_old_as_current(self):
        ch = self.changes.propose(self.watch.watch_id, {"reason": "changed before indexing"},
                                  {"reason": "explicit user correction"})
        self.changes.apply(ch.change_id)
        hits = self.mem.search("review original reason", watch_id=self.watch.watch_id)
        self.assertFalse([s for s in hits if s["kind"] == "reason"])

    def test_original_condition_is_not_hidden_in_long_lived_reason(self):
        orch = Orchestrator(self.ctx)
        with patch.object(orch.executor, "initial_check", return_value={"status": "coalesced"}):
            reply = orch.handle("帮我盯住远澜智控的精密结构件扩产项目，正式投产时提醒我，我看好新增产能")
        wid = reply.data["watch_id"]
        projections = [p for p in self.ctx.store.list_projections(self.ctx.owner_id)
                       if p.watch_id == wid and p.kind == "reason"]
        self.assertEqual(len(projections), 1)
        body = self.mem._projection_body(projections[0])
        self.assertIn("新增产能", body)
        self.assertNotIn("正式投产", body)
        self.assertNotIn("原话=", body)

    def test_legacy_reason_projects_only_reason_and_detects_later_change(self):
        self.mem.record("关注事项 问题=是否正式投产 理由=回归测试 原话=正式投产时提醒我",
                        watch_id=self.watch.watch_id, business_version=1, kind="reason")
        hits = self.mem.search("正式投产", watch_id=self.watch.watch_id)
        self.assertEqual([s["text"] for s in hits], ["关注理由：回归测试"])
        change = self.changes.propose(self.watch.watch_id, {"reason": "新的投资理由"},
                                      {"reason": "用户明确更正"})
        self.changes.apply(change.change_id)
        self.assertFalse(self.mem.search("正式投产", watch_id=self.watch.watch_id))


if __name__ == "__main__":
    unittest.main()
