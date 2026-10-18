"""集成验证：真实 QwenPaw 运行时确实执行了工具循环。

断言的是运行记录里的真实字段（framework/model/agent_class/轨迹），
不是"包能导入"。离线模型适配器只用于驱动循环，运行记录里标为
`offline-react`，不代表真实大模型能力已通过验证。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch  # noqa: E402
from test_coverage_and_authorization import LocalSource, doc  # noqa: E402

from zhiyunbox.checks import CheckService  # noqa: E402
from zhiyunbox.models import Document  # noqa: E402
from zhiyunbox.sources import SourceUnavailable  # noqa: E402


class TestQwenPawRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp)
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])

    def test_check_run_goes_through_qwenpaw(self):
        w = seed_watch(self.ctx)
        run = CheckService(self.ctx).run(w.watch_id, "initial")

        self.assertEqual(run.runtime.get("framework"), "qwenpaw",
                         f"没有走真实框架：{run.runtime}")
        self.assertEqual(run.runtime.get("agent_class"), "QwenPawAgent")
        self.assertEqual(run.runtime.get("model_class"), "OfflineReActModel")
        self.assertEqual(run.runtime.get("model"), "offline-react",
                         "离线适配器必须如实标注，不能冒充真实模型")
        self.assertGreaterEqual(run.runtime.get("tool_calls", 0), 1)

        trace = run.tool_trace
        self.assertTrue(trace, "框架运行时必须留下工具轨迹")
        self.assertEqual(run.runtime["tool_calls"], run.budget["tool_calls"])
        self.assertEqual(run.runtime["tool_calls"], len(trace))
        self.assertGreater(run.runtime["model_rounds"], len(trace),
                           "模型结束轮属于模型轮次，不属于工具调用")
        for call in trace:
            self.assertEqual(call.get("runtime"), "qwenpaw")
            self.assertIn(call["tool"],
                          ("fetch_disclosures", "read_project_evidence", "get_watch_context"),
                          "模型只能调用白名单里的只读工具")
            self.assertIn("elapsed", call)
        self.assertIn("fetch_disclosures", [c["tool"] for c in trace])
        self.assertIn("read_project_evidence", [c["tool"] for c in trace])
        self.assertTrue(all(c["ok"] for c in trace), trace)
        self.assertEqual(run.status, "committed")
        self.assertGreaterEqual(run.documents_seen, 1)
        self.assertGreaterEqual(len(run.fact_ids), 1)

    def test_budget_actually_bounds_framework_loop(self):
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 1
        self.ctx.settings.max_tool_calls = 1
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.runtime.get("framework"), "qwenpaw")
        self.assertLessEqual(run.budget.get("tool_calls", 0), 1,
                             "工具调用次数必须被预算真正约束")
        self.assertLessEqual(run.budget.get("rounds", 0), 1)

    def test_explicit_builtin_is_labelled_not_disguised(self):
        w = seed_watch(self.ctx)
        self.ctx.settings.framework_mode = "builtin"
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.runtime.get("framework"), "builtin_toolloop",
                         "显式 builtin 必须如实标记，不能显示成 QwenPaw")
        self.assertEqual(run.status, "committed")

    def test_model_failure_is_reported_as_failure(self):
        w = seed_watch(self.ctx)

        class Broken:
            name = "broken-planner"

            def plan_tool_call(self, *args, **kwargs):
                raise RuntimeError("模型服务不可用")

        self.ctx.model = Broken()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.runtime.get("framework"), "qwenpaw")
        self.assertEqual(run.status, "failed", "模型失败不能当成查过且没有变化")
        self.assertEqual(run.decision.value, "unresolved")
        self.assertIn("模型", run.error + run.decision_reason)
        self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, w.watch_id), [])

    def test_source_failure_still_recorded_with_runtime(self):
        w = seed_watch(self.ctx)

        class Failing:
            source_id = "failing"

            def search(self, **kw):
                raise SourceUnavailable("503")

            def get(self, doc_id):
                raise SourceUnavailable("503")

        self.ctx.source = Failing()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.source_status, "failed")
        self.assertEqual(run.runtime.get("framework"), "qwenpaw",
                         "取数失败也要记清是哪个运行时执行的")


if __name__ == "__main__":
    unittest.main(verbosity=2)
