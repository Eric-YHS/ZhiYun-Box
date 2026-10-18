"""智云盒 Agent 首版回归测试。

覆盖主要流程：自然语言建关注、跨会话恢复、计划触发与失败重试、
原文核验与变化判断、提醒去重、纠正后任务同步与重评、
旧检查晚返回、停止与撤销、两个独立事项互不污染。

运行：
    cd agent && .venv-agent\\Scripts\\python.exe -m unittest discover -s tests -v
更多核心业务规则回归见同目录 test_business_rules.py。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zhiyunbox.app import AppContext  # noqa: E402
from zhiyunbox.checks import CheckService  # noqa: E402
from zhiyunbox.models import CheckRun, DecisionState, TaskStatus, now_iso  # noqa: E402
from zhiyunbox.ids import new_id  # noqa: E402
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402
from zhiyunbox.runtime import OutboxConsumer, WatchExecutor, recover  # noqa: E402
from zhiyunbox.services import ChangeService, WatchService  # noqa: E402
from zhiyunbox.sources import SourceUnavailable  # noqa: E402
from zhiyunbox.tools import tool_schemas  # noqa: E402

CREATE_TEXT = "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我，我看好它的新增产能"
CORRECT_TEXT = "我关心的是这条产线能否贡献收入，不是投产就提醒"
WATCH_B_TEXT = "帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我"


def fresh_ctx(tmpdir: str, **overrides) -> AppContext:
    db = Path(tmpdir) / "test.db"
    return AppContext.load(db_path=db, **overrides)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp)
        self.orch = Orchestrator(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        try:
            self._tmp.cleanup()
        except OSError:  # Windows 上 SQLite 句柄释放有延迟，不影响测试结论
            pass


class TestRequirementUnderstanding(Base):
    def test_create_from_natural_language(self):
        reply = self.orch.handle(CREATE_TEXT)
        self.assertIn("已建立关注", reply.text)
        w = self.ctx.store.list_watches(self.ctx.owner_id)[0]
        self.assertEqual(w.company_id, "huaxi")
        self.assertEqual(w.project_id, "huaxi-p1")
        self.assertEqual(w.condition.mode.value, "production")
        self.assertEqual(w.reason_current, "看好它的新增产能")

    def test_missing_condition_asks_clarification_only(self):
        reply = self.orch.handle("帮我盯住华曦新材料的一期项目")
        self.assertIn("还差一点", reply.text)
        self.assertEqual(self.ctx.store.list_watches(self.ctx.owner_id), [])

    def test_unknown_condition_is_kept_not_dropped(self):
        reply = self.orch.handle("帮我盯住华曦新材料的一期项目，正式投产时提醒我，如果延期超过3个月也告诉我")
        self.assertIn("还差一点", reply.text)
        drafts = self.ctx.store.list_drafts(self.ctx.owner_id)
        self.assertTrue(any(d.unknown_conditions for d in drafts))


class TestPersistence(Base):
    def test_restart_restores_watch(self):
        self.orch.handle(CREATE_TEXT)
        w1 = self.ctx.store.list_watches(self.ctx.owner_id)[0]
        self.ctx.close()

        ctx2 = fresh_ctx(self.tmp)  # 模拟换会话/重启后的新实例
        w2 = ctx2.store.get_watch(w1.watch_id)
        self.assertEqual(w2.condition.mode.value, "production")
        self.assertEqual(w2.reason_current, "看好它的新增产能")
        self.assertEqual(len(ctx2.store.list_tasks(w1.watch_id)), 3)
        orch2 = Orchestrator(ctx2)
        reply = orch2._query(w1.watch_id)
        self.assertIn("正式投产时提醒", reply.text)
        ctx2.close()


class TestVerification(Base):
    def setUp(self):
        super().setUp()
        self.orch.handle(CREATE_TEXT)
        self.watch = self.ctx.store.list_watches(self.ctx.owner_id)[0]

    def test_initial_check_matches_formal_production(self):
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(run.status, "committed")
        self.assertEqual(run.decision, DecisionState.MATCHED)
        self.assertIn("2026-06-30", run.decision_reason)
        self.assertIn("试生产表述不覆盖", run.decision_reason)

    def test_other_project_and_company_revenue_not_used(self):
        CheckService(self.ctx).run(self.watch.watch_id, "initial")
        facts = self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id)
        income = [f for f in facts if f.event_type.value == "project_income"]
        other_project = [f for f in income if f.project_id == "huaxi-p2"]
        self.assertTrue(other_project)
        self.assertTrue(all(f.verification_status.value == "rejected" for f in other_project))
        # 公司整体营收没有项目归属，不能被当成项目收入
        company_level = [f for f in income if f.value in (56800.0, 92600.0)]
        for f in company_level:
            self.assertNotEqual(f.verification_status.value, "accepted")

    def test_source_failure_is_not_reported_as_no_change(self):
        class Broken:
            source_id = "broken"

            def search(self, *a, **k):
                raise SourceUnavailable("接口 503")

            def get(self, *a, **k):
                raise SourceUnavailable("接口 503")

        self.ctx.source = Broken()
        run = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.source_status, "failed")
        self.assertIn("取数失败", run.decision_reason)
        tasks = {t.kind.value: t for t in self.ctx.store.list_tasks(self.watch.watch_id)}
        self.assertEqual(tasks["retrieval"].status, TaskStatus.FAILED)
        self.assertTrue(tasks["retrieval"].next_run_at)
        self.assertGreater(tasks["retrieval"].consecutive_failures, 0)

    def test_repeat_check_does_not_duplicate_notification(self):
        checks = CheckService(self.ctx)
        checks.run(self.watch.watch_id, "initial")
        before = len(self.ctx.store.list_notifications(self.ctx.owner_id))
        checks.run(self.watch.watch_id, "scheduled_review")
        checks.run(self.watch.watch_id, "scheduled_review")
        after = len(self.ctx.store.list_notifications(self.ctx.owner_id))
        self.assertEqual(before, after)


class TestCorrection(Base):
    def setUp(self):
        super().setUp()
        self.orch.handle(CREATE_TEXT)
        self.watch = self.ctx.store.list_watches(self.ctx.owner_id)[0]

    def test_correction_updates_tasks_and_reevaluates(self):
        reply = self.orch.handle(CORRECT_TEXT, active_watch_id=self.watch.watch_id)
        self.assertIn("已按你的要求更新", reply.text)
        w = self.ctx.store.get_watch(self.watch.watch_id)
        self.assertEqual(w.condition.mode.value, "income_evidence")
        self.assertEqual(w.reason_current, "看好它的新增产能")  # 理由不被顺手改写
        self.assertEqual(w.version, 2)
        tasks = self.ctx.store.list_tasks(self.watch.watch_id)
        self.assertEqual(len(tasks), 3)
        self.assertTrue(all(t.plan_version >= 2 for t in tasks))
        self.assertTrue(all(t.evaluated_version == w.version for t in tasks))
        # 用已有材料在新条件下重评，得到收入结论
        self.assertEqual(reply.data["reevaluation"]["decision"], "matched")
        self.assertIn("已实现收入", reply.data["reevaluation"]["decision_reason"])

    def test_undo_restores_condition_and_keeps_material(self):
        self.orch.handle(CORRECT_TEXT, active_watch_id=self.watch.watch_id)
        changes = self.ctx.store.list_changes(watch_id=self.watch.watch_id)
        ch = [c for c in changes if c.status == "applied"][0]
        facts_before = len(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id))
        svc = ChangeService(self.ctx)
        _, w, conflicts = svc.undo(ch.change_id)
        self.assertEqual(conflicts, [])
        self.assertEqual(w.condition.mode.value, "production")
        self.assertEqual(w.version, 3)
        facts_after = len(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id))
        self.assertEqual(facts_before, facts_after)  # 撤销不删除新材料

    def test_undo_with_later_conflict_is_not_applied(self):
        self.orch.handle(CORRECT_TEXT, active_watch_id=self.watch.watch_id)
        changes = self.ctx.store.list_changes(watch_id=self.watch.watch_id)
        ch = [c for c in changes if c.status == "applied"][0]
        # 同字段又被改了一次
        w = self.ctx.store.get_watch(self.watch.watch_id)
        ch2 = ChangeService(self.ctx).propose(w.watch_id, {"condition": "production"},
                                              {"condition": "再次修改"}, expected_version=w.version)
        ChangeService(self.ctx).apply(ch2.change_id)
        _, _, conflicts = ChangeService(self.ctx).undo(ch.change_id)
        self.assertTrue(conflicts)
        self.assertIn("未覆盖", conflicts[0])


class TestConcurrencyAndLifecycle(Base):
    def setUp(self):
        super().setUp()
        self.orch.handle(CREATE_TEXT)
        self.watch = self.ctx.store.list_watches(self.ctx.owner_id)[0]

    def test_late_check_result_is_rejected(self):
        """过期在途代次不得提交，新代次真正持有未过期租约时才可提交。

        完整run会释放租约，不能再拿它当“仍在途的fresh结果”。原断言曾
        借助秒级release时间与<比较在同秒偶然通过，跨秒却失败。
        """
        checks = CheckService(self.ctx)
        wid = self.watch.watch_id
        retrieval = next(t for t in self.ctx.store.list_tasks(wid) if t.kind.value == "retrieval")
        generation, owner = checks.acquire_lease(wid, "inflight-old")
        run1 = CheckRun(run_id=new_id("run"), task_id=retrieval.task_id,
                        owner_id=self.ctx.owner_id, watch_id=wid, rule_version=self.watch.version,
                        lease_generation=generation, lease_owner=owner)
        self.ctx.store.save_run(run1)
        expired = self.ctx.store.get_execution(self.ctx.owner_id, wid)
        expired.lease_until = (datetime.fromisoformat(now_iso()) - timedelta(minutes=1)).isoformat()
        self.ctx.store.save_execution(expired)
        generation, owner = checks.acquire_lease(wid, "inflight-current")
        run2 = run1.model_copy(update={"run_id": new_id("run"), "lease_generation": generation,
                                      "lease_owner": owner})
        self.ctx.store.save_run(run2)
        try:
            self.assertGreater(run2.lease_generation, run1.lease_generation)
            stale = checks.commit(run1.run_id, wid, self.watch.version, [])
            self.assertFalse(stale["accepted"])
            self.assertIn("执行代次", stale["stale_reason"])
            current = self.ctx.store.get_execution(self.ctx.owner_id, wid)
            self.assertEqual((current.lease_generation, current.lease_owner), (generation, owner))
            fresh = checks.commit(run2.run_id, wid, self.watch.version, [])
            self.assertTrue(fresh["accepted"])
            self.assertEqual(self.ctx.store.get_run(run2.run_id).status, "committed")
        finally:
            checks.release_lease(wid, owner)

    def test_stop_blocks_check_and_keeps_history(self):
        WatchService(self.ctx).stop(self.watch.watch_id)
        info = WatchExecutor(self.ctx).wake(self.watch.watch_id, "scheduled_review")
        self.assertEqual(info["status"], "error")
        w = self.ctx.store.get_watch(self.watch.watch_id)
        self.assertEqual(w.status.value, "stopped")
        self.assertTrue(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id))

    def test_recovery_requeues_after_restart(self):
        self.ctx.close()
        ctx2 = fresh_ctx(self.tmp)
        info = recover(ctx2)
        self.assertIn("requeued_checks", info)
        self.assertGreaterEqual(info["watches"], 1)
        OutboxConsumer(ctx2).process()
        ctx2.close()


class TestIsolation(Base):
    def test_two_watches_do_not_pollute_each_other(self):
        a = self.ctx.store.list_watches(self.ctx.owner_id)
        self.orch.handle(CREATE_TEXT)
        wb = self.orch.handle(WATCH_B_TEXT)
        watch_a = [w for w in self.ctx.store.list_watches(self.ctx.owner_id)
                   if w.project_id == "huaxi-p1"][0]
        watch_b = [w for w in self.ctx.store.list_watches(self.ctx.owner_id)
                   if w.project_id == "yuanlan-p2"][0]
        self.assertEqual(watch_b.condition.mode.value, "income_evidence")
        self.assertEqual(watch_b.version, 1)
        b_tasks_before = {t.task_id: (t.plan_version, t.evaluated_version)
                          for t in self.ctx.store.list_tasks(watch_b.watch_id)}

        self.orch.handle(CORRECT_TEXT, active_watch_id=watch_a.watch_id)

        watch_b_after = self.ctx.store.get_watch(watch_b.watch_id)
        self.assertEqual(watch_b_after.version, 1)
        self.assertEqual(watch_b_after.condition.mode.value, "income_evidence")
        b_tasks_after = {t.task_id: (t.plan_version, t.evaluated_version)
                         for t in self.ctx.store.list_tasks(watch_b.watch_id)}
        self.assertEqual(b_tasks_before, b_tasks_after)
        _ = a, wb


class TestToolContract(unittest.TestCase):
    def test_schemas_are_derived_from_pydantic(self):
        schemas = tool_schemas()
        names = [s["name"] for s in schemas]
        self.assertIn("commit_check_result", names)
        self.assertIn("undo_watch_change", names)
        self.assertEqual(len(names), 11)
        for s in schemas:
            self.assertIn("properties", s["parameters"])


if __name__ == "__main__":
    os.chdir(ROOT)
    unittest.main(verbosity=2)
