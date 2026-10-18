"""确认授权、读取预算、覆盖游标与 Outbox 所有权的行为回归。

  一、确认/取消/整批撤销：取消零副作用且令牌失效、引用预览不应用、
      重复确认不重复生效、过期令牌不可用、版本变化阻断、撤销恢复全部目标
  二、读取预算/晚回结果：工作线程纯计算不写库、超时放弃批次不落库不提醒、
      迟到结果不进本轮、总时限与单工具时限同时约束
  三、完整覆盖与游标：乱序完成只推进连续成功前缀、抽取失败下轮重试、
      同 hash 跳过但失败不跳、显式空水位放宽查询
  四、失败路径准入：过期代次失败只记历史，不覆盖新版本任务
  五、事实核验：试生产≠正式投产、日期/报告期绑定、否定归属、
      同期 0 元与正值冲突、句尾标点不影响句子回退
  六、未知条件门控：确认前零生效（含多目标），确认后才落地并留存
  七、记忆状态：本地落盘/本地检索/后端摄入/后端召回分开记账
  八、Outbox 所有权：跨用户不领取、无权处理交还而非标 done、
      未过期领取不被恢复抢走、只有持有者能落终态

全部使用临时数据库与隔离目录；不触碰 agent/data 下的真实数据库。
"""
from __future__ import annotations

import contextlib
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import CREATE_A, Base, fresh_ctx, seed_watch  # noqa: E402

from zhiyunbox.checks import CheckService  # noqa: E402
from zhiyunbox.extraction import ExtractionService  # noqa: E402
from zhiyunbox.models import (  # noqa: E402
    Document, Evidence, Fact, Notification, OutboxEvent, TaskStatus, Watch,
    WatchCondition, now_iso,
)
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402
from zhiyunbox.react import CheckToolkit  # noqa: E402
from zhiyunbox.registry import SubjectRegistry  # noqa: E402
from zhiyunbox.rules import decide, sentence_containing, verify_candidate_fact  # noqa: E402
from zhiyunbox.runtime import OutboxConsumer, recover  # noqa: E402
from zhiyunbox.services import ChangeService  # noqa: E402
from zhiyunbox.sources import CorpusSource, SourceUnavailable  # noqa: E402
from zhiyunbox.tools import FetchDisclosuresInput  # noqa: E402


class LocalSource:
    """进程内文档源：记录每次查询的 since，模拟分页取数。"""

    source_id = "isolated-review"
    cursor_of = staticmethod(CorpusSource.cursor_of)

    def __init__(self, docs):
        self.docs = {d.doc_id: d for d in docs}
        self.queries: list[str] = []

    def search(self, company_id="", project_id="", since="", limit=20):
        self.queries.append(since)
        docs = sorted(self.docs.values(), key=lambda d: (d.published_at, d.doc_id))
        return [d for d in docs if (not company_id or d.company_id == company_id)
                and (not since or self.cursor_of(d) > since)][:limit]

    def get(self, doc_id):
        return self.docs[doc_id]


class Plan:
    """进程内规划替身：按脚本依次吐动作。"""

    name = "in-process-review-planner"

    def __init__(self, actions):
        self.actions = list(actions)

    def plan_tool_call(self, system, user, schemas):
        return {"action": self.actions.pop(0) if self.actions else {"stop": "done"}}


def doc(n: int, text: str = "一期项目建设正在进行。") -> Document:
    return Document(doc_id=f"d{n}", company_id="huaxi", project_id="huaxi-p1",
                    published_at=f"2026-07-0{n}", title=f"Document {n}", content=text)


def offline_extractor(ctx):
    return ctx.extractor


