"""Final runtime review: deadlines cover assembly, tools, and late results."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource, doc
from zhiyunbox.checks import Budget, CheckService
from zhiyunbox.deadline import DeadlineExceeded, call_within_budget
from zhiyunbox.framework import _Trace, _run_agent, model_runner_stats, run_retrieval
from zhiyunbox.runtime import SchedulerService


class RuntimeFinalReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-runtime-final-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])

    def test_assembly_cannot_refund_or_restart_total_budget(self):
        watch = seed_watch(self.ctx)
        budget = Budget(4, 6, 0.02, 1, 1)
        started = budget.started
        replies = []

        class SlowAssembly:
            def __init__(self, **kwargs):
                time.sleep(0.04)

            async def reply(self, message):
                replies.append(message)

        state = {}
        with patch("zhiyunbox.framework.QwenPawAgent", SlowAssembly):
            asyncio.run(_run_agent(self.ctx, watch, budget, state, "local", None, _Trace()))
        self.assertEqual(budget.started, started, "assembly must consume the original budget")
        self.assertEqual(replies, [], "expired assembly cannot begin model/tool work")
        self.assertIn("incomplete", state)

    def test_exhausted_budget_does_not_start_a_framework_thread(self):
        budget = Budget(3, 3, 0, 1, 1)
        state = {}
        with patch("zhiyunbox.framework._RetrievalRunner.run") as runner:
            result = run_retrieval(self.ctx, None, budget, state, "expired")
        runner.assert_not_called()
        self.assertIn("incomplete", state)
        self.assertTrue(result.exhausted_reason)

    def test_actual_check_discards_late_model_tool_action(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        calls = []

        class SlowClient:
            name = "local-late-tool-client"

            def plan_tool_call(self, *args, **kwargs):
                calls.append(1)
                entered.set()
                release.wait(2)
                finished.set()
                return {"tool": "fetch_disclosures", "arguments": {"company_id": "huaxi"}}

        self.ctx.model = SlowClient()
        self.ctx.settings.max_round_seconds = 0.4
        self.ctx.settings.max_tool_seconds = 0.03
        watch = seed_watch(self.ctx)
        before = model_runner_stats()["discarded"]
        try:
            started = time.monotonic()
            run = CheckService(self.ctx).run(watch.watch_id, "initial")
            elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.3)
            self.assertEqual(run.status, "failed")
            self.assertEqual(run.source_status, "incomplete")
            self.assertEqual(run.tool_trace, [])
            release.set()
            self.assertTrue(finished.wait(2))
            deadline = time.monotonic() + 2
            while model_runner_stats()["discarded"] <= before and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreater(model_runner_stats()["discarded"], before)
            self.assertEqual(calls, [1])
            self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=watch.watch_id), [])
            self.assertEqual(self.ctx.store.list_evidence(self.ctx.owner_id, watch.watch_id), [])
            self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id), [])
            retrieval = next(t for t in self.ctx.store.list_tasks(watch.watch_id)
                             if t.kind.value == "retrieval")
            self.assertFalse(retrieval.last_success_at)
        finally:
            release.set()

    def test_drain_is_visible_and_bounded_by_started_job(self):
        watch = seed_watch(self.ctx)
        watch.schedule = "every:0.04s"
        self.ctx.store.save_watch(watch)
        service = SchedulerService(self.ctx)
        started = threading.Event()

        def wake(*args):
            started.set()
            time.sleep(0.18)
            return {"status": "coalesced"}

        beats = []
        with patch.object(service.consumer.executor, "wake", side_effect=wake), \
                patch.object(service, "_tick") as tick, \
                patch.object(service, "_write_heartbeat", side_effect=lambda _, b: beats.append(b)):
            begin = time.monotonic()
            final = service.run_until(seconds=0.09, tick_seconds=0.02, log=lambda *_: None)
            elapsed = time.monotonic() - begin
        self.assertTrue(started.is_set())
        self.assertLess(elapsed, 0.6)
        self.assertEqual(final["checks"]["attempted"], 1)
        self.assertEqual(final["checks"]["coalesced"], 1)
        self.assertEqual(final["errors"], 0)
        self.assertEqual(beats[-2]["state"], "draining")
        self.assertEqual(beats[-1]["state"], "stopped")
        self.assertGreater(final["deadline_overrun_seconds"], 0)
        self.assertTrue(final["stop_requested"])

    def test_late_io_completion_is_rejected_even_after_delayed_join(self):
        native_join = threading.Thread.join

        def delayed_join(worker, timeout=None):
            # 模拟调用方直到超时后才重新获得执行机会；线程已经晚完成。
            return native_join(worker, 0.2)

        with patch.object(threading.Thread, "join", delayed_join):
            with self.assertRaises(DeadlineExceeded):
                call_within_budget(lambda: (time.sleep(0.04), "late")[1], timeout=0.01)

    def test_build_failure_still_cleans_up_and_reports_error(self):
        service = SchedulerService(self.ctx)
        native_build = service.build
        beats = []

        def broken_build():
            native_build()
            raise RuntimeError("controlled build failure")

        with patch.object(service, "build", side_effect=broken_build), \
                patch.object(service, "_write_heartbeat", side_effect=lambda _, b: beats.append(b)):
            with self.assertRaisesRegex(RuntimeError, "controlled build failure"):
                service.run_until(seconds=0.1, log=lambda *_: None)
        from zhiyunbox.runtime import _LIVE_SCHEDULERS, _scheduler_key
        self.assertNotIn(_scheduler_key(self.ctx), _LIVE_SCHEDULERS)
        self.assertFalse(service.sched.running)
        self.assertEqual(beats[-1]["state"], "stopped")
        self.assertEqual(beats[-1]["exit_reason"], "error")

    def test_shutdown_failure_cannot_report_stopped(self):
        service = SchedulerService(self.ctx)
        native_shutdown = service._shutdown
        beats = []

        def broken_shutdown(sched):
            native_shutdown(sched)
            raise RuntimeError("controlled shutdown failure")

        with patch.object(service, "_shutdown", side_effect=broken_shutdown), \
                patch.object(service, "_write_heartbeat", side_effect=lambda _, b: beats.append(b)):
            with self.assertRaisesRegex(RuntimeError, "controlled shutdown failure"):
                service.run_until(seconds=0, log=lambda *_: None)
        self.assertEqual(beats[-1]["state"], "shutdown_failed")
        self.assertIn("controlled shutdown failure", beats[-1]["shutdown_error"])
        self.assertFalse(any(b["state"] == "stopped" for b in beats))

    def test_real_scheduler_drains_slow_check_with_its_budget(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class SlowSource(LocalSource):
            def search(self, *args, **kwargs):
                entered.set()
                try:
                    release.wait(2)
                    return super().search(*args, **kwargs)
                finally:
                    finished.set()

        self.ctx.source = SlowSource([])
        self.ctx.settings.max_round_seconds = 0.12
        self.ctx.settings.max_tool_seconds = 1
        watch = seed_watch(self.ctx)
        watch.schedule = "every:0.04s"
        self.ctx.store.save_watch(watch)
        service = SchedulerService(self.ctx)
        try:
            with patch.object(service, "_tick"):
                start = time.monotonic()
                final = service.run_until(seconds=0.09, tick_seconds=0.02, log=lambda *_: None)
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - start, 0.6)
            self.assertEqual(final["state"], "stopped")
            self.assertEqual(final["checks"]["incomplete"], 1)
            self.assertEqual(final["checks"]["attempted"], 1)
            self.assertEqual(final["errors"], 1)
            self.assertGreater(final["deadline_overrun_seconds"], 0)
            self.assertEqual(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=watch.watch_id), [])
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_concurrent_results_preserve_complete_accounting(self):
        service = SchedulerService(self.ctx)
        statuses = [{"status": "committed"}, {"status": "failed", "source_status": "incomplete"},
                    {"status": "coalesced"}, {"status": "stale"}]

        def record():
            for _ in range(100):
                for result in statuses:
                    service._record_check("local", result)

        workers = [threading.Thread(target=record) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(service.stats["checks"]["attempted"], 1600)
        for key in ("committed", "incomplete", "coalesced", "stale"):
            self.assertEqual(service.stats["checks"][key], 400)
        self.assertEqual(service._error_count(), 400)

    def test_successful_loop_releases_capacity_before_immediate_next_loop(self):
        from zhiyunbox.framework import _LoopRunner, _RetrievalRunner
        native_close = _LoopRunner.close

        def delayed_close(runner):
            runner.loop.call_soon_threadsafe(lambda: time.sleep(0.03))
            native_close(runner)

        async def completed():
            return "completed"

        with patch.object(_LoopRunner, "close", delayed_close):
            self.assertEqual(_RetrievalRunner.run(completed(), timeout=0.3, cap=1,
                                                 on_timeout=lambda: None), "completed")
        with _RetrievalRunner._lock:
            self.assertEqual(len(_RetrievalRunner._inflight), 0)
        self.assertEqual(_RetrievalRunner.run(completed(), timeout=0.3, cap=1,
                                             on_timeout=lambda: None), "completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
