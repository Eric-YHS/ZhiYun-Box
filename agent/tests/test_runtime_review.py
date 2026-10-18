"""运行时自检：临时库、本地模型替身与真实 APScheduler。
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource, doc
from zhiyunbox.checks import CheckService
from zhiyunbox.deadline import DeadlineExceeded, call_within_budget
from zhiyunbox.framework import (
    QwenPawBridgeModel, _LoopRunner, _ModelCallRunner, model_runner_stats,
)
from zhiyunbox.models import OutboxEvent, now_iso
from zhiyunbox.runtime import SchedulerService, recover


class RuntimeReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-runtime-review-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])

    def test_bridge_gets_real_tool_schemas_and_observations(self):
        """真实 QwenPaw 循环中的替身模型只能依据前一轮工具结果推进。"""
        prompts = []
        # 完整取证后零额外规划；用第二份真实材料验证读取 Observation 的承接。
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。"), doc(2)])

        class ScriptedClient:
            name = "local-observation-client"

            def plan_tool_call(self, system, user, schemas, timeout=None):
                prompts.append((user, schemas, timeout))
                if len(prompts) == 1:
                    return {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}}
                if len(prompts) == 2:
                    if "Observation(fetch_disclosures)" not in user:
                        raise AssertionError("模型没有收到取数 Observation")
                    return {"tool": "read_project_evidence", "arguments": {"document_ids": ["d1"]}}
                if "Observation(read_project_evidence)" not in user:
                    raise AssertionError("模型没有收到读取 Observation")
                return {"tool": "read_project_evidence", "arguments": {"document_ids": ["d2"]}}

        self.ctx.model = ScriptedClient()
        watch = seed_watch(self.ctx)
        run = CheckService(self.ctx).run(watch.watch_id, "initial")
        self.assertEqual(run.status, "committed", run.error)
        self.assertEqual(len(prompts), 3)
        self.assertIn("Observation(read_project_evidence)", prompts[2][0])
        self.assertEqual({s["name"] for s in prompts[0][1]},
                         {"fetch_disclosures", "read_project_evidence", "get_watch_context"})
        self.assertTrue(all(p[2] > 0 for p in prompts))
        self.assertIn(watch.watch_id, prompts[0][0])
        self.assertIn(watch.company_id, prompts[0][0])
        self.assertIn(watch.project_id, prompts[0][0])
        self.assertEqual(run.unread_documents, 0)
        self.assertEqual(run.budget["tool_calls"], 3)

    def test_model_limit_one_is_honored(self):
        settings = SimpleNamespace(max_tool_concurrency=1, max_tool_seconds=1)
        release = threading.Event()
        calls = []

        class Client:
            def plan_tool_call(self, *args, **kwargs):
                calls.append(1)
                release.wait(2)
                return {"stop": "done"}

        async def scenario():
            first = QwenPawBridgeModel(Client(), settings)
            second_state = {}
            second = QwenPawBridgeModel(Client(), settings, second_state)
            task = asyncio.create_task(first._call_api("x", []))
            await asyncio.sleep(0.03)
            try:
                await second._call_api("x", [])
                return second_state
            finally:
                release.set()
                await task

        state = _LoopRunner.get().run(scenario(), timeout=3)
        self.assertEqual(len(calls), 1)
        self.assertIn("incomplete", state)

    def test_zero_duration_does_not_start_exit_work(self):
        service = SchedulerService(self.ctx)
        with patch.object(service, "_tick") as tick:
            beat = service.run_until(seconds=0, log=lambda *_: None)
        tick.assert_not_called()
        self.assertEqual(beat["state"], "stopped")

    def test_stop_file_does_not_start_exit_work(self):
        service = SchedulerService(self.ctx)
        stop = Path(self.tmp.name) / "stop"
        stop.touch()
        with patch.object(service, "_tick") as tick:
            beat = service.run_until(seconds=1, stop_file=str(stop), log=lambda *_: None)
        tick.assert_not_called()
        self.assertEqual(beat["exit_reason"], "stop_file")

    def test_exit_waits_for_started_scheduler_job(self):
        watch = seed_watch(self.ctx)
        watch.schedule = "every:0.05s"
        self.ctx.store.save_watch(watch)
        service = SchedulerService(self.ctx)
        started = threading.Event()
        finished = threading.Event()
        beats = []

        def wake(*args):
            started.set()
            time.sleep(0.2)
            finished.set()
            return {"status": "failed", "source_status": "incomplete", "error": "controlled"}

        with patch.object(service.consumer.executor, "wake", side_effect=wake), \
                patch.object(service, "_tick"), \
                patch.object(service, "_write_heartbeat", side_effect=lambda _, data: beats.append(data)):
            final = service.run_until(seconds=0.12, tick_seconds=0.05, log=lambda *_: None)
        self.assertTrue(started.is_set())
        self.assertTrue(finished.is_set(), "stopped 心跳之前必须等待已开始查证收尾")
        self.assertEqual(final["checks"]["incomplete"], 1)
        self.assertEqual(final["errors"], 1)
        self.assertTrue(any(b["state"] == "draining" for b in beats))

    def test_unexpected_check_error_is_visible_in_heartbeat(self):
        service = SchedulerService(self.ctx)
        with patch.object(service.consumer.executor.checks, "run", side_effect=RuntimeError("local failure")):
            service._fire_watch("missing")
        self.assertEqual(service.stats["last_failure"]["error"], "local failure")
        self.assertEqual(service._error_count(), 1)

    def test_stopping_does_not_claim_the_next_outbox_check(self):
        service = SchedulerService(self.ctx)
        for index in range(2):
            self.ctx.store.enqueue(OutboxEvent(
                event_id=f"review-event-{index}", owner_id=self.ctx.owner_id,
                aggregate_type="watch", aggregate_id="local", watch_id="local",
                version=1, kind="check.requested", payload={"watch_id": "local"}))

        def wake(*args):
            service._stopping.set()
            return {"status": "committed"}

        with patch.object(service.consumer.executor, "wake", side_effect=wake) as mocked:
            results = service.consumer.process(should_stop=service._stop_requested)
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(len(results), 1)
        states = [e.status for e in self.ctx.store.list_outbox(self.ctx.owner_id)]
        self.assertEqual(states.count("done"), 1)
        self.assertEqual(states.count("pending"), 1)
        self.assertNotIn("processing", states)

    def test_io_timeout_keeps_capacity_until_the_worker_finishes(self):
        release = threading.Event()
        finished = threading.Event()

        def slow():
            release.wait(2)
            finished.set()
            return "late"

        with patch("zhiyunbox.deadline._IO_CAPACITY", threading.BoundedSemaphore(1)):
            try:
                with self.assertRaises(DeadlineExceeded):
                    call_within_budget(slow, timeout=0.02)
                with self.assertRaisesRegex(DeadlineExceeded, "容量"):
                    call_within_budget(lambda: "must not start", timeout=0.1)
            finally:
                release.set()
                self.assertTrue(finished.wait(2))
            self.assertEqual(call_within_budget(lambda: "next", timeout=0.2), "next")

    def test_model_capacity_is_reserved_before_thread_start(self):
        class IsolatedRunner(_ModelCallRunner):
            _lock = threading.Lock()
            _inflight = set()
            _spawned = 0
            _discarded = 0

        reserved = threading.Event()
        release = threading.Event()
        native_start = threading.Thread.start
        loops = [asyncio.new_event_loop(), asyncio.new_event_loop()]
        results = []

        def delayed_start(thread):
            if thread.name == "review-reserved":
                reserved.set()
                release.wait(2)
            return native_start(thread)

        def first_submit():
            results.append(IsolatedRunner.submit(loops[0], lambda: "first", cap=1,
                                                  name="review-reserved"))

        submitter = threading.Thread(target=first_submit)
        try:
            with patch.object(threading.Thread, "start", delayed_start):
                submitter.start()
                self.assertTrue(reserved.wait(2))
                second = IsolatedRunner.submit(loops[1], lambda: "second", cap=1)
                release.set()
                submitter.join(2)
            self.assertIsNone(second, "尚未启动的线程也必须占用预留容量")
            self.assertIsNotNone(results[0])
        finally:
            release.set()
            submitter.join(2)
            for loop in loops:
                loop.close()

    def test_overall_timeout_revokes_in_progress_tool_admission(self):
        """外层等待先撤回准入；同步处理器晚回不能继续提交。"""
        from zhiyunbox.checks import Budget
        from zhiyunbox.framework import run_retrieval

        captured = []
        finished = threading.Event()

        async def blocked_agent(ctx, watch, budget, state, goal, admission, trace):
            # 故意占住框架循环，模拟同步处理器尚未返回。
            time.sleep(0.15)
            captured.append(admission())
            finished.set()
            return {}

        budget = Budget(4, 6, 0.05, 1, 1)
        state = {}
        with patch("zhiyunbox.framework._run_agent", blocked_agent):
            run_retrieval(self.ctx, None, budget, state, "local", admission=lambda: (True, ""))
        self.assertTrue(finished.wait(2))
        self.assertFalse(captured[0][0])
        self.assertIn("incomplete", state)
        self.assertTrue(budget.exhausted_reason)

    def test_recovery_does_not_clear_a_concurrently_renewed_lease(self):
        watch = seed_watch(self.ctx)
        ex = self.ctx.store.get_execution(self.ctx.owner_id, watch.watch_id)
        ex.lease_owner = "crashed"
        ex.lease_generation = 3
        ex.lease_until = (datetime.fromisoformat(now_iso()) - timedelta(minutes=1)).isoformat()
        self.ctx.store.save_execution(ex)
        native_tx = self.ctx.store.tx
        injected = False

        @contextlib.contextmanager
        def interleaved_tx():
            nonlocal injected
            if not injected:
                injected = True
                self.ctx.store.acquire_lease(self.ctx.owner_id, watch.watch_id,
                                             "live-owner", 60, now_iso())
            with native_tx() as conn:
                yield conn

        with patch.object(self.ctx.store, "requeue_expired_claims", return_value=0), \
                patch.object(self.ctx.store, "tx", interleaved_tx):
            info = recover(self.ctx)
        current = self.ctx.store.get_execution(self.ctx.owner_id, watch.watch_id)
        self.assertEqual(current.lease_owner, "live-owner")
        self.assertEqual(current.lease_generation, 4)
        self.assertEqual(info["released_leases"], 0)

    def test_slow_source_does_not_block_another_watch(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        slow_results = []

        class MixedSource(LocalSource):
            def search(self, company_id="", **kwargs):
                if company_id == "huaxi":
                    entered.set()
                    release.wait(0.7)
                return super().search(company_id=company_id, **kwargs)

        self.ctx.source = MixedSource([doc(1, "一期项目建设正在进行。")])
        self.ctx.settings.max_round_seconds = 2
        self.ctx.settings.max_tool_seconds = 1
        slow_watch = seed_watch(self.ctx)
        fast_watch = seed_watch(self.ctx, "yuanlan-p2")

        def slow_check():
            try:
                slow_results.append(CheckService(self.ctx).run(slow_watch.watch_id, "initial"))
            finally:
                finished.set()

        thread = threading.Thread(target=slow_check)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            started = time.monotonic()
            fast = CheckService(self.ctx).run(fast_watch.watch_id, "initial")
            elapsed = time.monotonic() - started
            self.assertEqual(fast.status, "committed", fast.error)
            self.assertEqual(fast.source_status, "no_material")
            self.assertLess(elapsed, 0.35, "另一事项不能等慢来源退出才开始")
        finally:
            release.set()
            self.assertTrue(finished.wait(3))
            thread.join(3)
        self.assertEqual(slow_results[0].status, "committed", slow_results[0].error)

    def test_retrieval_loops_are_released_after_timeout(self):
        from zhiyunbox.framework import _RetrievalRunner, run_retrieval
        from zhiyunbox.checks import Budget

        finished = threading.Event()

        async def blocked(*args):
            time.sleep(0.15)
            finished.set()
            return {}

        with patch("zhiyunbox.framework._run_agent", blocked):
            run_retrieval(self.ctx, None, Budget(3, 3, 0.05, 1, 1), {}, "local")
        self.assertTrue(finished.wait(2))
        # 本轮线程完成取消/排空后必须释放登记，不能每次超时永久占一格。
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with _RetrievalRunner._lock:
                active = len(_RetrievalRunner._inflight)
            if active == 0:
                break
            time.sleep(0.01)
        self.assertEqual(active, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
