"""集成验证：真实 APScheduler + 真实时间的短周期常驻运行。

不是模拟时钟、也不是"几秒钟的假跨天"：这里启动真的 BackgroundScheduler，
按 `every:0.4s` 的真实 IntervalTrigger 触发查证，验证：
1. 定时触发真的执行查证；
2. 没有新材料时不重复提醒；
3. 运行中新建的关注加入调度并被触发；
4. 改条件后新任务用新版本执行；
5. 失败后到期重试在常驻循环里真的执行；
6. 停止后不再检查、不再投递；
7. 进程退出后重启对账能恢复未完成事项与领取状态。

心跳文件记录 PID、开始/结束时间、时区、任务、触发与退出原因。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch  # noqa: E402
from test_coverage_and_authorization import LocalSource, doc  # noqa: E402

from zhiyunbox.checks import CheckService  # noqa: E402
from zhiyunbox.models import OutboxEvent, now_iso  # noqa: E402
from zhiyunbox.runtime import SchedulerService, recover  # noqa: E402
from zhiyunbox.services import ChangeService, WatchService  # noqa: E402


class RuntimeBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp)
        self.addCleanup(self.ctx.close)
        self.ctx.source = LocalSource([doc(1, "一期项目已于2026年6月30日正式投产。")])
        self.heartbeat = str(Path(self.tmp) / "heartbeat.json")

    def schedule(self, watch_id: str, every: str = "every:0.4s") -> None:
        w = self.ctx.store.get_watch(watch_id)
        w.schedule = every
        self.ctx.store.save_watch(w)

    def run_bounded(self, seconds: float = 2.5, **kw):
        service = SchedulerService(self.ctx)
        return service, service.run_until(
            seconds=seconds, heartbeat_file=self.heartbeat, tick_seconds=0.1,
            heartbeat_every=0.5, log=lambda *_: None, **kw)

    def runs(self, watch_id: str) -> list:
        return self.ctx.store.list_runs(watch_id)


class TestRealScheduler(RuntimeBase):
    def test_triggered_checks_do_not_duplicate_notifications(self):
        w = seed_watch(self.ctx)
        self.schedule(w.watch_id)
        service, beat = self.run_bounded(seconds=2.5)

        self.assertEqual(beat["state"], "stopped")
        self.assertEqual(beat["exit_reason"], "deadline")
        self.assertEqual(beat["pid"], os.getpid())
        self.assertEqual(beat["timezone"], self.ctx.settings.timezone)
        self.assertGreaterEqual(beat["uptime_seconds"], 2.0)
        started = datetime.fromisoformat(beat["started_at"])
        ended = datetime.fromisoformat(beat["ended_at"])
        self.assertGreaterEqual((ended - started).total_seconds(), 2.0)
        self.assertTrue(any(j["id"] == f"watch:{w.watch_id}" for j in beat["jobs"]))

        self.assertGreaterEqual(len(beat["triggers"]), 2,
                                "真实调度必须多次触发，而不是只跑了一次")
        runs = self.runs(w.watch_id)
        scheduled = [r for r in runs if r.trigger_reason.value == "scheduled_review"]
        self.assertGreaterEqual(len(scheduled), 2, "定时触发必须真的执行多次查证")
        notifications = self.ctx.store.list_notifications(self.ctx.owner_id)
        self.assertEqual(len(notifications), 1,
                         f"没有新材料不得重复提醒：{[(n.title, n.created_at) for n in notifications]}")

    def test_new_watch_joins_running_scheduler(self):
        w1 = seed_watch(self.ctx)
        self.schedule(w1.watch_id)
        service = SchedulerService(self.ctx)
        result: dict = {}

        def run() -> None:
            result.update(service.run_until(
                seconds=3.0, heartbeat_file=self.heartbeat, tick_seconds=0.1,
                heartbeat_every=0.5, log=lambda *_: None))

        thread = threading.Thread(target=run, name="serve-test")
        thread.start()
        try:
            time.sleep(0.8)
            w2 = seed_watch(self.ctx, "yuanlan-p2")
            self.schedule(w2.watch_id)
            time.sleep(1.6)
        finally:
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "有界运行必须自己停下")
        self.assertIn(f"watch:{w2.watch_id}", [j["id"] for j in result["jobs"]],
                      "运行中新建的关注必须加入调度")
        self.assertTrue(any(t["watch_id"] == w2.watch_id for t in result["triggers"]),
                        "新加入的关注必须真的被触发")
        self.assertTrue(self.runs(w2.watch_id), "新关注必须完成过查证")

    def test_change_takes_new_version_and_stop_halts_checks(self):
        w = seed_watch(self.ctx)
        self.schedule(w.watch_id)
        self.run_bounded(seconds=1.6)

        service = ChangeService(self.ctx)
        change = service.propose(w.watch_id, {"condition": "income_evidence"},
                                 {"condition": "explicit"})
        change_set, w_after = service.apply(
            change.change_id, confirmation_token=change.confirmation_token)
        self.assertEqual(change_set.status, "applied")
        self.assertGreater(w_after.version, w.version)

        self.run_bounded(seconds=1.6)
        later = [r for r in self.runs(w.watch_id) if r.rule_version == w_after.version]
        self.assertTrue(later, "改条件后必须用新版本重新执行")
        self.assertTrue(all(r.rule_version == w_after.version for r in later))

        # 停止后不得再有新检查，也不得投递
        WatchService(self.ctx).stop(w.watch_id)
        before = {r.run_id for r in self.runs(w.watch_id)}
        notifications_before = len(self.ctx.store.list_notifications(self.ctx.owner_id))
        self.run_bounded(seconds=1.4)
        after = {r.run_id for r in self.runs(w.watch_id)}
        self.assertEqual(before, after, "停止后不得继续检查")
        self.assertEqual(notifications_before,
                         len(self.ctx.store.list_notifications(self.ctx.owner_id)),
                         "停止后不得继续投递")

    def test_due_retry_executes_inside_real_loop(self):
        w = seed_watch(self.ctx)

        class Broken:
            source_id = "broken-source"

            def search(self, **kw):
                from zhiyunbox.sources import SourceUnavailable

                raise SourceUnavailable("模拟来源故障")

            def get(self, doc_id):
                from zhiyunbox.sources import SourceUnavailable

                raise SourceUnavailable("模拟来源故障")

        good = self.ctx.source
        self.ctx.source = Broken()
        failed = CheckService(self.ctx).run(w.watch_id, "scheduled_review")
        self.assertEqual(failed.status, "failed")
        self.ctx.source = good

        task = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                    if t.kind.value == "retrieval")
        task.next_run_at = (datetime.fromisoformat(now_iso()) - timedelta(seconds=1)
                            ).isoformat(timespec="seconds")
        self.ctx.store.save_task(task)

        before = {r.run_id for r in self.runs(w.watch_id)}
        self.run_bounded(seconds=2.0)
        new_runs = [r for r in self.runs(w.watch_id) if r.run_id not in before]
        self.assertTrue(new_runs, "到期重试必须在常驻循环里真的执行")
        self.assertTrue(any(r.status in ("committed", "no_material") for r in new_runs),
                        [(r.status, r.error[:60]) for r in new_runs])

    def test_restart_recovery_restores_pending_work(self):
        w = seed_watch(self.ctx)
        # 模拟"上次进程崩溃"：事件已被领取、租约已过期；任务待重试
        event = OutboxEvent(
            event_id="out-crash-1", owner_id=self.ctx.owner_id, watch_id=w.watch_id,
            aggregate_type="watch", aggregate_id=w.watch_id, version=w.version,
            kind="check.requested",
            payload={"watch_id": w.watch_id, "reason": "scheduled_review"})
        self.ctx.store.enqueue_once(event)
        claimed = self.ctx.store.claim_outbox(limit=5, now=now_iso(),
                                              claim_owner="crashed", lease_seconds=0.2,
                                              owner_id=self.ctx.owner_id)
        self.assertTrue(claimed, "需要先制造一条在途领取")
        time.sleep(0.4)
        task = next(t for t in self.ctx.store.list_tasks(w.watch_id)
                    if t.kind.value == "retrieval")
        task.next_run_at = (datetime.fromisoformat(now_iso()) - timedelta(seconds=1)
                            ).isoformat(timespec="seconds")
        self.ctx.store.save_task(task)

        info = recover(self.ctx)
        self.assertGreaterEqual(info["requeued_outbox_events"], 1,
                                f"过期领取必须回收：{info}")
        self.assertGreaterEqual(info["requeued_checks"], 1)
        pending = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.status in ("pending", "processing")]
        self.assertTrue(pending, "恢复后必须有可再次领取的事件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
