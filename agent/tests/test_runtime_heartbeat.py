"""A slow outbox check must not block the runtime heartbeat or stop signal."""
from __future__ import annotations

import json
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
from zhiyunbox.runtime import SchedulerService


class RuntimeHeartbeatReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-runtime-heartbeat-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)

    def test_slow_tick_keeps_first_and_periodic_heartbeats_live(self):
        service = SchedulerService(self.ctx)
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        beat_file = Path(self.tmp.name) / "heartbeat.json"
        stop_file = Path(self.tmp.name) / "stop"
        outcome = []
        beats = []
        native_write = service._write_heartbeat

        def slow_tick():
            if service._stop_requested():
                return
            entered.set()
            release.wait(2)
            finished.set()

        def capture(path, payload):
            beats.append((time.monotonic(), dict(payload)))
            native_write(path, payload)

        def run():
            outcome.append(service.run_until(seconds=1, tick_seconds=0.05,
                heartbeat_every=0.05, heartbeat_file=str(beat_file), stop_file=str(stop_file),
                log=lambda *_: None))

        with patch.object(service, "_tick", side_effect=slow_tick) as tick, \
                patch.object(service, "_write_heartbeat", side_effect=capture):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(beat_file.exists(), "首个慢 tick 尚未返回时也必须已有心跳文件")
                initial = json.loads(beat_file.read_text(encoding="utf-8"))
                time.sleep(0.16)
                current = json.loads(beat_file.read_text(encoding="utf-8"))
                self.assertGreater(current["uptime_seconds"], initial["uptime_seconds"],
                                   "慢 tick 期间仍应定期刷新心跳")
                self.assertEqual(current["state"], "running")
                self.assertFalse(finished.is_set())
                stop_file.touch()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and not any(b[1]["state"] == "draining" for b in beats):
                    time.sleep(0.01)
                self.assertTrue(any(b[1]["state"] == "draining" for b in beats),
                                "慢 tick 不应阻止主循环识别停止文件")
                self.assertTrue(worker.is_alive(), "已开始的工作尚未结束，不能假报 stopped")
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertTrue(finished.is_set())
            self.assertEqual(tick.call_count, 1, "复用单实例 outbox job，不堆积慢 tick")
        self.assertEqual(outcome[0]["state"], "stopped")
        self.assertEqual(outcome[0]["exit_reason"], "stop_file")

    def test_real_outbox_check_runs_in_scheduler_and_drains_before_close(self):
        watch = seed_watch(self.ctx)
        service = SchedulerService(self.ctx)
        entered = threading.Event()
        finished = threading.Event()
        caller = threading.current_thread()
        executing = []

        def wake(*args, **kwargs):
            executing.append(threading.current_thread())
            entered.set()
            time.sleep(0.16)
            finished.set()
            return {"status": "committed", "source_status": "no_material"}

        with patch.object(service.consumer.executor, "wake", side_effect=wake) as mocked:
            result = service.run_until(seconds=0.11, tick_seconds=0.05,
                                       heartbeat_every=0.03, log=lambda *_: None)
        self.assertTrue(entered.is_set())
        self.assertTrue(finished.is_set())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(mocked.call_args.kwargs["request_event_id"],
                         self.ctx.store.find_initial_request(self.ctx.owner_id, watch.watch_id, 1).event_id)
        self.assertTrue(all(thread is not caller for thread in executing))
        self.assertEqual(result["checks"]["committed"], 1)
        self.assertEqual(result["checks"]["no_material"], 1)
        self.assertEqual(result["errors"], 0)
        self.assertGreater(result["deadline_overrun_seconds"], 0)
        self.assertFalse(any(e.status == "processing" for e in self.ctx.store.list_outbox(self.ctx.owner_id)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
