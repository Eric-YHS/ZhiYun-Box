"""查证完成度、模型上下文、逐页正文与心跳记账。

断言真实状态、覆盖、水位、版本、模型上下文与实际耗时，不是文案：

- 模型未查证却被记成功：未执行查询 / 未读完 / 预算未用尽就停 / 覆盖缺口
  四种情况都要按 incomplete 收尾，不写成功水位；正向空结果仍可完成。
- 桥接超时仍等慢模型线程：调用方等待受截止时间约束，超时后的模型结果
  被丢弃、不再调用工具或写现行状态，在途线程有容量上限且不无限积累。
- 旧版规则仍进当前理解上下文：被替代规则默认不返回、不进理解上下文；
  回看历史时标注失效原因；理由 / 事实 / 历史来由不被版本替代误伤。
- PDF 覆盖记账：空白页、缺页、部分失败分别记账，正文字符不含页码标记
  与失败提示，原件与可用页保留。
- 心跳能看到查证失败：失败 / 未完成 / 调度异常计入 errors，coalesced
  与 stale 不算失败，最近失败原因可见。

临时数据库、进程内替身、离线、不联网、不动业务数据。
"""
from __future__ import annotations

import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch  # noqa: E402
from test_coverage_and_authorization import LocalSource, doc  # noqa: E402

from zhiyunbox.announcements import Announcement, AnnouncementFetcher  # noqa: E402
from zhiyunbox.checks import Budget, CheckService  # noqa: E402
from zhiyunbox.framework import _ModelCallRunner, model_runner_stats  # noqa: E402
from zhiyunbox.memory import MemoryAdapter  # noqa: E402
from zhiyunbox.orchestrator import Orchestrator  # noqa: E402
from zhiyunbox.runtime import SchedulerService  # noqa: E402
from zhiyunbox.services import ChangeService  # noqa: E402
from zhiyunbox.sources import SourceUnavailable  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="zyb-completion-")
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp)
        self.addCleanup(self.ctx.close)

    def _retrieval(self, watch_id: str):
        return next(t for t in self.ctx.store.list_tasks(watch_id)
                    if t.kind.value == "retrieval")


class CountingSource(LocalSource):
    """记录真实取数次数的进程内来源。"""

    calls = 0

    def search(self, *args, **kwargs):
        type(self).calls += 1
        return super().search(*args, **kwargs)


class _StopClient:
    """立刻收尾、不发起任何取数的模型替身（模拟"模型直接 stop"）。"""

    name = "completion-stop-client"

    def plan_tool_call(self, *args, **kwargs):
        return {"action": {"stop": "结束"}}


# ---------------------------------------------------------------------------
# 一、P1-1：未执行查询 / 未读完 / 覆盖缺口 都不能按成功收尾
# ---------------------------------------------------------------------------
class TestPrematureStopIsNotSuccess(Base):
    def test_stop_without_search_is_not_a_successful_check(self):
        """来源有材料、模型一次查询都没做：不是"查过且没变化"。"""
        source = CountingSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        source.calls = 0
        self.ctx.source = source
        self.ctx.model = _StopClient()
        watch = seed_watch(self.ctx)

        run = CheckService(self.ctx).run(watch.watch_id, "initial")
        task = self._retrieval(watch.watch_id)

        self.assertEqual(source.calls, 0, "本轮没有执行取数查询，来源调用必须为 0")
        self.assertEqual(run.status, "failed", "未查证不能记成已完成")
        self.assertEqual(run.source_status, "incomplete")
        self.assertNotEqual(task.status.value, "done",
                            "取数任务不能写成已完成")
        self.assertEqual(task.last_success_at, "", "不能写成功水位")
        self.assertIn("没有执行取数查询", run.decision_reason + run.error,
                      f"要说明缺了哪一步，实际：{run.decision_reason} / {run.error}")
        self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id), [],
                         "没查证就不能据此提醒")

    def test_retry_is_scheduled_after_incomplete(self):
        """缺步骤的收尾要安排可执行重试（任务上有明确的 next_run_at）。"""
        self.ctx.source = CountingSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        CountingSource.calls = 0
        self.ctx.model = _StopClient()
        watch = seed_watch(self.ctx)
        CheckService(self.ctx).run(watch.watch_id, "initial")
        task = self._retrieval(watch.watch_id)
        self.assertTrue(task.next_run_at, "未完成收尾必须安排下次查证时间")
        self.assertIn("没有执行取数查询", task.last_error or "",
                      f"任务上要记清缺了哪一步，实际：{task.last_error}")

    def test_successful_empty_search_still_completes(self):
        """取数成功但确实没有新材料：仍然正常完成（no_material）。"""
        self.ctx.source = LocalSource([])
        watch = seed_watch(self.ctx)
        run = CheckService(self.ctx).run(watch.watch_id, "initial")

        self.assertIn("fetch_disclosures", [c["tool"] for c in run.tool_trace],
                      "本轮必须真的执行过取数查询")
        self.assertEqual(run.status, "committed")
        self.assertEqual(run.source_status, "no_material")


