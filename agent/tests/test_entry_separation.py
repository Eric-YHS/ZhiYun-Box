"""确认/取消/查询/引用入口分离、写入原子化与预算约束的行为回归。

  一、确认 / 取消 / 查询 / 引用入口分离
       - 页面给出的"取消 chg=…"（不带 tok）必须取消预览并使旧令牌失效
       - 疑问 / 引用 / 解释请求一律只读，明确确认（带令牌）才执行
       - "确认 chg=…"不带令牌不得应用
  二、失败准入与写入原子化
       - 校验后、写入前被纠正的覆盖窗口：失败路径不覆盖新版本任务
       - 准入读取失败必须拒绝写入，只记历史结果
  三、收入指标谓词核验
       - 投入 / 利润 / 预测 / 否定不能冒充已实现收入；谓词绑定同一断言
  四、同 doc_id 新正文进修订证据链
       - 新 hash 建新 Evidence 身份（supersedes 指回旧版），旧版保留
       - 同 hash 不重复抽取；抽取失败不丢旧证据、下轮重试成功
  五、全链路预算
       - 规划 / 取数 / 单份 get 都受剩余预算约束；未成功不冒充成功
  六、记忆来源范围不依赖换行
       - 只返回可证明归属本事项的内容，不把其他项目内容当来源
  七、未完成线程登记与容量
       - 线程真正结束才释放登记与容量，如实报告仍在运行的池

约定：
- 只导入 test_business_rules / test_coverage_and_authorization 的测试助手
  （两者都有 main 守卫，import 不执行副作用）。
- 全部使用临时数据库与隔离目录；不触碰 agent/data 下的真实数据库。
"""
from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path

from test_business_rules import Base, fresh_ctx, seed_watch  # noqa: E402  测试助手（有 main 守卫）
from test_coverage_and_authorization import LocalSource, Plan, doc  # noqa: E402

from zhiyunbox.checks import CheckService  # noqa: E402
from zhiyunbox.models import (  # noqa: E402
    Document, Evidence, Fact, Watch, WatchCondition,
)
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402
from zhiyunbox.rules import decide, verify_candidate_fact  # noqa: E402
from zhiyunbox.services import ChangeService  # noqa: E402
from zhiyunbox.sources import SourceUnavailable  # noqa: E402


# ---------------------------------------------------------------------------
# 一、确认 / 取消 / 查询 / 引用入口分离（问题一）
# ---------------------------------------------------------------------------
class TestConfirmCancelEntryReview(Base):
    def _preview(self, watch_ids, force=True):
        svc = ChangeService(self.ctx)
        return svc.propose(
            watch_ids[0], {"condition": "income_evidence"}, {"condition": "explicit"},
            target_watch_ids=watch_ids, force_confirmation=force)

    def test_rendered_cancel_command_cancels_and_invalidates_token(self):
        """页面给出的"取消 chg=…"（不带 tok）必须取消预览并使旧令牌失效。"""
        w = seed_watch(self.ctx)
        svc = ChangeService(self.ctx)
        ch = svc.propose(w.watch_id, {"condition": "income_evidence"},
                         {"condition": "explicit"}, force_confirmation=True)
        orch = Orchestrator(self.ctx)
        shown = orch.handle(f"查看这个预览 chg={ch.change_id} tok={ch.confirmation_token}")
        cancel_command = f"取消 chg={ch.change_id}"
        reply = orch.handle(cancel_command)
        # 预览里确实给出了这条无 tok 的取消命令
        self.assertIn(cancel_command, shown.text,
                      "预览必须给出可被用户直接发送的取消命令")
        # 取消生效：状态 rejected，条件不动
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "rejected")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).condition.mode.value,
                         "production")
        self.assertIn("取消", reply.text)
        # 旧令牌随后被应用必须失败（令牌已失效）
        blocked = False
        try:
            svc.apply(ch.change_id, confirmation_token=ch.confirmation_token)
        except ValueError:
            blocked = True
        self.assertTrue(blocked, "取消后旧确认令牌必须失效")

    def test_question_is_read_only(self):
        """"我应该怎么确认这个预览？ chg=… tok=…"是询问，必须只读。"""
        w = seed_watch(self.ctx)
        ch = ChangeService(self.ctx).propose(
            w.watch_id, {"condition": "income_evidence"}, {"condition": "explicit"},
            force_confirmation=True)
        text = f"我应该怎么确认这个预览？ chg={ch.change_id} tok={ch.confirmation_token}"
        Orchestrator(self.ctx).handle(text)
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).condition.mode.value,
                         "production")

    def test_reference_is_read_only(self):
        """引用/解释预览类请求一律只读，不应用、不取消。"""
        w = seed_watch(self.ctx)
        svc = ChangeService(self.ctx)
        ch = svc.propose(w.watch_id, {"condition": "income_evidence"},
                         {"condition": "explicit"}, force_confirmation=True)
        orch = Orchestrator(self.ctx)
        tok = ch.confirmation_token
        cases = [
            f"这个预览具体改什么 chg={ch.change_id} tok={tok}",
            f"“确认生效”这句话是什么意思？ chg={ch.change_id} tok={tok}",
            f"确认之后会影响我已经收到的提醒吗？ chg={ch.change_id} tok={tok}",
        ]
        for text in cases:
            orch.handle(text)
            self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview",
                             f"引用/解释请求不得应用：{text}")
            self.assertEqual(
                self.ctx.store.get_watch(w.watch_id).condition.mode.value, "production")

    def test_explicit_confirm_requires_token(self):
        """"确认 chg=…"不带令牌不得应用：只有带令牌的明确确认才执行。"""
        w = seed_watch(self.ctx)
        ch = ChangeService(self.ctx).propose(
            w.watch_id, {"condition": "income_evidence"}, {"condition": "explicit"},
            force_confirmation=True)
        reply = Orchestrator(self.ctx).handle(f"确认 chg={ch.change_id}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).condition.mode.value,
                         "production")
        self.assertNotIn("已确认更新", reply.text)
        # 明确带令牌确认才真的应用
        Orchestrator(self.ctx).handle(f"好的，确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).condition.mode.value,
                         "income_evidence")


