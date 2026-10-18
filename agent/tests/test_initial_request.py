"""An initial Outbox request and its synchronous check share durable identity.

Complete success can be reused before planning, including after commit/ack crashes.
Failed/incomplete, other requests and versions still execute; no broad cancellation.
"""
from __future__ import annotations

from datetime import datetime
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from test_business_rules import CREATE_A, fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document, OutboxEvent, now_iso
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer, WatchExecutor
from zhiyunbox.services import ChangeService, WatchService
from zhiyunbox.sources import SourceUnavailable


class CountingSource(LocalSource):
    def __init__(self):
        super().__init__([])
        self.search_calls = 0
        self.entered = threading.Event()
        self.release = None
        self.fail = False

    def search(self, **kwargs):
        self.search_calls += 1
        self.entered.set()
        if self.release is not None and not self.release.wait(5):
            raise RuntimeError("test failed to release source")
        if self.fail:
            raise SourceUnavailable("controlled initial source failure")
        return super().search(**kwargs)


class InitialRequestIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-initial-request-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode="builtin", max_react_rounds=8)
        self.addCleanup(self.ctx.close)
        self.source = CountingSource()
        self.ctx.source = self.source
        self.ctx.extractor = RevisionExtractor()
        self.planner = Mock(wraps=self.ctx.model.plan_tool_call)
        self.ctx.model.plan_tool_call = self.planner
        self.orch = Orchestrator(self.ctx)

    def create(self):
        reply = self.orch.handle(CREATE_A)
        self.wid = reply.data["watch_id"]
        self.event = self.ctx.store.find_initial_request(self.ctx.owner_id, self.wid, 1)
        self.assertIsNotNone(self.event)
        return reply.data["first_check"]

    def request(self, reason="initial", version=1, event_id="out-independent"):
        ev = OutboxEvent(event_id=event_id, owner_id=self.ctx.owner_id, watch_id=self.wid,
                         aggregate_type="watch", aggregate_id=self.wid, version=version,
                         kind="check.requested", payload={"watch_id": self.wid, "reason": reason})
        self.ctx.store.enqueue(ev)
        return ev

    def run_request(self, event=None):
        return CheckService(self.ctx).run(
            self.wid, "initial", request_event_id=(event or self.event).event_id)

    def at_retry_due(self):
        """推进统一业务时钟，不通过只改event时间绕过当前task退避。"""
        retrieval = next(task for task in self.ctx.store.list_tasks(self.wid)
                         if task.kind.value == "retrieval")
        due = datetime.fromisoformat(retrieval.next_run_at)

        class DueDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return due.astimezone(tz) if tz else due.replace(tzinfo=None)

        return patch("zhiyunbox.models.datetime", DueDateTime)

    def add_doc(self):
        self.source.docs["initial-doc"] = Document(
            doc_id="initial-doc", company_id="huaxi", project_id="huaxi-p1",
            source_id=self.source.source_id, published_at="2026-07-01", title="local source",
            content="一期项目已于2026年6月30日正式投产。")

    def test_sync_success_consumption_and_explicit_replay_do_not_plan_or_advance_lease(self):
        first = self.create()
        run = self.ctx.store.get_run(first["run_id"])
        self.assertEqual(run.request_event_id, self.event.event_id)
        self.assertEqual((run.status, run.source_status), ("committed", "no_material"))
        counts = (self.planner.call_count, self.source.search_calls)
        generation = self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation
        tasks = [t.model_dump() for t in self.ctx.store.list_tasks(self.wid)]
        recorder = Mock()
        results = OutboxConsumer(self.ctx, scheduler=recorder).process()
        reused = next(r for r in results if r.get("request_reused"))
        self.assertEqual(reused["run_id"], first["run_id"])
        recorder._record_check.assert_not_called()
        self.assertEqual(self.run_request().run_id, run.run_id)
        self.assertTrue(self.run_request()._request_reused)
        self.assertEqual((self.planner.call_count, self.source.search_calls), counts)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation, generation)
        self.assertEqual([t.model_dump() for t in self.ctx.store.list_tasks(self.wid)], tasks)
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, "done")
        self.assertEqual(OutboxConsumer(self.ctx).process(), [])
        self.assertFalse(self.ctx.store.get_run(run.run_id)._request_reused,
                         "reuse is invocation metadata, not a rewrite of original audit")

    def test_success_with_alert_does_not_create_a_new_run_or_dispatch(self):
        self.add_doc()
        first = self.create()
        self.assertEqual(first["decision"], "matched")
        before = [e.event_id for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                  if e.kind == "notification.dispatch"]
        self.assertEqual(len(before), 1)
        count = self.planner.call_count
        OutboxConsumer(self.ctx).process()
        OutboxConsumer(self.ctx).process()
        self.assertEqual(self.planner.call_count, count)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        self.assertEqual([e.event_id for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                          if e.kind == "notification.dispatch"], before)
        self.assertEqual(len(self.ctx.store.list_notifications(self.ctx.owner_id)), 1)

    def test_different_event_same_initial_reason_and_manual_initial_still_execute(self):
        self.create()
        other = self.request()
        count = self.planner.call_count
        run = self.run_request(other)
        self.assertFalse(run._request_reused)
        self.assertEqual(run.request_event_id, other.event_id)
        self.assertGreater(self.planner.call_count, count)
        manual = CheckService(self.ctx).run(self.wid, "initial")
        self.assertEqual(manual.request_event_id, "")
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 3)

    def test_new_material_and_rule_reevaluation_are_not_cancelled(self):
        self.create()
        self.add_doc()
        material = self.request("source_update", event_id="out-new-material")
        OutboxConsumer(self.ctx).process()
        runs = self.ctx.store.list_runs(self.wid)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0].trigger_reason.value, "source_update")
        self.assertEqual(runs[0].decision.value, "matched")
        self.assertEqual(self.ctx.store.get_outbox_event(material.event_id).status, "done")
        service = ChangeService(self.ctx)
        change = service.propose(self.wid, {"condition": "income_evidence"}, {"condition": "explicit"})
        service.apply(change.change_id)
        OutboxConsumer(self.ctx).process()
        latest = self.ctx.store.list_runs(self.wid)[0]
        self.assertEqual((latest.rule_version, latest.trigger_reason.value), (2, "rule_reevaluation"))
        self.assertEqual(latest.status, "committed")

    def test_old_version_request_conservatively_executes_without_a_replacement(self):
        self.create()
        watch = self.ctx.store.get_watch(self.wid)
        watch.version = 2
        self.ctx.store.save_watch(watch)
        count = self.planner.call_count
        run = self.run_request()
        self.assertEqual(run.rule_version, 2)
        self.assertEqual(run.request_event_id, self.event.event_id)
        self.assertFalse(run._request_reused)
        self.assertGreater(self.planner.call_count, count)
        current_event = self.request(version=2, event_id="out-current-version")
        current = self.run_request(current_event)
        self.assertNotEqual(current.run_id, run.run_id)
        self.assertTrue(self.run_request(current_event)._request_reused)

    def test_failed_and_incomplete_results_retry_until_exact_request_is_complete(self):
        """失败保持可执行重试；后台等有效退避到期，完整成功才消费/撤下旧重试。"""
        for extraction in (False, True):
            with self.subTest(extraction=extraction):
                # Each failure type owns a fresh real watch/request in the same isolated DB.
                if extraction:
                    self.add_doc()
                    self.ctx.extractor.fail = True
                else:
                    self.source.fail = True
                first = self.create()
                self.assertEqual(first["status"], "failed")
                self.assertEqual(first["source_status"], "incomplete" if extraction else "failed")
                retries = [e.event_id for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                           if e.watch_id == self.wid and e.payload.get("retry")]
                self.assertTrue(retries)
                self.assertTrue(all(self.ctx.store.get_outbox_event(eid).status == "pending" for eid in retries))
                count = self.planner.call_count
                self.source.fail = False
                self.ctx.extractor.fail = False
                results = OutboxConsumer(self.ctx).process()
                self.assertTrue(any(r.get("watch_id") == self.wid and r.get("deferred") for r in results))
                self.assertEqual(self.planner.call_count, count)
                self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
                with self.at_retry_due():
                    results = OutboxConsumer(self.ctx).process()
                self.assertTrue(any(r.get("watch_id") == self.wid and r.get("status") == "committed"
                                    and not r.get("request_reused") for r in results))
                self.assertGreater(self.planner.call_count, count)
                recovered = self.ctx.store.list_runs(self.wid)[0]
                self.assertEqual(recovered.unread_documents, 0)
                self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)
                self.assertTrue(all(self.ctx.store.get_outbox_event(eid).status in ("done", "cancelled")
                                    for eid in retries))
                for eid in retries:
                    retired = self.ctx.store.get_outbox_event(eid)
                    self.assertEqual(retired.payload["origin_request_event_id"], self.event.event_id)
                    if retired.status == "cancelled":
                        self.assertEqual(retired.payload["superseded_by_run_id"], recovered.run_id)
                    else:
                        # 同批已领取后代按自己claim正常完成，不能偷改其claim去取消。
                        self.assertEqual((retired.claim_owner, retired.last_error, retired.attempts), ("", "", 1))
                        self.assertTrue(any(r.get("run_id") == recovered.run_id for r in results))

    def test_running_stale_or_partial_record_cannot_satisfy_same_request(self):
        self.create()
        baseline = self.ctx.store.list_runs(self.wid)[0]
        for status, source_status in (("running", "ok"), ("stale", "ok"), ("committed", "partial")):
            with self.subTest(status=status, source_status=source_status):
                for run in self.ctx.store.list_runs(self.wid):
                    run.status, run.source_status = status, source_status
                    self.ctx.store.save_run(run)
                count = self.planner.call_count
                fresh = self.run_request()
                self.assertFalse(fresh._request_reused)
                self.assertNotEqual(fresh.run_id, baseline.run_id)
                self.assertGreater(self.planner.call_count, count)

    def test_foreign_watch_owner_wrong_action_and_cancelled_request_have_no_tool_access(self):
        self.create()
        other = seed_watch(self.ctx, "yuanlan-p2")
        foreign = self.request(event_id="out-foreign-owner")
        foreign.owner_id = "somebody-else"
        self.ctx.store.enqueue(foreign)
        wrong_watch = self.ctx.store.find_initial_request(self.ctx.owner_id, other.watch_id, 1)
        wrong_action = self.request("source_update", event_id="out-wrong-action")
        cancelled = self.request(event_id="out-cancelled")
        cancelled.status = "cancelled"
        self.ctx.store.enqueue(cancelled)
        count = self.planner.call_count
        for ev in (foreign, wrong_watch, wrong_action, cancelled):
            with self.subTest(event=ev.event_id):
                with self.assertRaises((PermissionError, ValueError)):
                    self.run_request(ev)
        WatchService(self.ctx).stop(self.wid)
        with self.assertRaises(ValueError):
            self.run_request()
        self.assertEqual(self.planner.call_count, count)

    def test_committed_request_survives_process_restart_before_ack(self):
        first = self.create()
        count = self.planner.call_count
        # Sync check committed; Outbox remains pending. Reopen an independent real Store/context.
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, "pending")
        self.ctx.close()
        reopened = fresh_ctx(self.tmp.name, framework_mode="builtin", max_react_rounds=8)
        self.addCleanup(reopened.close)
        reopened.source = CountingSource()
        reopened.model.plan_tool_call = Mock(side_effect=AssertionError("must reuse before planning"))
        results = OutboxConsumer(reopened).process()
        reused = next(r for r in results if r.get("request_reused"))
        self.assertEqual(reused["run_id"], first["run_id"])
        reopened.model.plan_tool_call.assert_not_called()
        self.assertEqual(reopened.source.search_calls, 0)
        self.assertEqual(len(reopened.store.list_runs(self.wid)), 1)
        self.assertEqual(reopened.store.get_outbox_event(self.event.event_id).status, "done")
        self.assertEqual(self.planner.call_count, count)

    def test_consumer_crash_after_reuse_before_ack_recovers_same_result(self):
        first = self.create()
        count = self.planner.call_count
        finish = self.ctx.store.finish_outbox

        def crash_initial_ack(event_id, **kwargs):
            if event_id == self.event.event_id:
                raise RuntimeError("crash before initial ack")
            return finish(event_id, **kwargs)

        with patch.object(self.ctx.store, "finish_outbox", side_effect=crash_initial_ack):
            with self.assertRaisesRegex(RuntimeError, "crash before initial ack"):
                OutboxConsumer(self.ctx).process()
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, "processing")
        self.assertEqual(self.planner.call_count, count)
        self.ctx.store.requeue_expired_claims(now="2099-01-01T00:00:00+08:00")
        results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get("request_reused") and r.get("run_id") == first["run_id"] for r in results))
        self.assertEqual(self.planner.call_count, count)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)

    def test_inflight_request_coalesces_then_success_is_reused(self):
        self.source.release = threading.Event()
        errors, replies = [], []

        def create():
            try:
                replies.append(self.orch.handle(CREATE_A))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=create, daemon=True)
        worker.start()
        try:
            self.assertTrue(self.source.entered.wait(5))
            self.wid = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
            self.event = self.ctx.store.find_initial_request(self.ctx.owner_id, self.wid, 1)
            results = OutboxConsumer(self.ctx).process()
            self.assertTrue(any(r.get("status") == "coalesced" for r in results))
            self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        finally:
            self.source.release.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(replies[0].data["first_check"]["status"], "committed")
        count = self.planner.call_count
        self.assertTrue(self.run_request()._request_reused)
        self.assertEqual(self.planner.call_count, count)

    def test_inflight_failed_initial_keeps_a_real_executable_retry(self):
        self.source.release = threading.Event()
        self.source.fail = True
        errors = []

        def create():
            try:
                self.orch.handle(CREATE_A)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=create, daemon=True)
        worker.start()
        try:
            self.assertTrue(self.source.entered.wait(5))
            self.wid = self.ctx.store.list_watches(self.ctx.owner_id)[0].watch_id
            self.event = self.ctx.store.find_initial_request(self.ctx.owner_id, self.wid, 1)
            results = OutboxConsumer(self.ctx).process()
            self.assertTrue(any(r.get("status") == "coalesced" for r in results))
        finally:
            self.source.release.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.ctx.store.list_runs(self.wid)[0].status, "failed")
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, "done")
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                   if e.watch_id == self.wid and e.payload.get("retry") and e.status == "pending"]
        self.assertTrue(retries)
        self.source.fail = False
        count = self.planner.call_count
        for ev in retries:
            ev.available_at = now_iso()  # isolated test clock: existing retries become due
            self.ctx.store.enqueue(ev)
        results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get("deferred") for r in results))
        self.assertEqual(self.planner.call_count, count)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 1)
        with self.at_retry_due():
            results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get("status") == "committed" and not r.get("request_reused")
                            for r in results))
        self.assertGreater(self.planner.call_count, count)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)

    def test_completed_request_lookup_does_not_forget_after_display_limit(self):
        first = self.create()
        original = self.ctx.store.get_run(first["run_id"])
        for index in range(51):
            clone = original.model_copy(update={"run_id": f"run-other-{index}", "request_event_id": ""})
            self.ctx.store.save_run(clone)
        self.assertNotIn(original.run_id, [r.run_id for r in self.ctx.store.list_runs(self.wid)])
        count = self.planner.call_count
        self.assertEqual(self.run_request().run_id, original.run_id)
        self.assertEqual(self.planner.call_count, count)


if __name__ == "__main__":
    unittest.main()