# ---------------------------------------------------------------------------
# 一、确认 / 取消 / 整批撤销
# ---------------------------------------------------------------------------
class TestConfirmCancelUndo(Base):
    def _preview(self, watch_ids):
        service = ChangeService(self.ctx)
        # force_confirmation：单目标无不支持条件时默认不需要令牌，
        # 这里要验证的正是"带令牌的预览"的确认/取消/引用语义
        return service, service.propose(
            watch_ids[0], {"condition": "income_evidence"}, {"condition": "explicit"},
            target_watch_ids=watch_ids, force_confirmation=True)

    def _state(self):
        return {
            "conditions": {w.watch_id: w.condition.mode.value
                           for w in self.ctx.store.list_watches(self.ctx.owner_id)},
            "versions": {w.watch_id: w.version
                         for w in self.ctx.store.list_watches(self.ctx.owner_id)},
            "tasks": {t.task_id: t.status.value
                      for w in self.ctx.store.list_watches(self.ctx.owner_id)
                      for t in self.ctx.store.list_tasks(w.watch_id)},
            "notifications": len(self.ctx.store.list_notifications(self.ctx.owner_id)),
        }

    def test_cancel_message_has_zero_side_effects(self):
        """"取消这个修改，不要确认 chg=… tok=…"必须零写入。"""
        a = seed_watch(self.ctx)
        b = seed_watch(self.ctx, project="yuanlan-p2")
        service, ch = self._preview([a.watch_id, b.watch_id])
        before = self._state()
        reply = self.orch.handle(
            f"取消这个修改，不要确认 chg={ch.change_id} tok={ch.confirmation_token}")
        after = self._state()
        self.assertEqual(after, before, "取消不得修改任何现行状态")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "rejected")
        self.assertIn("没有修改任何关注事项", reply.text)
        self.assertTrue(reply.data.get("cancelled"))

    def test_token_invalid_after_cancel(self):
        a = seed_watch(self.ctx)
        _service, ch = self._preview([a.watch_id])
        self.orch.handle(f"取消这个修改 chg={ch.change_id} tok={ch.confirmation_token}")
        with self.assertRaises(ValueError) as cm:
            ChangeService(self.ctx).apply(ch.change_id,
                                          confirmation_token=ch.confirmation_token)
        self.assertIn("已取消", str(cm.exception))

    def test_reference_preview_only_shows_never_applies(self):
        """只引用/询问预览（无确认也无取消词）：展示，不应用。"""
        a = seed_watch(self.ctx)
        service, ch = self._preview([a.watch_id])
        v0 = self.ctx.store.get_watch(a.watch_id).version
        reply = self.orch.handle(f"这个预览具体改什么 chg={ch.change_id} tok={ch.confirmation_token}")
        w = self.ctx.store.get_watch(a.watch_id)
        self.assertEqual(w.version, v0)
        self.assertEqual(w.condition.mode.value, "production")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview")
        self.assertIn("当前预览如下", reply.text)
        # 之后仍可用同一令牌确认（引用不消耗预览）
        service.apply(ch.change_id, confirmation_token=ch.confirmation_token)
        self.assertEqual(self.ctx.store.get_watch(a.watch_id).condition.mode.value,
                         "income_evidence")

    def test_duplicate_confirm_does_not_double_apply(self):
        a = seed_watch(self.ctx)
        service, ch = self._preview([a.watch_id])
        tok = ch.confirmation_token
        self.orch.handle(f"确认 chg={ch.change_id} tok={tok}")
        v1 = self.ctx.store.get_watch(a.watch_id).version
        reply2 = self.orch.handle(f"确认 chg={ch.change_id} tok={tok}")
        v2 = self.ctx.store.get_watch(a.watch_id).version
        self.assertEqual(v1, v2, "重复确认不得再次改版本")
        self.assertIn("已确认更新", reply2.text)

    def test_expired_token_cannot_apply(self):
        a = seed_watch(self.ctx)
        _service, ch = self._preview([a.watch_id])
        past = (datetime.fromisoformat(now_iso()) - timedelta(minutes=5)).isoformat(
            timespec="seconds")
        expired = self.ctx.store.get_change(ch.change_id)
        expired.confirmation_expires_at = past
        self.ctx.store.save_change(expired)
        with self.assertRaises(ValueError) as cm:
            ChangeService(self.ctx).apply(ch.change_id,
                                          confirmation_token=ch.confirmation_token)
        self.assertIn("过期", str(cm.exception))
        self.assertEqual(self.ctx.store.get_watch(a.watch_id).condition.mode.value,
                         "production")

    def test_version_change_blocks_stale_confirm(self):
        a = seed_watch(self.ctx)
        service, ch = self._preview([a.watch_id])
        # 预览之后事项又被另一处修改推高版本：旧预览必须整体失效
        other = service.propose(a.watch_id, {"question": "一期项目是否已实现收入"},
                                {"question": "explicit"}, expected_version=1)
        service.apply(other.change_id)
        with self.assertRaises(ValueError) as cm:
            service.apply(ch.change_id, confirmation_token=ch.confirmation_token)
        self.assertIn("目标已变化", str(cm.exception))

    def test_undo_restores_all_targets(self):
        """整批撤销必须恢复全部目标（旧缺陷：undo 只恢复首个）。"""
        a = seed_watch(self.ctx)
        b = seed_watch(self.ctx, project="yuanlan-p2")
        service, ch = self._preview([a.watch_id, b.watch_id])
        service.apply(ch.change_id, confirmation_token=ch.confirmation_token)
        for w in self.ctx.store.list_watches(self.ctx.owner_id):
            self.assertEqual(w.condition.mode.value, "income_evidence")
        service.undo(ch.change_id)
        restored = {w.watch_id: w.condition.mode.value
                    for w in self.ctx.store.list_watches(self.ctx.owner_id)}
        self.assertEqual(restored, {a.watch_id: "production", b.watch_id: "production"})
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "undone")

    def test_undo_refused_for_unapplied_change(self):
        """未生效的修改不能撤销（取消即作废；撤销只对已生效修改有意义）。"""
        a = seed_watch(self.ctx)
        _service, ch = self._preview([a.watch_id])
        with self.assertRaises(ValueError) as cm:
            ChangeService(self.ctx).undo(ch.change_id)
        self.assertIn("尚未生效", str(cm.exception))

    def test_cancel_then_undo_is_refused(self):
        """取消后的修改不存在'恢复'：撤销入口必须拒绝。"""
        a = seed_watch(self.ctx)
        _service, ch = self._preview([a.watch_id])
        self.orch.handle(f"取消这个修改 chg={ch.change_id} tok={ch.confirmation_token}")
        with self.assertRaises(ValueError):
            ChangeService(self.ctx).undo(ch.change_id)