# ---------------------------------------------------------------------------
# 二、失败准入与写入原子化（问题二）
# ---------------------------------------------------------------------------
class TestFailureAdmissionAtomic(Base):
    def test_failure_check_write_race_refuses_overwrite(self):
        """校验通过后、写事务前插入纠正：失败路径不得覆盖新版本任务。"""
        w = seed_watch(self.ctx)
        svc = ChangeService(self.ctx)
        ch = svc.propose(w.watch_id, {"condition": "income_evidence"},
                         {"condition": "explicit"}, expected_version=1)

        class Failed:
            source_id = "failed-source"

            def search(self, **kw):
                raise SourceUnavailable("isolated source failure")

        self.ctx.source = Failed()
        check = CheckService(self.ctx)
        original = check._stale_reason
        fired = []

        def interleave(run, watch, ex, version, now):
            why = original(run, watch, ex, version, now)
            if not fired and not why:
                fired.append(True)
                # 校验后、失败写事务前：纠正提交，把事项推到 v2
                svc.apply(ch.change_id)
            return why

        check._stale_reason = interleave
        run = check.run(w.watch_id, "initial")
        # 失败只能记为 stale，不能覆盖已被纠正推高的版本
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).version, 2)
        self.assertEqual(run.status, "stale")
        self.assertEqual(run.rule_version, 1)
        tasks = {t.kind.value: t for t in self.ctx.store.list_tasks(w.watch_id)}
        for kind in ("notify", "retrieval", "verify"):
            self.assertEqual(tasks[kind].plan_version, 2,
                             f"{kind} 任务必须停留在 v2，不被 v1 失败覆盖")
            self.assertEqual(tasks[kind].status.value, "pending")

    def test_failure_read_error_refuses_write(self):
        """准入读取失败时必须拒绝写入（不能把旧失败写进新状态）。"""
        w = seed_watch(self.ctx)

        class Failed:
            source_id = "failed-source"

            def search(self, **kw):
                raise SourceUnavailable("isolated source failure")

        self.ctx.source = Failed()
        check = CheckService(self.ctx)
        original = check._stale_reason

        def broken(run, watch, ex, version, now):
            raise RuntimeError("状态读取失败（模拟）")

        check._stale_reason = broken
        run = check.run(w.watch_id, "initial")
        self.assertEqual(run.status, "stale")
        self.assertTrue(run.stale_reason.startswith("状态读取或核对失败"),
                        f"读取失败应拒绝写入：{run.stale_reason}")
        for t in self.ctx.store.list_tasks(w.watch_id):
            self.assertEqual(t.status.value, "pending",
                             "读取失败不得改动任何任务状态")
            self.assertEqual(t.consecutive_failures, 0,
                             "读取失败不得把失败记账到任务")


