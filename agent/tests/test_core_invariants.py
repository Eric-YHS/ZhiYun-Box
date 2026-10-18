"""系统不变量：确认授权、收入断言、抽取超时与并发容量。

  一、确认授权：普通文本不能凭包含关键词取得执行权；
  二、收入断言：指标、肯否与数额必须绑定为同一断言；
  三、抽取超时：进入真实的未完成收尾与可执行重试；
  四、并发容量：按剩余名额原子预留，线程真正结束才释放。

临时库 / 隔离目录 / 进程内替身 / 可控事件闸门；测试结束释放所有线程并
确认退出，不留后台工作；不碰 agent/data 下的真实数据。
"""
from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime, timedelta

from test_business_rules import Base, seed_watch
from test_coverage_and_authorization import LocalSource, doc

from zhiyunbox.capacity import CapacityGate
from zhiyunbox.checks import CheckService
from zhiyunbox.models import (
    Evidence,
    Fact,
    Watch,
    WatchCondition,
    now_iso,
)
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.rules import decide, verify_candidate_fact
from zhiyunbox.runtime import SchedulerService
from zhiyunbox.services import ChangeService

FORMAL_TEXT = "一期项目已于2026年6月30日正式投产。"


class _GatedExtractor:
    """进程内抽取替身：闸门释放前一直阻塞，用于制造可控超时。"""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate
        self.calls = 0

    def extract(self, document, project: str = ""):
        self.calls += 1
        self.gate.wait(timeout=3)
        return [Fact(
            fact_id=f"fact-{document.doc_id}", company_id=document.company_id,
            project_id=document.project_id, event_type="formal_production",
            event_date="2026-06-30", source_span=document.content,
        )]


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------------------
# 一、确认授权：结构化命令，非关键词子串
# ---------------------------------------------------------------------------
class TestConfirmationAuthorization(Base):
    """chg/tok 只绑定预览；授权只认整段命令。"""

    def _propose(self, watch_id: str):
        return ChangeService(self.ctx).propose(
            watch_id, {"condition": "income_evidence"},
            {"condition": "explicit"}, force_confirmation=True)

    def _snapshot(self, watch_id: str) -> dict:
        w = self.ctx.store.get_watch(watch_id)
        tasks = {t.kind.value: (t.status.value, t.plan_version, t.evaluated_version)
                 for t in self.ctx.store.list_tasks(watch_id)}
        return {
            "version": w.version,
            "condition": w.condition.mode.value,
            "tasks": tasks,
            "notifications": len(self.ctx.store.list_notifications(self.ctx.owner_id)),
            "runs": len(self.ctx.store.list_runs(watch_id)),
        }

    def _assert_read_only(self, watch_id: str, words: str) -> None:
        ch = self._propose(watch_id)
        text = f"{words} chg={ch.change_id} tok={ch.confirmation_token}"
        before = self._snapshot(watch_id)
        reply = Orchestrator(self.ctx).handle(text)
        after = self._snapshot(watch_id)
        self.assertEqual(after, before,
                         f"只读/拒绝输入不得产生任何业务写入：{words}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview",
                         f"不得因出现关键词就应用：{words}")
        self.assertNotIn("已确认更新", reply.text)

    def test_refusal_unfinished_and_reference_are_read_only(self):
        w = seed_watch(self.ctx)
        for words in ("我不同意这个修改", "我还没有确认",
                      "上面写的是“确认”，这只是引用", "这个预览具体改什么"):
            with self.subTest(words=words):
                self._assert_read_only(w.watch_id, words)

    def test_questions_and_explanations_are_read_only(self):
        w = seed_watch(self.ctx)
        for words in ("我应该怎么确认这个预览？",
                      "确认之后会影响我已经收到的提醒吗？",
                      "“确认生效”这句话是什么意思？"):
            with self.subTest(words=words):
                self._assert_read_only(w.watch_id, words)

    def test_explicit_command_applies_once(self):
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        reply = Orchestrator(self.ctx).handle(
            f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertIn("已确认更新", reply.text)
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).condition.mode.value,
                         "income_evidence")
        version = self.ctx.store.get_watch(w.watch_id).version
        # 重复确认不得再次推进版本
        Orchestrator(self.ctx).handle(
            f"确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertEqual(self.ctx.store.get_watch(w.watch_id).version, version)

    def test_polite_prefix_command_still_applies(self):
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        Orchestrator(self.ctx).handle(
            f"好的，确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "applied")

    def test_token_is_required_for_confirm(self):
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        Orchestrator(self.ctx).handle(f"确认 chg={ch.change_id}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "preview")

    def test_cancel_without_token_rejects_and_invalidates(self):
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        before = self._snapshot(w.watch_id)
        reply = Orchestrator(self.ctx).handle(f"取消 chg={ch.change_id}")
        self.assertTrue(reply.data.get("cancelled"))
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "rejected")
        self.assertEqual(self._snapshot(w.watch_id), before,
                         "取消预览不得改动任何现行状态")
        with self.assertRaises(ValueError):
            ChangeService(self.ctx).apply(ch.change_id,
                                          confirmation_token=ch.confirmation_token)

    def test_cancel_command_with_negative_wording_still_cancels(self):
        w = seed_watch(self.ctx)
        ch = self._propose(w.watch_id)
        Orchestrator(self.ctx).handle(
            f"取消这个修改，不要确认 chg={ch.change_id} tok={ch.confirmation_token}")
        self.assertEqual(self.ctx.store.get_change(ch.change_id).status, "rejected")


# ---------------------------------------------------------------------------
# 二、收入断言：项目/指标/肯否/报告期/数额/单位绑定同一断言
# ---------------------------------------------------------------------------
class TestIncomeAssertionBinding(unittest.TestCase):
    def _watch(self) -> Watch:
        return Watch(watch_id="w", owner_id="u", company_id="c", project_id="p",
                     project_name="一期项目",
                     condition=WatchCondition(mode="income_evidence"))

    def _case(self, span: str, value, unit: str = "万元"):
        f = Fact(fact_id="f", company_id="c", project_id="p",
                 event_type="project_income", statement_type="actual",
                 income_assertion="realized", effective_period="2026H1",
                 value=value, unit=unit, source_span=span)
        verify_candidate_fact(f, Evidence(evidence_id="e", content=span), self._watch())
        return f.verification_status.value, decide(self._watch(), [f]).state.value

    def test_income_amount_not_profit_amount(self):
        span = "一期项目2026年上半年实现收入1200万元及净利润300万元。"
        self.assertEqual(self._case(span, 300), ("unresolved", "unresolved"),
                         "300 属于净利润，不能当成收入金额")
        self.assertEqual(self._case(span, 1200), ("accepted", "matched"))
        self.assertEqual(self._case(span, 999), ("unresolved", "unresolved"))

    def test_reversed_income_and_investment(self):
        span = "一期项目2026年上半年实现收入800万元，累计投入1200万元。"
        self.assertEqual(self._case(span, 800), ("accepted", "matched"))
        self.assertEqual(self._case(span, 1200), ("unresolved", "unresolved"))

    def test_negated_income_cannot_borrow_investment_amount(self):
        span = "一期项目2026年上半年累计投入1200万元，尚未实现收入。"
        self.assertEqual(self._case(span, 1200), ("unresolved", "unresolved"),
                         "否定收入不能提供正向谓词，也不能回退拿投入金额")

    def test_no_amount_does_not_borrow_other_metric(self):
        span = "一期项目2026年上半年累计投入1200万元，已实现收入。"
        self.assertEqual(self._case(span, 1200), ("unresolved", "unresolved"),
                         "收入断言没有金额时不能改用投入金额")
        self.assertEqual(self._case(span, None, unit=""), ("accepted", "matched"),
                         "金额未披露可按既定设计保存")

    def test_multiple_projects_bind_separately(self):
        span = ("一期项目2026年上半年实现收入1200万元，"
                "二期项目2026年上半年实现收入800万元。")
        self.assertEqual(self._case(span, 1200), ("accepted", "matched"))
        self.assertEqual(self._case(span, 800), ("unresolved", "unresolved"),
                         "800 属于另一个项目，不能用于当前事项")

    def test_thousands_separator_and_punctuation(self):
        span = "一期项目2026年上半年实现收入1,200万元，净利润300万元。"
        self.assertEqual(self._case(span, 1200), ("accepted", "matched"))
        self.assertEqual(self._case(span, 300), ("unresolved", "unresolved"))


# ---------------------------------------------------------------------------
# 三、抽取超时：真实未完成收尾 + 可执行重试
# ---------------------------------------------------------------------------
class TestTimeoutWrapUp(Base):
    def test_extraction_timeout_is_incomplete_with_executable_retry(self):
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.05
        self.ctx.settings.max_round_seconds = 0.5
        self.ctx.settings.max_tool_concurrency = 3
        self.ctx.source = LocalSource([doc(1, FORMAL_TEXT)])
        gate = threading.Event()
        self.ctx.extractor = _GatedExtractor(gate)
        try:
            first = CheckService(self.ctx).run(w.watch_id, "initial")
            retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                             if t.kind.value == "retrieval")
            # 超时必须是未完成，不能伪装成成功/查无材料
            self.assertEqual(first.status, "failed")
            self.assertEqual(first.source_status, "incomplete")
            self.assertEqual(first.decision.value, "unresolved")
            self.assertEqual(retrieval.status.value, "failed")
            self.assertFalse(retrieval.last_success_at,
                             "未完成不得更新成功时间")
            self.assertGreaterEqual(
                (retrieval.coverage or {}).get("unfinished_documents", 0), 1,
                "未完成范围必须如实保存")
            self.assertEqual(
                self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id), [],
                "本轮没有读完任何材料，不得落事实")
            self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id), [],
                             "未完成不得产生提醒")
            retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                       if e.payload.get("retry")]
            self.assertTrue(retries, "未完成必须登记可执行的重试")

            # 释放闸门：晚回结果不得写入业务状态
            gate.set()
            self.assertTrue(_wait_until(
                lambda: self.ctx.capacity_gate.in_use == 0
                and not self.ctx.inflight_pools))
            self.assertEqual(
                self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id), [],
                "超时后晚回的结果不得写库")

            # 到期重试真实执行，并读完原未完成材料
            retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                             if t.kind.value == "retrieval")
            retrieval.next_run_at = (datetime.fromisoformat(now_iso())
                                     - timedelta(seconds=1)).isoformat(timespec="seconds")
            self.ctx.store.save_task(retrieval)
            before = {r.run_id for r in self.ctx.store.list_runs(w.watch_id)}
            SchedulerService(self.ctx)._drain_outbox()
            new_runs = [r for r in self.ctx.store.list_runs(w.watch_id)
                        if r.run_id not in before]
            self.assertTrue(any(r.status == "committed" for r in new_runs),
                            [(r.status, r.error[:80]) for r in new_runs])
            retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                             if t.kind.value == "retrieval")
            self.assertEqual(retrieval.status.value, "done")
            self.assertTrue(retrieval.last_success_at, "读完后才更新成功时间")
            self.assertTrue(
                self.ctx.store.list_facts(self.ctx.owner_id, watch_id=w.watch_id),
                "重试必须真正读完并落事实")
        finally:
            gate.set()
            _wait_until(lambda: self.ctx.capacity_gate.in_use == 0
                        and not self.ctx.inflight_pools)