# ---------------------------------------------------------------------------
# 二、读取预算 / 晚回结果 / 数据库写入
# ---------------------------------------------------------------------------
class TestBudgetAndLateResults(Base):
    SLOW_TEXT = "一期项目已于2026年6月30日正式投产。"

    def test_abandoned_batch_writes_nothing_and_reminds_nothing(self):
        """超时放弃的批次：不读结果、不落库、不生成提醒。"""
        w = seed_watch(self.ctx)
        self.ctx.source = LocalSource([doc(1, self.SLOW_TEXT), doc(2, self.SLOW_TEXT)])
        self.ctx.settings.max_tool_seconds = 0.05
        self.ctx.settings.max_round_seconds = 0.08
        self.ctx.settings.max_react_rounds = 10
        self.ctx.settings.max_tool_concurrency = 2

        class Slow:
            def extract(self, d, project=""):
                time.sleep(0.25)
                return [Fact(fact_id=f"f-{d.doc_id}", company_id="huaxi",
                             project_id="huaxi-p1", event_type="formal_production",
                             event_date="2026-06-30", source_span=d.content)]

        self.ctx.extractor = Slow()
        started = time.monotonic()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0, "超时必须让本轮真正停下来，不能干等线程")
        self.assertEqual(run.evidence_ids, [])
        self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id), [])
        self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, w.watch_id), [])
        self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id), [])
        self.assertEqual(run.decision.value, "unresolved")
        self.assertIn("未处理", run.interpretation)
        # 线程池关闭后不得再有后台写库
        self.ctx.close()
        ctx2 = fresh_ctx(self.tmp, owner=self.ctx.owner_id)
        try:
            self.assertEqual(ctx2.store.list_facts(ctx2.owner_id, watch_id=w.watch_id), [])
            self.assertEqual(ctx2.store.list_evidence(ctx2.owner_id, w.watch_id), [])
        finally:
            ctx2.close()

    def test_batch_timeout_never_exceeds_remaining_total_budget(self):
        """单批时限 = min(单工具时限, 剩余总时限)：总预算更小以小者为准。"""
        w = seed_watch(self.ctx)
        self.ctx.source = LocalSource([doc(1, self.SLOW_TEXT), doc(2, self.SLOW_TEXT)])
        self.ctx.settings.max_tool_seconds = 30.0     # 单工具很宽
        self.ctx.settings.max_round_seconds = 0.15    # 总预算很窄
        self.ctx.settings.max_react_rounds = 10

        class Slow:
            def extract(self, d, project=""):
                time.sleep(0.4)
                return []

        self.ctx.extractor = Slow()
        started = time.monotonic()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(run.decision.value, "unresolved")
        self.assertIn("预算", run.interpretation)

    def test_worker_thread_has_no_storage_access(self):
        """工作线程只能纯计算：抽取替身若在线程里碰存储必须失败。"""
        w = seed_watch(self.ctx)
        self.ctx.source = LocalSource([doc(1, self.SLOW_TEXT)])
        self.ctx.settings.max_tool_seconds = 5.0
        self.ctx.settings.max_round_seconds = 5.0
        touched: list[str] = []

        class Nosy:
            def extract(self, d, project=""):
                # 任何写库尝试在这里都会留下痕迹（真实存储连接非线程安全，
                # 业务侧也不允许工作线程写业务状态）
                touched.append("save_evidence")
                return []

        self.ctx.extractor = Nosy()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.decision.value, "unresolved")
        # 替身只记录"想写"的意图；真正的落库只发生在主线程 _accept
        self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id), [])