# ---------------------------------------------------------------------------
# 三、收入指标谓词核验（问题三）
# ---------------------------------------------------------------------------
class TestIncomeMetricPredicate(unittest.TestCase):
    """投入/利润/预测/否定不能冒充已实现收入；谓词绑定同一断言。"""

    def _watch(self) -> Watch:
        return Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                     project_name="一期项目",
                     condition=WatchCondition(mode="income_evidence"))

    def _fact(self, span: str, **kw) -> Fact:
        base = dict(fact_id="f", company_id="c", project_id="p",
                    event_type="project_income", statement_type="actual",
                    income_assertion="realized", effective_period="2026H1",
                    source_span=span)
        base.update(kw)
        return Fact(**base)

    def _case(self, span, **kw):
        f = self._fact(span, **kw)
        verify_candidate_fact(f, Evidence(evidence_id="e", content=span), self._watch())
        return f.verification_status.value, decide(self._watch(), [f]).state.value

    def test_expense_not_income(self):
        v, d = self._case("一期项目2026年上半年累计投入1200万元。",
                          value=1200, unit="万元")
        self.assertEqual(v, "unresolved")
        self.assertEqual(d, "unresolved")

    def test_profit_not_income(self):
        v, d = self._case("一期项目2026年上半年实现净利润1200万元。",
                          value=1200, unit="万元")
        self.assertEqual(v, "unresolved")
        self.assertEqual(d, "unresolved")

    def test_normal_realized_income(self):
        v, d = self._case("一期项目2026年上半年已实现收入1200万元。",
                          value=1200, unit="万元")
        self.assertEqual(v, "accepted")
        self.assertEqual(d, "matched")

    def test_realized_without_amount(self):
        v, d = self._case("一期项目2026年上半年已实现收入。", value=None, unit="")
        self.assertEqual(v, "accepted")
        self.assertEqual(d, "matched")

    def test_negated_is_unresolved(self):
        v, d = self._case("一期项目2026年上半年未实现收入1200万元。",
                          income_assertion="none", value=1200, unit="万元")
        self.assertEqual(v, "unresolved")
        self.assertEqual(d, "unresolved")

    def test_forecast_is_unresolved(self):
        v, d = self._case("一期项目预计2026年上半年实现收入1200万元。",
                          statement_type="forecast", income_assertion="unknown",
                          value=1200, unit="万元")
        self.assertEqual(v, "accepted")
        self.assertEqual(d, "unresolved")

    def test_multi_metric_sentence_binds_predicate(self):
        """同句含投入与收入：收入谓词只绑定收入金额，投入不冒充收入。"""
        v, d = self._case(
            "一期项目2026年上半年累计投入1200万元，已实现收入800万元。",
            value=800, unit="万元")
        self.assertEqual(v, "accepted")
        self.assertEqual(d, "matched")


