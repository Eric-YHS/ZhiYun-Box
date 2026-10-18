"""Background causal requests respect backoff; explicit manual checks stay available."""
from datetime import datetime, timedelta, timezone
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_business_rules import fresh_ctx, seed_watch
from zhiyunbox.checks import CheckService
from zhiyunbox.models import OutboxEvent
from zhiyunbox.runtime import OutboxConsumer
from zhiyunbox.services import ChangeService, WatchService


class Clock:
    current = datetime(2026, 10, 18, 8, tzinfo=timezone(timedelta(hours=8)))


class ControlledDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return Clock.current.astimezone(tz) if tz else Clock.current.replace(tzinfo=None)


class Source:
    source_id = "backoff-controlled-source"

    def __init__(self):
        self.calls = 0
        self.fail = True

    def search(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("controlled source unavailable")
        return []


class Planner:
    name = "backoff-no-api-planner"

    def __init__(self):
        self.calls = 0
        self.incomplete = False

    def plan_tool_call(self, system, user, schemas, **kwargs):
        self.calls += 1
        if self.incomplete or "fetch_error" in user:
            return {"stop": "controlled stop"}
        company = "yuanlan" if '"company_id": "yuanlan"' in user else "huaxi"
        return {"tool": "fetch_disclosures", "arguments": {"company_id": company}}


class OutboxBackoff(unittest.TestCase):
    def setUp(self):
        Clock.current = datetime(2026, 10, 18, 8, tzinfo=timezone(timedelta(hours=8)))
        self.patch = patch("zhiyunbox.models.datetime", ControlledDateTime)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-backoff-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="builtin", max_react_rounds=4,
                             max_round_seconds=5, max_tool_seconds=1)
        self.addCleanup(self.ctx.close)
        self.ctx.source = self.source = Source()
        self.ctx.model = self.planner = Planner()
        self.watch = seed_watch(self.ctx)
        self.root = self.ctx.store.find_initial_request(self.ctx.owner_id, self.watch.watch_id, 1)
        self.checks = CheckService(self.ctx)
        self.consumer = OutboxConsumer(self.ctx, claim_owner="background")

    def retrieval(self):
        return next(task for task in self.ctx.store.list_tasks(self.watch.watch_id)
                    if task.kind.value == "retrieval")

    def manual(self):
        return self.checks.run(self.watch.watch_id, "initial", request_event_id=self.root.event_id)

    def event(self, name, reason="initial", version=1):
        event = OutboxEvent(event_id=name, owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                            aggregate_type="watch", aggregate_id=self.watch.watch_id, version=version,
                            kind="check.requested", payload={"watch_id": self.watch.watch_id, "reason": reason})
        self.ctx.store.enqueue(event)
        return event

    def test_failed_initial_is_deferred_without_run_attempt_generation_or_watermark(self):
        run = self.manual()
        task = self.retrieval()
        generation = self.ctx.store.get_execution(self.ctx.owner_id, self.watch.watch_id).lease_generation
        counts = self.source.calls, self.planner.calls
        results = self.consumer.process()
        deferred = next(result for result in results if result.get("deferred"))
        self.assertEqual(deferred["cause_run_id"], run.run_id)
        self.assertEqual(deferred["deferred_until"], task.next_run_at)
        self.assertEqual((self.source.calls, self.planner.calls), counts)
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 1)
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id, self.watch.watch_id).lease_generation, generation)
        root = self.ctx.store.get_outbox_event(self.root.event_id)
        self.assertEqual((root.status, root.attempts, root.available_at, root.claim_owner),
                         ("pending", 0, task.next_run_at, ""))
        self.assertEqual(self.retrieval().model_dump(), task.model_dump())
        self.assertFalse(task.last_success_at)
        self.assertEqual(task.source_cursors_by_provider, {})

    def test_incomplete_initial_does_not_repeat_model(self):
        self.planner.incomplete = True
        run = self.manual()
        self.assertEqual(run.source_status, "incomplete")
        self.consumer.process()
        self.assertEqual((self.source.calls, self.planner.calls), (0, 1))
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 1)

    def test_due_initial_and_retry_execute_once_then_reuse_without_duplicate_run(self):
        self.manual()
        self.consumer.process()
        Clock.current = datetime.fromisoformat(self.retrieval().next_run_at)
        self.source.fail = False
        results = self.consumer.process()
        self.assertEqual(self.source.calls, 2)
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 2)
        self.assertTrue(any(result.get("request_reused") for result in results))
        self.assertEqual(self.ctx.store.list_runs(self.watch.watch_id)[0].status, "committed")
        self.assertTrue(all(event.status in ("done", "cancelled")
                            for event in self.ctx.store.list_outbox(self.ctx.owner_id)))

    def test_manual_retry_can_extend_backoff_and_old_retry_waits_for_latest_due(self):
        _, held = self.checks.acquire_lease(self.watch.watch_id, "manual-inflight")
        results = self.consumer.process()
        self.assertTrue(any(result.get("status") == "coalesced" for result in results))
        self.checks.release_lease(self.watch.watch_id, held)
        self.manual()
        first_due = self.retrieval().next_run_at
        Clock.current += timedelta(minutes=1)
        self.manual()  # Explicit manual retry intentionally ignores first_due.
        latest_due = self.retrieval().next_run_at
        self.assertEqual(self.source.calls, 2)
        self.assertGreater(latest_due, first_due)
        Clock.current = datetime.fromisoformat(first_due)
        results = self.consumer.process()
        self.assertTrue(any(result.get("deferred_until") == latest_due for result in results))
        self.assertEqual(self.source.calls, 2)
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 2)
        self.source.fail = False
        Clock.current = datetime.fromisoformat(latest_due)
        self.consumer.process()
        self.assertEqual(self.source.calls, 3)
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 3)

    def test_other_watch_is_not_blocked_by_failed_watch(self):
        self.manual()
        other = seed_watch(self.ctx, project="yuanlan-p2")
        self.source.fail = False
        self.consumer.process()
        runs = self.ctx.store.list_runs(other.watch_id)
        self.assertEqual((len(runs), runs[0].status), (1, "committed"))
        self.assertEqual(len(self.ctx.store.list_runs(self.watch.watch_id)), 1)

    def test_different_initial_root_same_watch_is_not_blocked_or_cancelled(self):
        self.manual()
        other = self.event("out-independent-initial")
        self.source.fail = False
        self.consumer.process()
        self.assertEqual(self.ctx.store.get_outbox_event(other.event_id).status, "done")
        self.assertEqual(self.source.calls, 2)
        self.assertEqual(self.ctx.store.get_outbox_event(self.root.event_id).status, "pending")

    def test_independent_source_update_and_rule_reevaluation_still_execute(self):
        self.manual()
        events = [self.event("out-source-update", "source_update"),
                  self.event("out-rule-review", "rule_reevaluation")]
        self.source.fail = False
        self.consumer.process()
        self.assertEqual(self.source.calls, 3)
        for event in events:
            self.assertEqual(self.ctx.store.get_outbox_event(event.event_id).status, "done")

    def test_new_version_is_not_blocked_by_old_version_backoff(self):
        self.manual()
        changes = ChangeService(self.ctx)
        change = changes.propose(self.watch.watch_id, {"condition": "income_evidence"},
                                 {"condition": "explicit"})
        changes.apply(change.change_id)
        current = self.ctx.store.get_watch(self.watch.watch_id)
        self.assertEqual(current.version, 2)
        self.source.fail = False
        results = self.consumer.process()
        self.assertTrue(any(result.get("status") == "committed" and result.get("rule_version") == 2
                            for result in results))
        self.assertGreater(self.source.calls, 1)
        self.assertFalse(any(result.get("deferred") for result in results))

    def test_stop_cancels_deferred_requests_resume_executes_new_version(self):
        self.manual()
        self.consumer.process()
        watches = WatchService(self.ctx)
        watches.stop(self.watch.watch_id)
        self.consumer.process()
        self.assertEqual(self.source.calls, 1)
        self.assertEqual(self.ctx.store.get_outbox_event(self.root.event_id).status, "cancelled")
        restored = watches.resume(self.watch.watch_id)
        self.source.fail = False
        results = self.consumer.process()
        self.assertEqual(restored.version, 3)
        self.assertTrue(any(result.get("status") == "committed" and result.get("rule_version") == 3
                            for result in results))
        self.assertEqual(self.ctx.store.get_outbox_event(self.root.event_id).status, "cancelled")

    def test_expired_claim_taken_by_another_consumer_cannot_be_deferred_or_finished(self):
        self.manual()
        claimed = self.ctx.store.claim_outbox(limit=50, owner_id=self.ctx.owner_id,
                                              claim_owner="background")
        root = next(event for event in claimed if event.event_id == self.root.event_id)
        Clock.current += timedelta(minutes=3)
        self.ctx.store.claim_outbox(limit=50, owner_id=self.ctx.owner_id, claim_owner="new-owner")
        with patch.object(self.consumer, "_claim_events", return_value=iter([root])):
            results = self.consumer.process()
        self.assertTrue(results[0].get("ownership_lost"))
        current = self.ctx.store.get_outbox_event(root.event_id)
        self.assertEqual((current.status, current.claim_owner, current.attempts), ("processing", "new-owner", 0))
        self.assertEqual(self.source.calls, 1)

    def test_stop_serializes_with_deferral_and_cancels_the_resulting_pending_event(self):
        self.manual()
        entered, release = threading.Event(), threading.Event()
        native = self.ctx.store.defer_outbox
        errors = []

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test deferral handshake did not release")
            return native(*args, **kwargs)

        def stop():
            try:
                WatchService(self.ctx).stop(self.watch.watch_id)
            except Exception as error:
                errors.append(error)

        with patch.object(self.ctx.store, "defer_outbox", side_effect=blocked):
            consumer_thread = threading.Thread(target=self.consumer.process)
            consumer_thread.start()
            self.assertTrue(entered.wait(2))
            stop_thread = threading.Thread(target=stop)
            stop_thread.start()
            release.set()
            consumer_thread.join(2)
            stop_thread.join(2)
        self.assertFalse(consumer_thread.is_alive() or stop_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.ctx.store.get_outbox_event(self.root.event_id).status, "cancelled")
        self.assertEqual(self.source.calls, 1)


if __name__ == "__main__":
    unittest.main()
