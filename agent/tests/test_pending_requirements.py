"""Unsupported requests stay visible without changing the active strategy."""
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.models import UnderstandingResult, UnknownCondition
from zhiyunbox.orchestrator import Orchestrator


class PendingRequirements(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx)
        self.orch = Orchestrator(self.ctx)

    def request(self, **changes):
        fields = {"intent": "correct_watch", "unknown_conditions": [UnknownCondition(
            text="延期超过3个月", source_span="延期超过3个月", reason="当前未支持延期条件")]}
        fields.update(changes)
        return UnderstandingResult(**fields)

    def test_unsupported_only_is_kept_without_version_tasks_or_reevaluation_change(self):
        tasks = [t.model_dump(mode="json") for t in self.ctx.store.list_tasks(self.watch.watch_id)]
        with patch.object(self.orch.executor, "wake") as wake:
            reply = self.orch._correct(self.request(), "再加一个条件，延期超过3个月再提醒我", self.watch.watch_id, "")
        current = self.ctx.store.get_watch(self.watch.watch_id)
        self.assertEqual(current.version, self.watch.version)
        self.assertEqual(current.condition, self.watch.condition)
        self.assertEqual([x.text for x in current.unknown_conditions], ["延期超过3个月"])
        self.assertTrue(reply.data["pending_requirement"])
        self.assertFalse(wake.called)
        self.assertEqual([t.model_dump(mode="json") for t in self.ctx.store.list_tasks(self.watch.watch_id)], tasks)

    def test_unsupported_model_patch_is_not_a_supported_condition(self):
        u = self.request(explicit_patch=[{"field": "condition", "after": "延期超过3个月",
                                          "source_span": "延期超过3个月"}])
        reply = self.orch._correct(u, "延期超过3个月", self.watch.watch_id, "")
        self.assertTrue(reply.data["pending_requirement"])
        self.assertEqual(self.ctx.store.get_watch(self.watch.watch_id).condition.mode.value, "production")

    def test_repeat_request_does_not_duplicate_pending_requirement(self):
        for _ in range(2):
            self.orch._correct(self.request(), "延期超过3个月", self.watch.watch_id, "")
        self.assertEqual(len(self.ctx.store.get_watch(self.watch.watch_id).unknown_conditions), 1)

    def test_in_progress_or_failed_result_has_no_fake_none_conclusion(self):
        for result in ({"status": "coalesced"}, {"status": "failed", "error": "来源暂不可用"}):
            text = "\n".join(self.orch._check_result_lines(result))
            self.assertNotIn("None", text)
            self.assertNotIn("判定", text)
        self.assertIn("正在检查", self.orch._check_result_lines({"status": "coalesced"})[0])


if __name__ == "__main__":
    unittest.main()