# ---------------------------------------------------------------------------
# 四、同 doc_id 新正文进修订证据链（问题四）
# ---------------------------------------------------------------------------
class TestRevisedEvidenceChain(Base):
    def _extractor_swap(self, extractor):
        self.ctx.extractor = extractor

    def test_changed_document_builds_new_evidence_version(self):
        """新正文（hash 变化）建新 Evidence 身份，旧版保留、supersedes 指回。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 8

        class Exact:
            def extract(self, d, project=""):
                cancel = "终止" in d.content
                return [Fact(fact_id="cancel-fact" if cancel else "initial-fact",
                             company_id="huaxi", project_id="huaxi-p1",
                             event_type="construction_cancelled" if cancel
                             else "formal_production",
                             event_date="2026-07-01" if cancel else "2026-06-30",
                             source_span=d.content)]

        self._extractor_swap(Exact())
        first_doc = doc(1, "一期项目已于2026年6月30日正式投产。")
        src = LocalSource([first_doc])
        self.ctx.source = src
        first = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(first.decision.value, "matched")

        new = Document(doc_id="d1", company_id="huaxi", project_id="huaxi-p1",
                       published_at="2026-08-01", title="Document 1",
                       content="一期项目已于2026年7月1日终止项目建设。")
        src.docs["d1"] = new
        second = CheckService(self.ctx).run(w.watch_id, "source_update")

        evidence_all = self.ctx.store.list_evidence(self.ctx.owner_id, watch_id=w.watch_id)
        self.assertEqual(len(evidence_all), 2, "第二次阅读必须新增一条证据，而非覆盖")
        # 旧证据先建档（无 supersedes），新证据 supersedes 指回旧版
        self.assertEqual(evidence_all[0].supersedes_evidence_id, "")
        self.assertEqual(evidence_all[1].supersedes_evidence_id, evidence_all[0].evidence_id)
        latest = self.ctx.store.find_evidence_by_doc(self.ctx.owner_id, w.watch_id, "d1")
        self.assertEqual(latest.document_hash, new.document_hash, "最新证据是新正文")
        self.assertTrue(any(e.content == first_doc.content for e in evidence_all),
                        "旧版本证据必须保留")
        # 两版事实都落库：正式投产（旧）与项目取消（新）
        events = {(f.event_type.value, f.verification_status.value)
                  for f in self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id)}
        self.assertIn(("formal_production", "accepted"), events)
        self.assertIn(("construction_cancelled", "accepted"), events)
        self.assertEqual(second.decision.value, "not_matched")
        self.assertEqual(second.status, "committed")

    def test_same_hash_no_reread(self):
        """同 hash 重读：不建新证据、不重复抽取。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 8
        calls = {"n": 0}

        class Counting:
            def extract(self, d, project=""):
                calls["n"] += 1
                return [Fact(fact_id=f"fact-{d.doc_id}-{calls['n']}", company_id="huaxi",
                             project_id="huaxi-p1", event_type="formal_production",
                             event_date="2026-06-30", source_span=d.content)]

        self._extractor_swap(Counting())
        src = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.ctx.source = src
        CheckService(self.ctx).run(w.watch_id, "initial")
        ev1 = len(self.ctx.store.list_evidence(self.ctx.owner_id, watch_id=w.watch_id))
        CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        ev2 = len(self.ctx.store.list_evidence(self.ctx.owner_id, watch_id=w.watch_id))
        self.assertEqual(calls["n"], 1, "同 hash 不得重复抽取")
        self.assertEqual(ev1, 1)
        self.assertEqual(ev2, 1, "同 hash 不得重复建档")

    def test_changed_document_update_interrupted(self):
        """新版抽取失败须 failed/incomplete，保持旧成功证据/水位并安排重试。

        失败不能记 committed 或推进成功水位；旧 Evidence 是最后成功版本，
        直到新版真正抽取成功才替换现行支持，历史仍保留。
        """
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 8
        state = {"fail": False}

        class Flaky:
            def extract(self, d, project=""):
                if state["fail"]:
                    raise RuntimeError("新版本抽取失败（模拟）")
                cancel = "终止" in d.content
                return [Fact(fact_id="cancel-fact" if cancel else "initial-fact",
                             company_id="huaxi", project_id="huaxi-p1",
                             event_type="construction_cancelled" if cancel
                             else "formal_production",
                             event_date="2026-07-01" if cancel else "2026-06-30",
                             source_span=d.content)]

        self._extractor_swap(Flaky())
        src = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.ctx.source = src
        first = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(first.decision.value, "matched")
        old_ev = [(e.document_hash, e.content[:20])
                  for e in self.ctx.store.list_evidence(self.ctx.owner_id, watch_id=w.watch_id)]
        old_task = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                        if t.kind.value == "retrieval")
        old_cursor = dict(old_task.source_cursors_by_provider)
        # 避免同秒时间戳让错误重写水位也看起来相等。
        old_task.last_success_at = "2026-01-01T00:00:00"
        self.ctx.store.save_task(old_task)

        src.docs["d1"] = Document(doc_id="d1", company_id="huaxi", project_id="huaxi-p1",
                                  published_at="2026-08-01", title="Document 1",
                                  content="一期项目已于2026年7月1日终止项目建设。")
        state["fail"] = True
        second = CheckService(self.ctx).run(w.watch_id, "source_update")
        self.assertEqual((second.status, second.source_status, second.decision.value),
                         ("failed", "incomplete", "unresolved"))
        retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                         if t.kind.value == "retrieval")
        states = (retrieval.coverage or {}).get("document_states", {})
        self.assertEqual(retrieval.status.value, "failed")
        self.assertEqual(retrieval.source_cursors_by_provider, old_cursor)
        self.assertEqual(retrieval.last_success_at, "2026-01-01T00:00:00")
        self.assertTrue(retrieval.next_run_at)
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.kind == "check.requested" and e.watch_id == w.watch_id
                   and e.payload.get("incomplete")]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].status, "pending")
        self.assertEqual(retries[0].available_at, retrieval.next_run_at)
        self.assertEqual(states.get("d1", {}).get("status"), "extract_failed",
                         "新版本抽取失败必须留失败状态")
        # 旧证据/旧事实仍在
        cur_ev = [(e.document_hash, e.content[:20])
                  for e in self.ctx.store.list_evidence(self.ctx.owner_id, watch_id=w.watch_id)]
        self.assertEqual(cur_ev, old_ev, "失败时不建新成功证据，也不得覆盖旧证据")
        facts_after_failure = {(f.event_type.value, f.verification_status.value)
                               for f in self.ctx.store.list_facts(self.ctx.owner_id,
                                                                 watch_id=w.watch_id)}
        self.assertIn(("formal_production", "accepted"), facts_after_failure)

        # 修复后下轮重试成功，新事实进入
        state["fail"] = False
        third = CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        self.assertEqual((third.status, third.source_status), ("committed", "ok"))
        self.assertEqual(third.decision.value, "not_matched")
        facts3 = {(f.event_type.value, f.verification_status.value)
                  for f in self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id)}
        self.assertIn(("construction_cancelled", "accepted"), facts3)
        current = self.ctx.store.list_current_facts(self.ctx.owner_id, w.watch_id)
        self.assertEqual([f.event_type.value for f in current], ["construction_cancelled"])
        final_task = self.ctx.store.get_task(retrieval.task_id)
        self.assertEqual(final_task.status.value, "done")
        self.assertNotEqual(final_task.last_success_at, "2026-01-01T00:00:00")
        self.assertEqual(final_task.source_cursors_by_provider,
                         {"isolated-review": "2026-08-01|d1"})
        self.assertEqual(final_task.coverage.get("failed_documents"), [])


