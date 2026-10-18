"""正文预算续读：真实业务组件，受控原文/抽取时钟，无网络或模型API。"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_extraction_coverage import registry, doc
from test_initial_request import CountingSource
from test_business_rules import CREATE_A, fresh_ctx
from zhiyunbox.extraction import CHECKPOINT_VERSION, ExtractionService
from zhiyunbox.config import Settings
from zhiyunbox.checks import CheckService
from zhiyunbox.llm import ModelError, OpenAICompatClient
from zhiyunbox.models import Document, WatchStatus
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.react import body_read_progress
from zhiyunbox.runtime import SchedulerService, recover
from zhiyunbox import framework


class Clock:
    current = datetime(2026, 10, 18, 9, tzinfo=timezone(timedelta(hours=8)))


class ControlledDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return Clock.current.astimezone(tz) if tz else Clock.current.replace(tzinfo=None)


class TimedModel(OpenAICompatClient):
    name, model = "controlled", "body-v1"
    settings = SimpleNamespace(request_timeout=1000)

    def __init__(self, mode="budget", limit=1):
        self.mode, self.limit, self.elapsed, self.calls = mode, limit, 0., 0

    def complete_json(self, system, user, *, max_tokens, timeout):
        self.calls += 1
        if self.mode == "no_progress":
            self.elapsed += self.limit
        elif self.calls == 2 and self.mode in ("request_timeout", "model_error", "response_truncated"):
            self.elapsed += self.limit * .05
            raise ModelError("controlled failure", category=self.mode)
        else:
            self.elapsed += self.limit * .6
        if self.calls == 2 and self.mode == "deadline_timeout":
            raise ModelError("controlled timeout", category="request_timeout")
        return {"facts": []}


class TimedExtractor:
    def __init__(self, reg, mode="budget"):
        self.reg, self.mode, self.calls = reg, mode, 0

    def extract(self, document, project_id="", *, timeout=None, checkpoint=None):
        self.calls += 1
        model = TimedModel(self.mode, timeout)
        extractor = ExtractionService(model, self.reg, chunk_chars=100, overlap=0, min_chunk_chars=50)
        with patch("zhiyunbox.extraction.time", SimpleNamespace(monotonic=lambda: model.elapsed)):
            return extractor.extract(document, project_id, timeout=timeout, checkpoint=checkpoint)


class StructuredStop(unittest.TestCase):
    def extract(self, mode="budget", checkpoint=None, request_limit=1000):
        model = TimedModel(mode)
        model.settings = SimpleNamespace(request_timeout=request_limit)
        service = ExtractionService(model, registry(), chunk_chars=100, overlap=0, min_chunk_chars=50)
        document = doc("原文" * 400)
        with patch("zhiyunbox.extraction.time", SimpleNamespace(monotonic=lambda: model.elapsed)):
            result = service.extract(document, "p1", timeout=1, checkpoint=checkpoint)
        return document, result

    def test_explicit_budget_preserves_candidates_and_proves_new_prefix(self):
        document, result = self.extract()
        self.assertEqual(result.coverage["stop_reason"], "document_budget")
        self.assertFalse(result.coverage["complete"])
        self.assertEqual(result.coverage["next_offset"], 100)
        self.assertEqual(result.checkpoint["version"], CHECKPOINT_VERSION)
        proof = body_read_progress(document, "p1", {}, result.coverage, result.checkpoint)
        self.assertEqual((proof["from_offset"], proof["next_offset"]), (0, 100))
        _, resumed = self.extract(checkpoint=result.checkpoint)
        proof = body_read_progress(document, "p1", {"status": "extract_partial", "checkpoint": result.checkpoint},
                                   resumed.coverage, resumed.checkpoint)
        self.assertEqual((proof["from_offset"], proof["next_offset"]), (100, 200))

    def test_timeout_requires_deadline_dominance_and_actual_expiry(self):
        for mode, request_limit, expected in (("request_timeout", 1000, "request_timeout"),
                ("deadline_timeout", 1000, "document_budget"),
                ("deadline_timeout", .1, "request_timeout")):
            with self.subTest(mode=mode, request_limit=request_limit):
                _, result = self.extract(mode, request_limit=request_limit)
                self.assertEqual(result.coverage["stop_reason"], expected)
                self.assertEqual(result.coverage["next_offset"], 100)
        _, result = self.extract("deadline_timeout")
        self.assertTrue(result.coverage["stop_timing"]["deadline_limited"])
        self.assertTrue(result.coverage["stop_timing"]["deadline_reached"])
        self.assertGreater(result.coverage["stop_timing"]["remaining_before_call"], 0)

    def test_truncation_then_budget_is_not_normal_continuation(self):
        _, result = self.extract("response_truncated")
        self.assertEqual(result.coverage["stop_reason"], "response_truncated")

    def test_real_client_http_timeout_receives_remaining_deadline(self):
        elapsed, calls = [0.], []
        model = OpenAICompatClient(Settings(model_base_url="http://synthetic.invalid", model_name="fixture",
                                           model_api_key="synthetic-only", request_timeout=60))
        def post(url, **kwargs):
            calls.append(kwargs["timeout"])
            elapsed[0] += .6
            if len(calls) == 2:
                raise httpx.ReadTimeout("synthetic timeout")
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"facts": []})}}]}, request=httpx.Request("POST", url))
        with patch("zhiyunbox.llm.httpx.post", side_effect=post), patch(
                "zhiyunbox.extraction.time", SimpleNamespace(monotonic=lambda: elapsed[0])):
            result = ExtractionService(model, registry(), chunk_chars=100, overlap=0).extract(doc("原文" * 400), "p1", timeout=1)
        self.assertAlmostEqual(calls[0], .9)
        self.assertAlmostEqual(calls[1], .3)
        self.assertEqual(result.coverage["stop_reason"], "document_budget")
        self.assertEqual(result.coverage["next_offset"], 100)

    def test_reset_missing_model_and_noncontinuous_spans_are_not_progress(self):
        document, result = self.extract()
        for field, value in (("version", -1), ("doc_hash", "other"), ("model", "other")):
            checkpoint = copy.deepcopy(result.checkpoint)
            checkpoint[field] = value
            _, reset = self.extract(checkpoint=checkpoint)
            self.assertFalse(reset.coverage["resume_valid"])
            self.assertIsNone(body_read_progress(document, "p1", {"status": "extract_partial", "checkpoint": checkpoint},
                                                 reset.coverage, reset.checkpoint))
        broken = copy.deepcopy(result.coverage)
        broken["spans"] = [[1, 100]]
        self.assertIsNone(body_read_progress(document, "p1", {}, broken, result.checkpoint))


class NormalServe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        Clock.current = datetime(2026, 10, 18, 9, tzinfo=timezone(timedelta(hours=8)))
        self.clock_patch = patch("zhiyunbox.models.datetime", ControlledDateTime)
        self.clock_patch.start()
        self.ctx = fresh_ctx(self.tmp.name, framework_mode="builtin", model_profile="", max_react_rounds=8)
        self.source = CountingSource()
        self.ctx.source = self.source
        self.source.docs["long-doc"] = Document(doc_id="long-doc", company_id="huaxi", project_id="huaxi-p1",
            source_id=self.source.source_id, published_at="2026-07-01", content="项目原文" * 200)

    def tearDown(self):
        self.ctx.close()
        self.clock_patch.stop()
        self.tmp.cleanup()

    def start(self, mode="budget"):
        self.ctx.extractor = TimedExtractor(self.ctx.registry, mode)
        self.wid = Orchestrator(self.ctx).handle(CREATE_A).data["watch_id"]
        self.root = self.ctx.store.find_initial_request(self.ctx.owner_id, self.wid, 1)
        self.scheduler = SchedulerService(self.ctx)
        return self.ctx.store.list_runs(self.wid)[0]

    def task(self):
        return next(t for t in self.ctx.store.list_tasks(self.wid) if t.kind.value == "retrieval")

    def test_normal_ticks_automatically_finish_same_root_without_extra_planning(self):
        first = self.start()
        self.assertEqual(first.runtime["body_continuation"]["cooldown_seconds"], 30)
        self.assertFalse(self.task().last_success_at)
        self.assertFalse(self.task().source_cursors_by_provider)
        self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid))
        self.scheduler._tick()  # root defers to its already durable 30-second writer
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        rows = []
        for index in range(1, 8):
            Clock.current += timedelta(seconds=30)
            self.scheduler._tick()
            runs = self.ctx.store.list_runs(self.wid)
            self.assertEqual(len(runs), index + 1)
            run = runs[0]
            rows.append(run)
            self.assertEqual(run.origin_request_event_id, self.root.event_id)
            if index < 7:
                self.assertEqual(run.source_status, "incomplete")
                self.assertFalse(self.task().last_success_at)
                self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid))
        self.assertEqual(rows[-1].status, "committed")
        self.assertEqual(self.source.search_calls, 8)
        self.assertEqual(self.ctx.extractor.calls, 8)
        self.assertEqual(len(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid)), 1)
        self.assertTrue(self.task().last_success_at)
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))
        self.assertEqual(self.scheduler.stats["scheduler_errors"], 0)
        for run in rows[:-1]:
            self.assertEqual(self.ctx.store.get_outbox_event(run.request_event_id).status, "done")

    def assert_regular_retry(self, mode):
        run = self.start(mode)
        self.assertFalse(run.runtime.get("body_continuation"))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at) - Clock.current).total_seconds(), 300)
        Clock.current += timedelta(seconds=30)
        self.scheduler._tick()
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)

    def test_request_timeout_keeps_five_minutes(self):
        self.assert_regular_retry("request_timeout")

    def test_model_failure_keeps_five_minutes(self):
        self.assert_regular_retry("model_error")

    def test_truncation_keeps_five_minutes(self):
        self.assert_regular_retry("response_truncated")

    def test_no_progress_keeps_five_minutes(self):
        self.assert_regular_retry("no_progress")

    def test_later_source_failure_does_not_reuse_old_progress(self):
        self.start()
        self.source.fail = True
        Clock.current += timedelta(seconds=30)
        self.scheduler._tick()
        run = self.ctx.store.list_runs(self.wid)[0]
        self.assertEqual(run.source_status, "failed")
        self.assertFalse(run.runtime.get("body_continuation"))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at) - Clock.current).total_seconds(), 300)
        self.assertEqual(self.task().consecutive_failures, 1)

    def test_persisting_progress_failure_remains_error_not_continuation(self):
        self.start()
        Clock.current += timedelta(seconds=30)
        save_task = self.ctx.store.save_task
        calls = [0]
        def fail_once(task):
            calls[0] += 1
            if calls[0] == 1:
                raise PermissionError("synthetic persistence failure")
            return save_task(task)
        with patch.object(self.ctx.store, "save_task", side_effect=fail_once):
            self.scheduler._tick()
        run = self.ctx.store.list_runs(self.wid)[0]
        self.assertEqual((run.status, run.source_status), ("failed", "error"))
        self.assertFalse(run.runtime.get("body_continuation"))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at) - Clock.current).total_seconds(), 300)

    def test_cancelled_writer_cannot_be_used_to_ack_root(self):
        run = self.start()
        self.ctx.store.cancel_outbox_by_watch(self.wid, kinds=["check.requested"])
        self.assertFalse(self.scheduler.consumer._body_successor(self.root, {"run_id": run.run_id}))
        Clock.current += timedelta(seconds=30)
        # Stop prevents conservative generic recovery as well as continuation revival.
        watch = self.ctx.store.get_watch(self.wid)
        watch.status = WatchStatus.STOPPED
        self.ctx.store.save_watch(watch)
        self.scheduler._tick()
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)

    def test_independent_source_update_does_not_inherit_request_root_or_short_cooldown(self):
        first = self.start()
        independent = CheckService(self.ctx).run(self.wid, "source_update")
        self.assertFalse(independent.request_event_id)
        self.assertFalse(independent.origin_request_event_id)
        self.assertFalse(independent.runtime.get("body_continuation"))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at) - Clock.current).total_seconds(), 300)
        original = self.ctx.store.get_outbox_event(f"out-incomplete-{self.wid}-{first.run_id}")
        self.assertEqual(original.payload["origin_request_event_id"], self.root.event_id)
        self.assertEqual(original.status, "pending")

    def assert_framework_finalization_failure(self, exc):
        self.ctx.settings.framework_mode = "qwenpaw"
        self.ctx.settings.framework_model = "offline"
        original = framework._run_agent
        async def failing_after_progress(*args, **kwargs):
            await original(*args, **kwargs)
            raise exc
        with patch("zhiyunbox.framework._run_agent", new=failing_after_progress):
            run = self.start()
        self.assertTrue(run.runtime.get("error"))
        self.assertFalse(run.runtime.get("body_continuation"))
        self.assertEqual(self.task().coverage["document_states"]["long-doc"]["checkpoint"]["offset"], 100)
        self.assertFalse(self.task().last_success_at)
        self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at)-Clock.current).total_seconds(), 300)
        Clock.current += timedelta(seconds=30)
        self.scheduler._tick()
        self.assertEqual(self.source.search_calls, 1)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        Clock.current += timedelta(seconds=270)
        self.scheduler._tick()
        self.assertEqual(self.source.search_calls, 2)
        self.assertEqual(self.task().coverage["document_states"]["long-doc"]["checkpoint"]["offset"], 200)

    def test_framework_failure_after_saved_progress_keeps_original_retry(self):
        self.assert_framework_finalization_failure(RuntimeError("controlled finalization fault"))

    def test_model_failure_after_saved_progress_keeps_original_retry(self):
        self.assert_framework_finalization_failure(ModelError("controlled model fault", category="request_timeout"))

    def test_qwenpaw_normal_partial_still_uses_short_continuation(self):
        self.ctx.settings.framework_mode = "qwenpaw"
        self.ctx.settings.framework_model = "offline"
        run = self.start()
        self.assertFalse(run.runtime.get("error"))
        self.assertTrue(run.runtime["body_continuation"])
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at)-Clock.current).total_seconds(), 30)
        Clock.current += timedelta(seconds=30)
        self.scheduler._tick()
        self.assertEqual(self.source.search_calls, 2)

    def test_recorded_planning_failure_vetoes_otherwise_valid_budget_progress(self):
        # Keep the normal real extraction and admission paths; inject only an
        # actual diagnostic from the builtin planner's failure recording method.
        from zhiyunbox.react import ToolLoop
        original_record = CheckService._record_run
        def with_failure(service, run, state, trace):
            loop = SimpleNamespace(state=state, ctx=self.ctx)
            ToolLoop._planning_failure(loop, ModelError("controlled planner failure"))
            return original_record(service, run, state, trace)
        with patch.object(CheckService, "_record_run", new=with_failure):
            run = self.start()
        self.assertFalse(run.runtime.get("body_continuation"))
        self.assertEqual((datetime.fromisoformat(self.task().next_run_at)-Clock.current).total_seconds(), 300)

    def test_missing_continuation_writer_recovers_once_with_original_deadline(self):
        run = self.start()
        writer_id = f"out-incomplete-{self.wid}-{run.run_id}"
        original = self.ctx.store.get_outbox_event(writer_id)
        self.ctx.store.conn.execute("DELETE FROM outbox WHERE event_id=?", (writer_id,))
        Clock.current += timedelta(seconds=30)
        recover(self.ctx)
        recover(self.ctx)
        restored = self.ctx.store.get_outbox_event(writer_id)
        self.assertEqual(restored.available_at, original.available_at)
        self.assertEqual(restored.payload, original.payload)
        self.scheduler._tick()
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)


if __name__ == "__main__":
    unittest.main()