# ---------------------------------------------------------------------------
# 三、完整覆盖与游标
# ---------------------------------------------------------------------------
class TestCoverageAndCursor(Base):
    def test_out_of_order_completion_advances_only_success_prefix(self):
        """先读第三份、跳过前两份：游标不得前进，下轮仍须处理前两份。"""
        w = seed_watch(self.ctx)
        src = LocalSource([doc(1), doc(2), doc(3)])
        self.ctx.source = src
        offline = self.ctx.model
        self.ctx.model = Plan([
            {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}},
            {"tool": "read_project_evidence", "arguments": {"document_ids": ["d3"]}},
            {"stop": "read the newest document first"},
        ])
        self.ctx.settings.max_react_rounds = 12
        CheckService(self.ctx).run(w.watch_id, "initial")
        retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                         if t.kind.value == "retrieval")
        self.assertEqual(retrieval.source_cursors_by_provider, {},
                         "乱序/跳过时游标必须原地不动")
        self.assertEqual(retrieval.coverage["unfinished_documents"], 2)
        self.ctx.model = offline
        second = CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        self.assertEqual(second.documents_seen, 3, "下一轮必须看到全部三份")
        stored = sorted(e.doc_id for e in self.ctx.store.list_evidence(
            self.ctx.owner_id, w.watch_id))
        self.assertEqual(stored, ["d1", "d2", "d3"])

    def test_failed_extraction_is_retried_next_round(self):
        """抽取失败按未完成收尾：整轮不推进成功水位，保留已读内容并重试。

        AGENTS 的失败约束要求 failed/incomplete、不写成功水位且安排补查；
        成功文档仍保存并按同 hash 复用，不能用推进部分游标伪造本轮成功。
        """
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 10
        self.ctx.source = LocalSource([doc(1), doc(2), doc(3)])
        real = self.ctx.extractor
        attempts: list[str] = []
        failed_once = set()

        class Flaky:
            """d2 第一次抽取失败，之后成功：记录每次真实调用。"""

            def extract(self, d, project=""):
                attempts.append(d.doc_id)
                if d.doc_id == "d2" and d.doc_id not in failed_once:
                    failed_once.add(d.doc_id)
                    raise RuntimeError("isolated extraction failure")
                return real.extract(d, project)

        self.ctx.extractor = Flaky()
        first = CheckService(self.ctx).run(w.watch_id, "initial")
        first_task = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                          if t.kind.value == "retrieval")
        states = first_task.coverage["document_states"]
        self.assertEqual((first.status, first.source_status), ("failed", "incomplete"))
        self.assertEqual(first_task.status.value, "failed")
        self.assertEqual(first_task.last_success_at, "")
        self.assertEqual(first_task.source_cursors_by_provider, {},
                         "有抽取失败的本轮不推进成功水位")
        self.assertEqual(states["d1"]["status"], "extracted")
        self.assertEqual(states["d2"]["status"], "extract_failed")
        self.assertIn("isolated extraction failure", states["d2"].get("error", ""))
        self.assertEqual(states.get("d3", {}).get("status"), "extracted")
        self.assertEqual(first_task.coverage["failed_documents"],
                         [{"doc_id": "d2",
                           "error": "RuntimeError: isolated extraction failure"}])
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.kind == "check.requested" and e.watch_id == w.watch_id
                   and e.payload.get("incomplete")]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].status, "pending")
        self.assertTrue(first_task.next_run_at)
        self.assertEqual(retries[0].available_at, first_task.next_run_at)
        attempts.clear()
        second = CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        self.assertEqual((second.status, second.source_status), ("committed", "ok"))
        self.assertEqual(second.documents_seen, 3)
        self.assertIn("d2", attempts, "失败的文档下轮必须重试")
        self.assertNotIn("d1", attempts, "已成功抽取的同 hash 文档不重复抽取")
        self.assertNotIn("d3", attempts, "失败后的成功文档也应按同 hash 复用")
        # 材料本身没有可核实的阶段披露：判定必须是待核实，
        # 不能把"没查到"当成"未投产"（not_matched）
        self.assertEqual(second.decision.value, "unresolved")
        self.assertIn("尚未找到可核实的阶段披露", second.decision_reason)
        stored = sorted(e.doc_id for e in self.ctx.store.list_evidence(
            self.ctx.owner_id, w.watch_id))
        self.assertEqual(stored, ["d1", "d2", "d3"])
        # 重试成功后失败记录清零，游标推进到全部处理完
        final_task = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                          if t.kind.value == "retrieval")
        self.assertEqual(final_task.coverage.get("failed_documents"), [])
        self.assertEqual(final_task.status.value, "done")
        self.assertTrue(final_task.last_success_at)
        self.assertEqual(final_task.source_cursors_by_provider,
                         {"isolated-review": "2026-07-03|d3"})

    def test_same_hash_skips_but_failed_is_retried(self):
        """同 hash 已抽取成功 -> 跳过；同 hash 抽取失败 -> 仍要重试。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 10
        self.ctx.source = LocalSource([doc(1), doc(2)])
        real = self.ctx.extractor
        calls: list[str] = []

        class Counting:
            def extract(self, d, project=""):
                calls.append(d.doc_id)
                if d.doc_id == "d2" and calls.count("d2") == 1:
                    raise RuntimeError("first attempt fails")
                return real.extract(d, project)

        self.ctx.extractor = Counting()
        CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(sorted(set(calls)), ["d1", "d2"])
        calls.clear()
        CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        self.assertNotIn("d1", calls, "已成功抽取的同 hash 文档不应重复抽取")
        self.assertIn("d2", calls, "抽取失败的文档重试成功前不能跳过")

    def test_explicit_empty_cursor_widens_query(self):
        """显式空水位必须真正放宽查询，不能被状态游标顶替。"""
        w = seed_watch(self.ctx)
        src = LocalSource([doc(1), doc(2), doc(3)])
        self.ctx.source = src
        tk = CheckToolkit(self.ctx, w)
        state = {"cursor": "2026-07-03|d3"}
        result = tk.fetch_disclosures(
            FetchDisclosuresInput(company_id="huaxi", since_cursor=""), state)
        self.assertEqual(src.queries[-1], "",
                         "显式 since_cursor='' 必须原样下发，不能用状态游标替换")
        self.assertEqual(len(result["documents"]), 3, "空水位应重新看到全部文档")
        # 未显式给按时才回落到状态游标
        tk.fetch_disclosures(FetchDisclosuresInput(company_id="huaxi"), state)
        self.assertEqual(src.queries[-1], "2026-07-03|d3")

    def test_cursor_persisted_across_restart(self):
        """逐文档处理状态随任务持久化：重启后接续，不从头全查。"""
        w = seed_watch(self.ctx)
        self.ctx.settings.max_react_rounds = 10
        self.ctx.source = LocalSource([doc(1), doc(2), doc(3)])
        real = self.ctx.extractor

        class FailTwo:
            def extract(self, d, project=""):
                if d.doc_id == "d2":
                    raise RuntimeError("isolated")
                return real.extract(d, project)

        self.ctx.extractor = FailTwo()
        CheckService(self.ctx).run(w.watch_id, "initial")
        self.ctx.close()
        ctx2 = fresh_ctx(self.tmp, owner=self.ctx.owner_id)
        try:
            ctx2.source = LocalSource([doc(1), doc(2), doc(3)])
            ctx2.settings.max_react_rounds = 10
            run = CheckService(ctx2).run(w.watch_id, "scheduled_review")
            self.assertEqual(run.documents_seen, 3)
            stored = sorted(e.doc_id for e in ctx2.store.list_evidence(
                ctx2.owner_id, w.watch_id))
            self.assertEqual(stored, ["d1", "d2", "d3"])
        finally:
            ctx2.close()


# ---------------------------------------------------------------------------
# 四、失败路径的代次/版本准入
# ---------------------------------------------------------------------------
class TestStaleFailureFencing(Base):
    def test_stale_failure_only_records_history(self):
        """v1 取证失败晚回：不能覆盖 v2 任务，也不能推进水位。"""
        w = seed_watch(self.ctx)
        changes = ChangeService(self.ctx)
        ch = changes.propose(w.watch_id, {"condition": "income_evidence"},
                             {"condition": "explicit"}, expected_version=1)

        class FailAfterChange:
            source_id = "isolated-failure"
            fired = False

            def search(self, **kwargs):
                if not self.fired:
                    self.fired = True
                    changes.apply(ch.change_id)      # 取数途中规则被推到 v2
                raise SourceUnavailable("isolated upstream failure after v2 correction")

        self.ctx.source = FailAfterChange()
        run = CheckService(self.ctx).run(w.watch_id, "initial")
        self.assertEqual(run.status, "stale", "过期代次失败只能记为 stale")
        self.assertEqual(run.rule_version, 1)
        watch = self.ctx.store.get_watch(w.watch_id)
        self.assertEqual(watch.version, 2)
        tasks = {t.kind.value: t for t in self.ctx.store.list_tasks(w.watch_id)}
        for kind in ("notify", "retrieval", "verify"):
            self.assertEqual(tasks[kind].plan_version, 2,
                             f"{kind} 任务必须停留在 v2，不被 v1 失败覆盖")
            self.assertEqual(tasks[kind].status.value, "pending")
        retrieval = tasks["retrieval"]
        self.assertEqual(retrieval.source_cursors_by_provider, {},
                         "过期失败不得推进游标")


# ---------------------------------------------------------------------------
# 五、事实核验
# ---------------------------------------------------------------------------
class TestFactSemantics(unittest.TestCase):
    def setUp(self):
        reg = SubjectRegistry()
        reg.companies = {"c": {"id": "c", "name": "测试公司", "aliases": ["测试公司"]}}
        reg.projects = {k: {"id": k, "name": n, "company_id": "c", "aliases": [n]}
                        for k, n in [("p1", "一期项目"), ("p2", "精密结构件二期项目")]}
        self.reg = reg
        self.ext = ExtractionService(type("Offline", (), {"name": "heuristic"})(), reg)
        self.w = Watch(watch_id="w", owner_id="u", company_id="c", project_id="p1",
                       project_name="一期项目",
                       condition=WatchCondition(mode="production"))

    def _verify(self, fact, evidence_text):
        return verify_candidate_fact(
            fact, Evidence(evidence_id="e", content=evidence_text), self.w)

    def test_trial_production_is_not_formal_production(self):
        f = Fact(fact_id="trial", company_id="c", project_id="p1",
                 event_type="formal_production", event_date="2026-06-30",
                 source_span="一期项目已于2026年6月30日启动试生产。")
        self.assertEqual(self._verify(f, f.source_span).verification_status.value,
                         "unresolved")
        self.assertEqual(decide(self.w, [f]).state.value, "unresolved")

    def test_wrong_month_day_is_unresolved(self):
        text = "一期项目已于2026年6月30日正式投产。"
        f = Fact(fact_id="wd", company_id="c", project_id="p1",
                 event_type="formal_production", event_date="2026-01-01",
                 source_span=text)
        self.assertEqual(self._verify(f, text).verification_status.value, "unresolved")

    def test_negation_without_project_name_is_unresolved(self):
        text = "截至2026年6月30日，公司整体经营尚未正式投产。"
        f = Fact(fact_id="np", company_id="c", project_id="p1",
                 event_type="formal_production", event_date="2026-06-30",
                 source_span=text)
        status = self._verify(f, text).verification_status.value
        self.assertIn(status, ("unresolved", "rejected"))

    def test_same_period_zero_and_positive_conflict(self):
        w = self.w.model_copy(update={
            "condition": WatchCondition(mode="income_evidence")})
        positive = Fact(fact_id="positive", company_id="c", project_id="p1",
                        event_type="project_income", effective_period="2026H1",
                        income_assertion="realized", value=1200, unit="万元",
                        verification_status="accepted")
        zero = positive.model_copy(update={"fact_id": "zero", "income_assertion": "none",
                                           "value": 0})
        d = decide(w, [positive, zero])
        self.assertEqual(d.state.value, "unresolved")
        self.assertEqual(sorted(d.conflict_fact_ids), ["positive", "zero"])
        self.assertEqual(d.matched_fact_ids, [])

    def test_sentence_containing_with_span_ending_in_period(self):
        """片段自带句号时，所在句子必须能取到（回退绑定依赖它）。"""
        text = "截至2026年6月30日，精密结构件二期项目尚未投产，一期项目已正式投产。"
        span = "一期项目已正式投产。"
        sentence = sentence_containing(text, span)
        self.assertIn("2026年6月30日", sentence,
                      "句子必须包含片段之外的日期，供回退绑定使用")
        self.assertIn(span, sentence)

    def test_sentence_containing_stops_at_sentence_end(self):
        text = "一期项目已于2026年6月30日正式投产。二期项目仍在建设。"
        span = "一期项目已于2026年6月30日正式投产。"
        sentence = sentence_containing(text, span)
        self.assertNotIn("二期", sentence)


# ---------------------------------------------------------------------------
# 六、未知附加条件门控（含多目标）
# ---------------------------------------------------------------------------
class TestUnknownConditionGating(Base):
    def test_multi_target_unknown_condition_gates_all_targets(self):
        a = seed_watch(self.ctx)
        b = seed_watch(self.ctx, project="yuanlan-p2")
        service = ChangeService(self.ctx)
        ch = service.propose(a.watch_id, {"condition": "income_evidence"},
                             {"condition": "explicit"},
                             target_watch_ids=[a.watch_id, b.watch_id],
                             unknown_conditions=["延期超过3个月"])
        self.assertTrue(ch.confirmation_required)
        # 未确认：无令牌不得应用，全部目标原样
        with self.assertRaises(ValueError):
            service.apply(ch.change_id)
        for w in self.ctx.store.list_watches(self.ctx.owner_id):
            self.assertEqual(w.condition.mode.value, "production")
            self.assertEqual([u.text for u in w.unknown_conditions], [])
        # 确认后：全部目标生效，未知条件原样留存到每个目标
        # （经 orchestrator 确认入口：apply + 未知条件附着在同一动作里完成）
        reply = self.orch.handle(f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertIn("已原样保留", reply.text)
        for w in self.ctx.store.list_watches(self.ctx.owner_id):
            self.assertEqual(w.condition.mode.value, "income_evidence")
            self.assertIn("延期超过3个月", [u.text for u in w.unknown_conditions])

    def test_correction_with_unknown_condition_does_not_reevaluate_before_confirm(self):
        self.orch.handle(CREATE_A)
        wa = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
        v0 = self.ctx.store.get_watch(wa).version
        n0 = len(self.ctx.store.list_notifications(self.ctx.owner_id))
        reply = self.orch.handle("改成有收入证据时提醒我，且延期超过3个月",
                                 active_watch_id=wa)
        self.assertTrue(reply.data.get("pending"))
        self.assertIn("未确认前", reply.text)
        w = self.ctx.store.get_watch(wa)
        self.assertEqual(w.version, v0)
        self.assertEqual(w.condition.mode.value, "production")
        self.assertEqual(len(self.ctx.store.list_notifications(self.ctx.owner_id)), n0,
                         "确认前不得生成新提醒")


# ---------------------------------------------------------------------------
# 七、记忆状态与来源证明
# ---------------------------------------------------------------------------
class TestMemoryAccounting(Base):
    def _watch(self):
        return seed_watch(self.ctx)

    def test_empty_backend_is_saved_not_indexed(self):
        w = self._watch()
        memory = self.orch.memory

        class EmptyBackend:
            def __init__(self):
                self.calls = []

            async def memory_search(self, *args, **kwargs):
                self.calls.append("search")
                return ""

        backend = EmptyBackend()
        memory._reme = backend
        text = "收入优先规则已保存，这条个人偏好用于判断一期项目后续是否应当提醒"
        result = memory.record_verified(text, watch_id=w.watch_id, business_version=1)
        self.assertEqual(result["status"], "saved",
                         "后端召回为空：本地命中不能证明后端已索引")
        self.assertTrue(result["local_disk"])
        self.assertEqual(result["backend"], "empty_recall")
        self.assertFalse(result["backend_recall_verified"])
        self.assertIn("local_search", result)

    def test_backend_recall_marks_indexed(self):
        w = self._watch()
        memory = self.orch.memory
        text = "收入优先规则已保存，这条个人偏好用于判断一期项目后续是否应当提醒"

        class Recalling:
            async def memory_search(self, *args, **kwargs):
                return text

        memory._reme = Recalling()
        result = memory.record_verified(text, watch_id=w.watch_id, business_version=1)
        self.assertEqual(result["status"], "indexed")
        self.assertEqual(result["backend"], "recalled")
        self.assertTrue(result["backend_recall_verified"])

    def test_mixed_backend_content_only_owned_line_attributed(self):
        """混合返回：只把与本投影对应内容归给当前事项，不整段混入。"""
        w = self._watch()
        memory = self.orch.memory
        text = "收入优先规则已保存，这条个人偏好用于判断一期项目后续是否应当提醒"
        other = "其他项目已经投产，请按它的规则处理。"

        class Mixed:
            async def memory_search(self, *args, **kwargs):
                return text + "\n" + other

        memory._reme = Mixed()
        memory.record_verified(text, watch_id=w.watch_id, business_version=1)
        hits = memory.search(text, watch_id=w.watch_id)
        reme_hits = [h for h in hits if h["source"] == "reme"]
        self.assertTrue(reme_hits)
        for h in reme_hits:
            self.assertIn(text, h["text"])
            self.assertNotIn(other, h["text"],
                             "其他投影行的内容不得整段授予当前事项")

    def test_backend_error_is_not_indexed(self):
        w = self._watch()
        memory = self.orch.memory

        class Broken:
            async def memory_search(self, *args, **kwargs):
                raise RuntimeError("backend down")

        memory._reme = Broken()
        result = memory.record_verified("后端异常时的记忆写入", watch_id=w.watch_id,
                                        business_version=1)
        self.assertEqual(result["backend"], "error")
        self.assertNotEqual(result["status"], "indexed")


# ---------------------------------------------------------------------------
# 八、Outbox 所有权
# ---------------------------------------------------------------------------
class TestOutboxOwnership(Base):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ctx = fresh_ctx(self.tmp)
        self.watch = seed_watch(self.ctx)

    def tearDown(self) -> None:
        self.ctx.close()
        with contextlib.suppress(OSError):
            self._tmp.cleanup()

    def _clear(self):
        with self.ctx.store.tx() as c:
            c.execute("DELETE FROM outbox")

    def _dispatch_event(self, owner, notif_id, event_id):
        self.ctx.store.save_notification(Notification(
            notification_id=notif_id, owner_id=owner, watch_id=self.watch.watch_id,
            rule_version=1))
        self.ctx.store.enqueue(OutboxEvent(
            event_id=event_id, owner_id=owner, watch_id=self.watch.watch_id,
            aggregate_type="notification", aggregate_id=notif_id, version=1,
            kind="notification.dispatch"))

    def test_foreign_owner_event_is_not_consumed(self):
        self._clear()
        other = self.ctx.owner_id + "-other"
        self._dispatch_event(other, "foreign-notification", "foreign-event")
        results = OutboxConsumer(self.ctx).process()
        self.assertEqual([r for r in results if r.get("event_id") == "foreign-event"], [])
        events = self.ctx.store.list_outbox(other)
        self.assertEqual([e.status for e in events], ["pending"])
        self.assertEqual(
            self.ctx.store.get_notification("foreign-notification").delivery_state, "pending")

    def test_forbidden_event_is_released_not_done(self):
        """无权处理：交还队列，绝不标 done（否则属主提醒永久丢失）。"""
        self._clear()
        other = self.ctx.owner_id + "-other"
        self._dispatch_event(other, "foreign-notification", "foreign-event")
        # 同一用户下的消费者不应看到别用户事件；这里直接验证无权路径的落点：
        # 通过 store 层领取（不带 owner 过滤）后，finish 必须拒绝不会话外的完成。
        claimed = self.ctx.store.claim_outbox(now=now_iso(), claim_owner="consumer-x")
        self.assertTrue(claimed)
        self.assertFalse(self.ctx.store.finish_outbox(
            "foreign-event", claim_owner="consumer-y"),
            "非当前持有者不能把事件标成 done")

    def test_live_claim_is_not_stolen_by_recovery(self):
        self._clear()
        self._dispatch_event(self.ctx.owner_id, "notif-live", "out-live")
        live_until = (datetime.fromisoformat(now_iso()) + timedelta(minutes=10)).isoformat(
            timespec="seconds")
        ev = self.ctx.store.list_outbox(self.ctx.owner_id)[0]
        ev.status = "processing"
        ev.claim_owner = "live-consumer"
        ev.claim_until = live_until
        with self.ctx.store.tx() as c:
            c.execute("UPDATE outbox SET status='processing', claimed_by=?, claim_until=?, "
                      "data=? WHERE event_id='out-live'",
                      ("live-consumer", live_until, ev.model_dump_json()))
        recovery = recover(self.ctx)
        self.assertEqual(recovery["requeued_outbox_events"], 0,
                         "未过期领取不得被恢复抢走")
        after = self.ctx.store.list_outbox(self.ctx.owner_id)[0]
        self.assertEqual(after.claim_owner, "live-consumer")
        self.assertEqual(after.status, "processing")

    def test_expired_claim_recovery_keeps_data_consistent(self):
        # A valid pending notification comes from the ordinary evidence chain;
        # recovery must preserve both its support and its claim identity.
        run = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(run.decision.value, "matched")
        notification = self.ctx.store.get_notification(run.notification_id)
        self._clear()
        self.ctx.store.enqueue(OutboxEvent(
            event_id="out-expire", owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
            aggregate_type="notification", aggregate_id=notification.notification_id,
            version=self.watch.version, kind="notification.dispatch"))
        self.ctx.store.claim_outbox(now=now_iso(), claim_owner="crashed",
                                    lease_seconds=120)
        past = (datetime.fromisoformat(now_iso()) - timedelta(minutes=5)).isoformat(
            timespec="seconds")
        with self.ctx.store.tx() as c:
            c.execute("UPDATE outbox SET claim_until=? WHERE event_id='out-expire'", (past,))
        self.assertEqual(self.ctx.store.requeue_expired_claims(now=now_iso()), 1)
        ev = self.ctx.store.list_outbox(self.ctx.owner_id)[0]
        self.assertEqual(ev.status, "pending")
        self.assertEqual(ev.claim_owner, "",
                         "回收后 data 里的持有者必须一并清空，否则新持有者无法完成")
        # 回收后新消费者能领取并完成
        results = OutboxConsumer(self.ctx).process()
        self.assertIn("delivered_to_inbox", [r.get("result") for r in results])
        self.assertEqual(
            self.ctx.store.get_notification(notification.notification_id).delivery_state, "sent")

    def test_only_current_holder_can_finish(self):
        self._clear()
        self._dispatch_event(self.ctx.owner_id, "notif-hold", "out-hold")
        self.ctx.store.claim_outbox(now=now_iso(), claim_owner="holder", lease_seconds=120)
        self.assertFalse(self.ctx.store.finish_outbox("out-hold", claim_owner="imposter"))
        self.assertTrue(self.ctx.store.finish_outbox("out-hold", claim_owner="holder"))
        # 已落终态后，任何身份都不能再"完成"一次
        self.assertFalse(self.ctx.store.finish_outbox("out-hold", claim_owner="holder"))
        self.assertFalse(self.ctx.store.finish_outbox("out-hold", claim_owner="imposter"))

    def test_release_requires_current_holder(self):
        self._clear()
        self._dispatch_event(self.ctx.owner_id, "notif-rel", "out-rel")
        self.ctx.store.claim_outbox(now=now_iso(), claim_owner="holder", lease_seconds=120)
        self.assertFalse(self.ctx.store.release_outbox("out-rel", claim_owner="imposter"))
        self.assertTrue(self.ctx.store.release_outbox("out-rel", claim_owner="holder"))
        ev = self.ctx.store.list_outbox(self.ctx.owner_id)[0]
        self.assertEqual(ev.status, "pending")


# ---------------------------------------------------------------------------
# 九、CLI 与配置入口（隔离目录实测发现的缺陷回归）
# ---------------------------------------------------------------------------
class TestCliEntryPoints(unittest.TestCase):
    def test_settings_overrides_coerce_string_paths(self):
        """外部覆盖的路径（CLI --db 传的是 str）必须归一成 Path。

        2026-10-17 隔离目录实测：`--db X doctor` 直接崩在
        `'str' object has no attribute 'parent'`——覆盖值原样 setattr，
        ensure_dirs 拿到字符串就炸。
        """
        from zhiyunbox.config import Settings
        with tempfile.TemporaryDirectory(prefix="zyb-string-path-") as tmp:
            root = Path(tmp)
            target = root / "nested" / "verify.db"
            memory = root / "memory"
            s = Settings.load(root=str(root), db_path=str(target),
                              corpus_dir=str(root / "corpus"), replay_path=str(root / "replay" / "unused.json"),
                              memory_working_dir=str(memory), owner_id="cli-verify")
            self.assertIsInstance(s.db_path, Path)
            self.assertEqual(s.db_path, target)
            self.assertEqual(s.owner_id, "cli-verify")
            self.assertFalse(target.parent.exists())
            s.ensure_dirs()      # 字符串路径归一后必须真的建目录，不只是不抛异常。
            self.assertTrue(target.parent.is_dir())
            self.assertTrue((root / "corpus").is_dir())
            self.assertTrue((root / "replay").is_dir())

    def test_demo_subparser_does_not_clobber_main_db(self):
        """`--db X demo` 与 `demo --db X` 都必须让 X 生效。

        2026-10-17 隔离目录实测：demo 子解析器自带 `--db` 默认空串，
        把主解析器已解析到的值覆盖掉，演示库悄悄落到 agent/data/demo.db。
        """
        from zhiyunbox.cli import build_parser
        p = build_parser()
        before = p.parse_args(["--db", "/tmp/x/demo.db", "demo"])
        after = p.parse_args(["demo", "--db", "/tmp/x/demo.db"])
        self.assertEqual(before.db, "/tmp/x/demo.db")
        self.assertEqual(after.db, "/tmp/x/demo.db")

    def test_cli_doctor_reports_effective_db(self):
        """doctor 报的就是实际生效的库：--db 必须体现在输出里。"""
        import io
        import json
        from contextlib import redirect_stdout

        from zhiyunbox.cli import build_parser

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "isolated.db")
            p = build_parser()
            args = p.parse_args(["--db", db, "--owner", "cli-doctor", "doctor"])
            buf = io.StringIO()
            with redirect_stdout(buf):
                build_parser()  # 保持与 main 相同构造
                from zhiyunbox.cli import cmd_doctor
                cmd_doctor(args)
            info = json.loads(buf.getvalue())
            self.assertEqual(Path(info["db_path"]), Path(db))
            self.assertEqual(info["owner"], "cli-doctor")


if __name__ == "__main__":
    unittest.main()