# ---------------------------------------------------------------------------
# 五、全链路预算（问题五）
# ---------------------------------------------------------------------------
class TestBudgetCoversWholeChain(Base):
    def test_slow_source_respects_budget(self):
        """取数未在预算内完成：结果作废，按未完成收尾，不冒充成功。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.03
        # 装配也计入总预算，保留启动余量以实际测到慢来源；单次时限不变。
        self.ctx.settings.max_round_seconds = 0.15
        entered = threading.Event()

        def slow_search(source, **kwargs):
            entered.set()
            time.sleep(0.22)
            return []

        self.ctx.source = type("Slow", (), {
            "source_id": "slow-source",
            "search": slow_search,
            "get": lambda self, doc_id: (_ for _ in ()).throw(SourceUnavailable("no doc")),
        })()

        started = time.monotonic()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        elapsed = time.monotonic() - started
        self.assertTrue(entered.is_set(), "此用例必须实际进入慢来源工具")
        self.assertLess(elapsed, 0.3, "预算必须让本轮真正停下来，不能干等线程")
        self.assertEqual(run.source_status, "incomplete")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.decision.value, "unresolved")
        self.assertIn("未完成的范围不算已查完", run.decision_reason)
        self.assertIn("单个工具耗时", run.budget.get("exhausted_reason", ""))
        retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                         if t.kind.value == "retrieval")
        self.assertEqual(retrieval.status.value, "failed")
        # 未成功取数不得伪造成功状态
        self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, w.watch_id), [])
        self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id), [])

    def test_slow_planner_respects_budget(self):
        """模型规划未在预算内完成：本轮按未完成收尾，不假装继续查。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.03
        # 框架冷装配也计入总预算；给启动留余量，仍由 0.03s 单次时限
        # 截断 0.22s 慢规划，不能因尚未进入模型就停下来而误测此分支。
        self.ctx.settings.max_round_seconds = 0.15
        entered = threading.Event()

        class Slow:
            name = "in-process-slow-plan"

            def plan_tool_call(self, *args):
                entered.set()
                time.sleep(0.22)
                return {"action": {"stop": "done"}}

        self.ctx.model = Slow()
        started = time.monotonic()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        elapsed = time.monotonic() - started
        self.assertTrue(entered.is_set(), "此用例必须实际进入慢模型规划")
        self.assertLess(elapsed, 0.3)
        self.assertEqual(run.source_status, "incomplete")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.decision.value, "unresolved")
        self.assertIn("模型规划未在预算内完成", run.decision_reason)

    def test_slow_get_respects_budget(self):
        """模型指了语料里没有的文档：source.get 也受剩余预算约束。

        慢 get 耗尽单工具预算后本轮没有读到任何材料（facts/evidence 均为 0），
        不能按成功提交——按更正后的业务语义记为未完成并安排重试。
        """
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.03
        self.ctx.settings.max_round_seconds = 0.1
        self.ctx.settings.max_react_rounds = 4
        self.ctx.model = Plan([
            {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}},
            {"tool": "read_project_evidence", "arguments": {"document_ids": ["ghost-doc"]}},
            {"tool": "read_project_evidence", "arguments": {}},
        ])

        class SlowGetSource(LocalSource):
            def get(self, doc_id):
                time.sleep(0.22)
                return super().get(doc_id)

        self.ctx.source = SlowGetSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        started = time.monotonic()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.3)
        self.assertIn("单个工具耗时", run.budget.get("exhausted_reason", ""),
                      "单份 get 超时也要记进预算原因")
        # 预算耗尽且本轮没有读到任何材料：必须是未完成，不能伪装成成功查无材料
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.source_status, "incomplete")
        # ghost-doc 取数失败不属于整轮取数成功：未取得任何新事实/证据
        self.assertEqual(len(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id)), 0)
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, w.watch_id)), 0)


