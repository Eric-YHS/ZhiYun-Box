"""显式新建中的原因转折不是纠正；已有事项的字段修改仍由真实离线理解执行。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.orchestrator import Orchestrator


class HeuristicIntentBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-intent-boundary-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, model_profile="", framework_mode="builtin")
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.orch.executor.initial_check = lambda *a, **kw: {"status":"not_run"}
        self.orch.executor.wake = lambda *a, **kw: {"status":"not_run"}

    def test_explicit_creation_with_reason_contrast_is_not_existing_watch_correction(self):
        text = "帮我盯住华曦新材料的一期项目，正式投产时提醒我。不是因为看好新增产能才关注，只是担心客户集中风险"
        reply = self.orch.handle(text)
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual((watch.condition.mode.value, watch.reason_current), ("production", "担心客户集中风险"))

    def test_change_word_inside_creation_reason_does_not_authorize_field_edit(self):
        text = "帮我盯住华曦新材料的一期项目，正式投产时提醒我，因为方案改成了新材料路线"
        reply = self.orch.handle(text)
        watch = self.ctx.store.get_watch(reply.data["watch_id"])
        self.assertEqual(watch.reason_current, "因为方案改成了新材料路线")

    def test_bound_existing_condition_correction_retains_reason(self):
        watch = seed_watch(self.ctx)
        self.orch.handle("我关心的是这条产线能否贡献收入，不是投产就提醒", active_watch_id=watch.watch_id)
        current = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual((current.condition.mode.value, current.reason_current, current.version),
                         ("income_evidence", watch.reason_current, 2))

    def test_explicit_reason_edit_keeps_existing_condition(self):
        watch = seed_watch(self.ctx)
        self.orch.handle("关注理由改为担心客户集中风险", active_watch_id=watch.watch_id)
        current = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual((current.condition.mode.value, current.reason_current, current.version),
                         ("production", "担心客户集中风险", 2))

    def test_bound_labeled_reason_contrast_remains_correction(self):
        watch = seed_watch(self.ctx)
        self.orch.handle("关注理由不是因为看好新增产能，而是担心客户集中风险", active_watch_id=watch.watch_id)
        current = self.ctx.store.get_watch(watch.watch_id)
        self.assertEqual((current.condition.mode.value, current.reason_current, current.version),
                         ("production", "担心客户集中风险", 2))
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 1)


if __name__ == "__main__":
    unittest.main()
