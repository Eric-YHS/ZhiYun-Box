"""Cancelled ancestors in legacy/fault queues; active independent work remains legal."""
import threading
import unittest
from datetime import timedelta
from unittest.mock import patch

import test_body_continuation as body
from zhiyunbox.checks import CheckService
from zhiyunbox.runtime import OutboxConsumer, WatchExecutor


Clock, TimedExtractor = body.Clock, body.TimedExtractor


class CancelledRequest(unittest.TestCase):
    # Reuse four fixture methods without inheriting or re-discovering its tests.
    setUp = body.NormalServe.setUp
    tearDown = body.NormalServe.tearDown
    start = body.NormalServe.start
    task = body.NormalServe.task
    def cancel_root(self):
        root = self.ctx.store.get_outbox_event(self.root.event_id)
        root.status = "cancelled"
        self.ctx.store.enqueue(root)

    def child(self, run):
        return self.ctx.store.get_outbox_event(f"out-incomplete-{self.wid}-{run.run_id}")

    def test_cancelled_root_rejects_pending_child_but_keeps_independent_due(self):
        first = self.start()
        child = self.child(first)
        self.cancel_root()  # explicit legacy/fault state, not normal stop
        Clock.current += timedelta(seconds=30)
        self.scheduler._tick()
        runs = self.ctx.store.list_runs(self.wid)
        self.assertEqual(self.source.search_calls, 2, "Only independent due work may execute")
        self.assertEqual(len(runs), 2)
        self.assertNotEqual(runs[0].request_event_id, child.event_id)
        self.assertFalse(runs[0].origin_request_event_id)
        self.assertEqual(self.ctx.store.get_outbox_event(child.event_id).status, "done")
        self.assertEqual(self.ctx.store.get_watch(self.wid).status.value, "active")
        descendants = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                       if e.payload.get("origin_request_event_id") == self.root.event_id]
        self.assertEqual([e.event_id for e in descendants], [child.event_id])

    def test_direct_check_service_rejects_cancelled_ancestor_before_lease_or_source(self):
        first = self.start()
        generation = self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation
        self.cancel_root()
        with self.assertRaisesRegex(ValueError, "根请求已取消"):
            CheckService(self.ctx).run(self.wid, "scheduled_review", request_event_id=self.child(first).event_id)
        self.assertEqual(self.source.search_calls, 1)
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation, generation)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)

    def test_root_cancelled_after_claim_before_check_is_acked_without_execution(self):
        first = self.start()
        child = self.child(first)
        # Finish the synchronous root via normal consumer handoff before racing its child.
        self.scheduler._tick()
        Clock.current += timedelta(seconds=30)
        original = WatchExecutor.wake
        def cancel_before_execute(executor, *args, **kwargs):
            self.cancel_root()
            return original(executor, *args, **kwargs)
        with patch.object(WatchExecutor, "wake", new=cancel_before_execute):
            result = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get("result") == "cancelled_request" for r in result))
        self.assertEqual(self.source.search_calls, 1)
        self.assertEqual(self.ctx.store.get_outbox_event(child.event_id).status, "done")

    def test_late_extraction_after_root_cancel_cannot_persist_or_enqueue_descendant(self):
        first = self.start()
        child = self.child(first)
        entered, released = threading.Event(), threading.Event()
        extractor = TimedExtractor(self.ctx.registry)
        class Blocked:
            def extract(self, *args, **kwargs):
                result = extractor.extract(*args, **kwargs)
                entered.set()
                if not released.wait(5):
                    raise RuntimeError("Controlled extractor barrier expired")
                return result
        self.ctx.extractor = Blocked()
        results, errors = [], []
        def execute():
            try:
                results.append(CheckService(self.ctx).run(self.wid, "scheduled_review", request_event_id=child.event_id))
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=execute, daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.cancel_root()
        finally:
            released.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors)
        self.assertEqual(results[0].status, "stale")
        self.assertIn("根请求已取消", results[0].stale_reason)
        self.assertEqual(self.task().coverage["document_states"]["long-doc"]["checkpoint"]["offset"], 100)
        self.assertFalse(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid))
        descendants = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                       if e.payload.get("origin_request_event_id") == self.root.event_id]
        self.assertEqual([e.event_id for e in descendants], [child.event_id])