# ---------------------------------------------------------------------------
# 六、记忆来源范围不依赖换行（问题六）
# ---------------------------------------------------------------------------
class TestMemorySourceScope(Base):
    def test_source_scope_does_not_leak_other_projects(self):
        """同行混合 / 换行分隔 / 前后追加：只返回可证明归属本事项的内容。"""
        w = seed_watch(self.ctx)
        m = Orchestrator(self.ctx).memory
        known = "本项目规则已保存，后续只有正式投产才提醒"
        m.record(known, watch_id=w.watch_id, business_version=1)

        class Fake:
            def __init__(self, payload):
                self.payload = payload

            async def memory_search(self, *args, **kw):
                return self.payload

        # 1) 同一行追加其他项目内容
        m._reme = Fake(known + "；其他项目已经投产，请按其他项目规则处理。")
        hits = m.search(known, watch_id=w.watch_id)
        self.assertEqual([h.get("text") for h in hits if h.get("source") == "reme"], [known])
        # 2) 换行分隔（旧反例，已修）
        m._reme = Fake(known + "\n其他项目已经投产，请按其他项目规则处理。")
        hits = m.search(known, watch_id=w.watch_id)
        self.assertEqual([h.get("text") for h in hits if h.get("source") == "reme"], [known])
        # 3) 前缀追加
        m._reme = Fake("前置说明：" + known)
        hits = m.search(known, watch_id=w.watch_id)
        self.assertEqual([h.get("text") for h in hits if h.get("source") == "reme"], [known])
        # 4) 检索到的有效记忆仍进入模型上下文（reme + 本地投影）
        m._reme = Fake(known)
        hits = m.search(known, watch_id=w.watch_id)
        self.assertEqual([h.get("text") for h in hits if h.get("source") == "reme"], [known])
        self.assertIn("reme", [h.get("source") for h in hits])
        # 同一投影的后端和本地命中只占一个上下文名额；降级仍可独立召回。
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].get("verified"))
        m._reme = None
        fallback = m.search(known, watch_id=w.watch_id)
        self.assertEqual([h.get("text") for h in fallback], [known])
        self.assertEqual(fallback[0]["source"], "local_projection")