# ---------------------------------------------------------------------------
# 四、并发容量：原子预留剩余名额
# ---------------------------------------------------------------------------
class TestCapacityReservation(Base):
    def test_gate_reservation_is_atomic_under_contention(self):
        gate = CapacityGate()
        granted: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(12)

        def worker():
            barrier.wait()
            n = gate.reserve(5, 1)
            with lock:
                granted.append(n)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(granted), 5, "并发预留总数不得超过上限")
        self.assertEqual(gate.in_use, 5)
        gate.release(5)
        self.assertEqual(gate.in_use, 0)

    def test_partial_occupancy_reserves_only_free_slots(self):
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.05
        self.ctx.settings.max_round_seconds = 0.4
        self.ctx.settings.max_tool_concurrency = 3
        gate = threading.Event()
        self.ctx.extractor = _GatedExtractor(gate)
        src = LocalSource([doc(1, FORMAL_TEXT)])
        self.ctx.source = src
        try:
            first = CheckService(self.ctx).run(w.watch_id, "initial")
            self.assertEqual(first.status, "failed")
            self.assertEqual(self.ctx.capacity_gate.in_use, 1,
                             "超时未退出的线程必须继续占位")
            src.docs.update({d.doc_id: d for d in (doc(2), doc(3))})
            second = CheckService(self.ctx).run(w.watch_id, "initial")
            self.assertEqual(second.status, "failed")
            self.assertLessEqual(self.ctx.capacity_gate.in_use, 3,
                                 "已占 1、上限 3 时最多再开 2，实际不得为 4")
            retrieval = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                             if t.kind.value == "retrieval")
            self.assertGreaterEqual(
                (retrieval.coverage or {}).get("unfinished_documents", 0), 1,
                "未取得容量的材料保留待处理，不得当成已读")
        finally:
            gate.set()
            self.assertTrue(_wait_until(
                lambda: self.ctx.capacity_gate.in_use == 0
                and not self.ctx.inflight_pools),
                "释放后线程必须真正退出，不留后台工作")

    def test_full_capacity_does_not_start_new_batch(self):
        w = seed_watch(self.ctx)
        self.ctx.settings.max_tool_seconds = 0.05
        self.ctx.settings.max_round_seconds = 0.4
        self.ctx.settings.max_tool_concurrency = 1
        gate = threading.Event()
        self.ctx.extractor = _GatedExtractor(gate)
        src = LocalSource([doc(1, FORMAL_TEXT)])
        self.ctx.source = src
        try:
            CheckService(self.ctx).run(w.watch_id, "initial")
            self.assertEqual(self.ctx.capacity_gate.in_use, 1)
            src.docs[doc(2).doc_id] = doc(2)
            second = CheckService(self.ctx).run(w.watch_id, "initial")
            self.assertEqual(second.status, "failed")
            self.assertEqual(self.ctx.capacity_gate.in_use, 1,
                             "满额时不得再开新批次")
        finally:
            gate.set()
            self.assertTrue(_wait_until(
                lambda: self.ctx.capacity_gate.in_use == 0
                and not self.ctx.inflight_pools))


if __name__ == "__main__":
    unittest.main()