class TestCompletionGapBranches(unittest.TestCase):
    """_note_completion_gap 的四种缺口逐个断言（不受框架偶然性影响）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="zyb-completion-gap-")
        self.addCleanup(self._tmp.cleanup)
        self.ctx = fresh_ctx(self._tmp.name)
        self.addCleanup(self.ctx.close)
        self.svc = CheckService(self.ctx)

    def _budget(self, *, rounds=0, calls=0, seconds=60.0) -> Budget:
        b = Budget(rounds=4, tool_calls=8, seconds=seconds,
                   tool_seconds=30.0, concurrency=3)
        b.rounds = rounds
        b.tool_calls = calls
        return b

    def test_no_search_call_is_incomplete(self):
        state: dict = {}
        gap = self.svc._note_completion_gap(state, [], self._budget())
        self.assertIn("没有执行取数查询", gap)
        self.assertEqual(state["incomplete"], gap)

    def test_failed_search_is_left_to_failure_path(self):
        """取数调用失败：由 fetch_error 路径记账，不在这里重复判成覆盖缺口。"""
        state: dict = {"fetch_error": "来源不可用"}
        trace = [{"tool": "fetch_disclosures", "ok": False}]
        self.assertEqual(self.svc._note_completion_gap(state, trace, self._budget()), "")

    def test_coverage_gap_is_incomplete(self):
        state: dict = {"coverage_gap": "公告列表已翻到上限"}
        trace = [{"tool": "fetch_disclosures", "ok": True}]
        gap = self.svc._note_completion_gap(state, trace, self._budget())
        self.assertIn("来源覆盖不完整", gap)

    def test_nothing_read_is_incomplete(self):
        state: dict = {"pending_documents": ["d1", "d2"]}
        trace = [{"tool": "fetch_disclosures", "ok": True}]
        gap = self.svc._note_completion_gap(state, trace, self._budget())
        self.assertIn("一份都没读", gap)

    def test_leftover_with_budget_left_is_incomplete(self):
        """预算没用尽却留下未读材料：模型提前停下，不能记成"查完"。"""
        state: dict = {"pending_documents": ["d3"]}
        trace = [{"tool": "fetch_disclosures", "ok": True},
                 {"tool": "read_project_evidence", "ok": True}]
        gap = self.svc._note_completion_gap(state, trace, self._budget())
        self.assertIn("预算未用尽", gap)

    def test_leftover_under_budget_exhaustion_still_completes(self):
        """受预算约束留下未读材料：既有语义不变，不算缺口。"""
        state: dict = {"pending_documents": ["d3"]}
        trace = [{"tool": "fetch_disclosures", "ok": True},
                 {"tool": "read_project_evidence", "ok": True}]
        budget = self._budget(rounds=4, calls=8)
        self.assertEqual(self.svc._note_completion_gap(state, trace, budget), "")
        self.assertNotIn("incomplete", state)

    def test_unfinished_documents_is_incomplete(self):
        state: dict = {"unfinished_documents": ["d9"]}
        trace = [{"tool": "fetch_disclosures", "ok": True},
                 {"tool": "read_project_evidence", "ok": True}]
        budget = self._budget(rounds=4, calls=8)
        gap = self.svc._note_completion_gap(state, trace, budget)
        self.assertIn("未读完", gap)

    def test_clean_success_has_no_gap(self):
        state: dict = {}
        trace = [{"tool": "fetch_disclosures", "ok": True},
                 {"tool": "read_project_evidence", "ok": True}]
        self.assertEqual(self.svc._note_completion_gap(state, trace, self._budget()), "")
        self.assertNotIn("incomplete", state)


# ---------------------------------------------------------------------------
# 二、P1-2：桥接超时不再等慢模型线程
# ---------------------------------------------------------------------------
class TestBridgeTimeoutIsBounded(Base):
    def _slow_client(self, delay: float = 0.8):
        class Slow:
            name = "completion-slow-client"

            def plan_tool_call(self, *args, **kwargs):
                time.sleep(delay)
                return {"action": {"stop": "done"}}

        return Slow()

    def test_caller_wait_is_bounded_by_deadline(self):
        """总时限 0.12s、单工具 0.04s、模型阻塞 0.8s：不能等满 0.8s。"""
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.ctx.model = self._slow_client()
        self.ctx.settings.max_tool_seconds = 0.04
        self.ctx.settings.max_round_seconds = 0.12
        watch = seed_watch(self.ctx)

        started = time.monotonic()
        run = CheckService(self.ctx).run(watch.watch_id, "initial")
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.45,
                        f"调用方等待必须受截止时间约束，实际 {elapsed:.3f}s")
        self.assertNotEqual(run.status, "committed", "超时不能记成查证成功")
        self.assertEqual(run.source_status, "incomplete")
        self.assertFalse(
            any(c["tool"] == "read_project_evidence" and c["ok"] for c in run.tool_trace),
            "超时后的模型结果不能再调用工具读材料")

    def test_timeout_does_not_write_success_watermark(self):
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.ctx.model = self._slow_client()
        self.ctx.settings.max_tool_seconds = 0.04
        self.ctx.settings.max_round_seconds = 0.12
        watch = seed_watch(self.ctx)
        CheckService(self.ctx).run(watch.watch_id, "initial")
        task = self._retrieval(watch.watch_id)
        self.assertEqual(task.last_success_at, "", "超时不能写成功水位")
        self.assertNotEqual(task.status.value, "done")

    def _on_loop(self, coro, timeout: float = 10.0):
        """在常驻事件循环里跑一段协程（与生产路径同一个循环）。"""
        import asyncio

        from zhiyunbox.framework import _LoopRunner

        runner = _LoopRunner.get()
        fut = asyncio.run_coroutine_threadsafe(coro, runner.loop)
        return fut.result(timeout=timeout)

    def test_late_model_result_is_discarded_not_written(self):
        """超时后晚回的结果被丢弃：不进 future、不回写本轮状态。"""
        import asyncio

        done = threading.Event()

        def slow():
            time.sleep(0.3)
            done.set()
            return {"action": {"stop": "太晚"}}

        async def scenario():
            fut = _ModelCallRunner.submit(asyncio.get_event_loop(), slow, cap=4,
                                          name="completion-late")
            assert fut is not None, "容量未满时必须接受提交"
            try:
                await asyncio.wait_for(fut, timeout=0.05)
            except Exception:
                pass        # 超时即返回：不等慢线程
            return fut

        before = model_runner_stats()["discarded"]
        fut = self._on_loop(scenario())
        self.assertTrue(fut.cancelled(), "超时后必须取消该 future，晚回结果无处可写")
        self.assertTrue(done.wait(2.0), "慢线程仍在跑（未被等待抵消），但结果已作废")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if model_runner_stats()["discarded"] > before:
                break
            time.sleep(0.02)
        self.assertGreater(model_runner_stats()["discarded"], before,
                           "晚回结果必须被丢弃，而不是回写本轮")

    def test_inflight_threads_are_bounded(self):
        """在途模型线程有容量上限：满了就不再排队积压。"""
        import asyncio

        cap = 2

        async def scenario():
            accepted = []
            for _ in range(cap + 3):
                fut = _ModelCallRunner.submit(
                    asyncio.get_event_loop(),
                    lambda: (time.sleep(0.4), {"action": {"stop": ""}})[1],
                    cap=cap, name="completion-cap")
                accepted.append(fut)
            return accepted

        accepted = [f for f in self._on_loop(scenario()) if f is not None]
        self.assertLessEqual(len(accepted), cap,
                             f"容量上限 {cap} 必须真正约束在途线程，实际接受 {len(accepted)}")
        self.assertLessEqual(model_runner_stats()["inflight"], cap)
        for f in accepted:
            try:
                f.cancel()
            except Exception:
                pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and model_runner_stats()["inflight"] > 0:
            time.sleep(0.05)
        self.assertEqual(model_runner_stats()["inflight"], 0,
                         "线程退出后必须注销，不能无限积累")


# ---------------------------------------------------------------------------
# 三、P1-3：被替代的旧规则不进当前理解上下文
# ---------------------------------------------------------------------------
class TestSupersededRuleIsNotCurrent(Base):
    def setUp(self) -> None:
        super().setUp()
        self.ctx.settings.memory_enabled = True
        self.ctx.settings.memory_backend = "reme"
        self.watch = seed_watch(self.ctx)
        self.memory = MemoryAdapter(self.ctx)
        self.old = "一期项目关注规则：只在正式投产时提醒，不按收入提醒。"
        self.new = "一期项目关注规则：只在有明确项目收入证据时提醒，不再按投产提醒。"
        self.memory.record_verified(self.old, watch_id=self.watch.watch_id,
                                    business_version=1)
        svc = ChangeService(self.ctx)
        change = svc.propose(self.watch.watch_id, {"condition": "income_evidence"},
                             {"condition": "explicit"}, force_confirmation=True)
        _, current = svc.apply(change.change_id,
                               confirmation_token=change.confirmation_token)
        self.current = current
        self.memory.record_verified(self.new, watch_id=self.watch.watch_id,
                                    business_version=current.version)

    def test_rule_was_actually_superseded(self):
        self.assertGreater(self.current.version, 1)
        self.assertEqual(self.current.condition.mode.value, "income_evidence")

    def test_default_search_returns_only_current_rule(self):
        hits = self.memory.search("一期项目 关注规则 提醒",
                                  watch_id=self.watch.watch_id, limit=12)
        texts = [h.get("text", "") for h in hits]
        self.assertTrue(any(self.new[:12] in t for t in texts),
                        f"当前规则必须能召回：{texts}")
        self.assertFalse(any(self.old[:12] in t for t in texts),
                         f"旧规则默认不能作为现行规则返回：{texts}")
        for h in hits:
            if h.get("kind") == "rule":
                self.assertTrue(h.get("valid", True), f"返回结果里有失效规则：{h}")

    def test_old_rule_does_not_reach_understanding_context(self):
        original = self.ctx.model
        captured: list[str] = []

        class Capture:
            name = "heuristic"
            prompts: list[str] = captured

            def complete_json(self, system, user, **kwargs):
                captured.append(user)
                return original.complete_json(system, user, **kwargs)

            def plan_tool_call(self, *args, **kwargs):
                return getattr(original, "plan_tool_call", lambda *a, **k: None)(*args, **kwargs)

        self.ctx.model = Capture()
        Orchestrator(self.ctx).handle("一期项目 关注规则 提醒",
                                      active_watch_id=self.watch.watch_id)
        self.assertTrue(captured, "理解流程必须真的调用过模型")
        self.assertFalse(any(self.old[:12] in p for p in captured),
                         "被替代的旧规则不能进模型理解上下文")

    def test_history_lookup_returns_old_rule_marked_invalid(self):
        hits = self.memory.search_history("一期项目 关注规则 提醒",
                                          watch_id=self.watch.watch_id, limit=12)
        old_hits = [h for h in hits if self.old[:12] in h.get("text", "")]
        self.assertTrue(old_hits, "回看历史时要能看到旧规则")
        for h in old_hits:
            self.assertFalse(h.get("valid", True), f"旧规则必须标注失效：{h}")
            self.assertTrue(h.get("historical"))
            self.assertIn("替代", h.get("superseded_reason") or "")

    def test_reason_and_fact_are_not_superseded_by_version(self):
        """理由与有出处的事实不因版本更替而失效：不能一刀切删旧版本。"""
        reason = "一期项目关注理由：客户要求投产即同步。"
        fact = "一期项目已于2026年6月30日正式投产。"
        self.memory.record_verified(reason, watch_id=self.watch.watch_id,
                                    business_version=1, kind="reason")
        self.memory.record_verified(fact, watch_id=self.watch.watch_id,
                                    business_version=1, kind="fact",
                                    source_event_id="evt-completion")
        hits = self.memory.search("一期项目 关注理由 投产",
                                  watch_id=self.watch.watch_id, limit=12)
        texts = [h.get("text", "") for h in hits]
        self.assertTrue(any(reason[:10] in t for t in texts), f"理由不应被版本替代：{texts}")
        self.assertTrue(any(fact[:10] in t for t in texts), f"事实不应被版本替代：{texts}")


# ---------------------------------------------------------------------------
# 四、P2-1：PDF 覆盖记账
# ---------------------------------------------------------------------------
def _ann(ann_id: str) -> Announcement:
    return Announcement(ann_id=ann_id, code="000001", name="completion",
                        title="completion", publish_time="2026-10-18",
                        attach_path="/completion.pdf",
                        pdf_url="https://example.invalid/completion.pdf")


class _Response:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


PAGE_TEXT = "本期项目已实现收入1200万元。"


class TestPdfCoverageAccounting(Base):
    def setUp(self):
        super().setUp()
        # 相同假PDF配不同Reader；每用例从冷缓存测试真实页状态分类。
        from zhiyunbox import announcements
        cache = patch.object(announcements, "_PAGE_PARSE_CACHE", announcements._PageParseCache())
        cache.start()
        self.addCleanup(cache.stop)

    def test_blank_pdf_is_empty_text_not_ok(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(10):
            writer.add_blank_page(width=612, height=792)
        buffer = io.BytesIO()
        writer.write(buffer)
        result = AnnouncementFetcher(
            Path(self.tmp) / "blank",
            download=lambda *a, **k: _Response(buffer.getvalue())).fetch(_ann("blank"))
        self.assertEqual(result.status, "empty_text", "空白扫描件不能标 ok")
        self.assertEqual(result.pages, 10)
        self.assertEqual(result.chars, 0, "页码标记不能算正文字符")
        self.assertEqual(len(result.page_states), 10)
        self.assertTrue(all(p["status"] == "empty" for p in result.page_states))

    def test_partial_page_failure_is_partial_with_gap(self):
        class OkPage:
            def extract_text(self):
                return PAGE_TEXT * 8

        class BrokenPage:
            def extract_text(self):
                raise ValueError("damaged page text")

        class Reader:
            def __init__(self, *args):
                self.pages = [OkPage(), BrokenPage()]

        result = AnnouncementFetcher(
            Path(self.tmp) / "partial",
            download=lambda *a, **k: _Response(b"%PDF-completion"))
        with patch("pypdf.PdfReader", Reader):
            fetched = result.fetch(_ann("partial"))

        self.assertEqual(fetched.status, "partial", "部分页失败不能标 ok")
        self.assertEqual(fetched.pages, 2)
        self.assertIn("缺页", fetched.error + " ".join(
            str(p.get("error") or "") for p in fetched.page_states),
            "要说清缺口：缺页不算已查完")
        self.assertEqual(fetched.meta.get("failed_pages"), [2])
        self.assertEqual(fetched.meta.get("ok_pages"), [1])
        body = Path(fetched.text_path).read_text(encoding="utf-8") if fetched.text_path else ""
        self.assertIn("抽取失败", body, "失败页要在正文里如实标注")
        self.assertGreater(fetched.chars, 0, "可用页要保留")
        self.assertEqual(fetched.chars, len(PAGE_TEXT * 8),
                         "chars 只计成功页的正文，不含页码标记与失败提示")
        self.assertTrue(Path(fetched.pdf_path).exists(), "原件必须保留")

    def test_body_chars_exclude_page_markers(self):
        class OnePage:
            def extract_text(self):
                return "正文内容" * 20

        class Reader:
            def __init__(self, *args):
                self.pages = [OnePage()]

        result = AnnouncementFetcher(
            Path(self.tmp) / "one",
            download=lambda *a, **k: _Response(b"%PDF-completion"))
        with patch("pypdf.PdfReader", Reader):
            fetched = result.fetch(_ann("one"))
        self.assertEqual(fetched.status, "ok")
        self.assertEqual(fetched.chars, len("正文内容" * 20),
                         "chars 只能是正文字符，不含页码标记")

    def test_all_pages_failed_is_not_ok(self):
        class BrokenPage:
            def extract_text(self):
                raise ValueError("damaged")

        class Reader:
            def __init__(self, *args):
                self.pages = [BrokenPage(), BrokenPage()]

        result = AnnouncementFetcher(
            Path(self.tmp) / "allbad",
            download=lambda *a, **k: _Response(b"%PDF-completion"))
        with patch("pypdf.PdfReader", Reader):
            fetched = result.fetch(_ann("allbad"))
        self.assertIn(fetched.status, ("parse_failed", "empty_text"))
        self.assertEqual(fetched.chars, 0)


# ---------------------------------------------------------------------------
# 五、P2-2：心跳能看到查证失败
# ---------------------------------------------------------------------------
class TestHeartbeatShowsFailures(Base):
    def test_check_failures_appear_in_heartbeat(self):
        class Failing:
            source_id = "completion-failing-source"

            def search(self, *args, **kwargs):
                raise SourceUnavailable("completion injected unavailable source")

            def get(self, doc_id):
                raise SourceUnavailable("completion injected unavailable source")

        self.ctx.source = Failing()
        watch = seed_watch(self.ctx)
        watch.schedule = "every:0.15s"
        self.ctx.store.save_watch(watch)
        svc = SchedulerService(self.ctx)
        beat = svc.run_until(seconds=0.8, tick_seconds=0.05, heartbeat_every=0.1,
                             heartbeat_file=str(Path(self.tmp) / "heartbeat.json"),
                             log=lambda *a: None)
        runs = self.ctx.store.list_runs(watch.watch_id)
        failed = [r for r in runs if r.status == "failed"]

        self.assertTrue(failed, "注入的取数失败必须真的产生失败运行")
        self.assertGreaterEqual(beat["errors"], 1,
                                f"心跳里的 errors 必须反映查证失败，实际 {beat['errors']}")
        self.assertGreaterEqual(beat["checks"]["failed"], 1)
        self.assertTrue(beat["last_failure"], "心跳要能看到最近一次失败原因")
        self.assertIn("unavailable", str(beat["last_failure"]))

    def test_coalesced_is_not_counted_as_failure(self):
        svc = SchedulerService(self.ctx)
        svc._record_check("w1", {"status": "coalesced"})
        svc._record_check("w1", {"status": "stale", "stale_reason": "执行已过期"})
        svc._record_check("w1", {"status": "committed", "source_status": "no_material"})
        self.assertEqual(svc._error_count(), 0,
                         "合并 / 过期 / 确实没新材料都不算失败")
        self.assertEqual(svc.stats["checks"]["coalesced"], 1)
        self.assertEqual(svc.stats["checks"]["no_material"], 1)

    def test_incomplete_and_error_are_counted(self):
        svc = SchedulerService(self.ctx)
        svc._record_check("w1", {"status": "failed", "source_status": "incomplete",
                                 "error": "取数未完成"})
        svc._record_check("w1", {"status": "failed", "source_status": "failed",
                                 "error": "来源不可用"})
        svc._record_check("w1", {"status": "error", "error": "执行异常"})
        self.assertEqual(svc._error_count(), 3)
        svc.stats["scheduler_errors"] += 1
        self.assertEqual(svc._error_count(), 4, "调度器自身异常也要计入")


if __name__ == "__main__":
    unittest.main(verbosity=2)