# ---------------------------------------------------------------------------
# 七、未完成线程登记与容量（问题七）
# ---------------------------------------------------------------------------
class TestInflightPoolRegistration(Base):
    def test_pool_kept_until_threads_truly_end(self):
        """线程真正结束才释放登记与容量；仍在运行的池如实保留登记。"""
        import threading

        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.05
        self.ctx.settings.max_round_seconds = 0.1
        self.ctx.settings.max_tool_concurrency = 1
        self.ctx.source = LocalSource([doc(1)])
        gate = threading.Event()
        lock = threading.Lock()
        counts = {"active": 0, "peak": 0}

        class Slow:
            def extract(self, *args):
                with lock:
                    counts["active"] += 1
                    counts["peak"] = max(counts["peak"], counts["active"])
                gate.wait(timeout=2)
                with lock:
                    counts["active"] -= 1
                return []

        self.ctx.extractor = Slow()
        try:
            for _ in range(3):
                CheckService(self.ctx).run(w.watch_id, "initial")
            # 并发上限 1：任何时候至多 1 个取证线程在跑，登记里只有 1 个池
            self.assertEqual(counts["peak"], 1)
            self.assertEqual(counts["active"], 1)
            self.assertEqual(len(self.ctx.inflight_pools), 1)
            # 仍在运行的池：join 不能清除登记，如实报告 still_running
            report = self.ctx.join_inflight_pools(grace=0.02)
            self.assertEqual(report["still_running"], 1)
            self.assertEqual(len(self.ctx.inflight_pools), 1)
        finally:
            gate.set()
            stop = time.monotonic() + 2
            while counts["active"] and time.monotonic() < stop:
                time.sleep(0.005)
            after = self.ctx.join_inflight_pools(grace=0.5)
            self.assertEqual(after["still_running"], 0)
            self.assertEqual(len(self.ctx.inflight_pools), 0)
            self.assertEqual(counts["active"], 0)


# ---------------------------------------------------------------------------
# 已修行为保持（positive paths）
# ---------------------------------------------------------------------------
class TestPositivePaths(Base):
    def test_explicit_confirm_and_income_still_work(self):
        """上述修正不得破坏既有正向行为。"""
        a = seed_watch(self.ctx)
        b = seed_watch(self.ctx, project="yuanlan-p2")
        svc = ChangeService(self.ctx)
        orch = Orchestrator(self.ctx)
        ch = svc.propose(a.watch_id, {"condition": "income_evidence"},
                         {"condition": "explicit"}, target_watch_ids=[a.watch_id, b.watch_id])
        orch.handle(f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        applied = all(self.ctx.store.get_watch(wid).condition.mode.value == "income_evidence"
                      for wid in (a.watch_id, b.watch_id))
        self.assertTrue(applied, "整批确认必须应用到全部目标")
        svc.undo(ch.change_id)
        restored = all(self.ctx.store.get_watch(wid).condition.mode.value == "production"
                       for wid in (a.watch_id, b.watch_id))
        self.assertTrue(restored, "整批撤销必须恢复全部目标")

        ch2 = svc.propose(a.watch_id, {"condition": "income_evidence"},
                          {"condition": "explicit"}, force_confirmation=True)
        orch.handle(f"取消这个修改 chg={ch2.change_id} tok={ch2.confirmation_token}")
        self.assertEqual(self.ctx.store.get_change(ch2.change_id).status, "rejected")
        blocked = False
        try:
            svc.apply(ch2.change_id, confirmation_token=ch2.confirmation_token)
        except ValueError:
            blocked = True
        self.assertTrue(blocked, "取消后旧令牌必须失效")

        # 明确的已实现收入仍正常通过
        ww = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                   project_name="一期项目",
                   condition=WatchCondition(mode="income_evidence"))
        f = Fact(fact_id="f", company_id="c", project_id="p", event_type="project_income",
                 income_assertion="realized", effective_period="2026H1", value=1200,
                 unit="万元", source_span="一期项目2026年上半年已实现收入1200万元。")
        verify_candidate_fact(f, Evidence(evidence_id="e", content=f.source_span), ww)
        self.assertEqual(f.verification_status.value, "accepted")
        self.assertEqual(decide(ww, [f]).state.value, "matched")


if __name__ == "__main__":
    unittest.main()
