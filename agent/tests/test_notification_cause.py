"""Presentation follows a proved request cause; execution trigger remains actual."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import test_body_continuation as body
from zhiyunbox.checks import CheckService
from zhiyunbox.extraction import ExtractionService, DOC_BEGIN, DOC_END
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer, SchedulerService
from zhiyunbox.services import ChangeService

SPAN = "一期项目已于2025年1月17日正式投产。"


class FactModel(body.TimedModel):
    def complete_json(self, system, user, *, max_tokens, timeout):
        payload = super().complete_json(system, user, max_tokens=max_tokens, timeout=timeout)
        content = user.split(DOC_BEGIN + "\n", 1)[1].rsplit("\n" + DOC_END, 1)[0]
        if SPAN in content:
            payload["facts"] = [{"event_type": "formal_production", "statement_type": "actual",
                "event_date": "2025-01-17", "source_span": SPAN, "project_ref": "huaxi-p1"}]
        return payload


class FactExtractor:
    def __init__(self, registry):
        self.registry = registry

    def extract(self, document, project_id="", *, timeout=None, checkpoint=None):
        model = FactModel(limit=timeout)
        service = ExtractionService(model, self.registry, chunk_chars=100, overlap=0, min_chunk_chars=50)
        with patch("zhiyunbox.extraction.time", SimpleNamespace(monotonic=lambda: model.elapsed)):
            return service.extract(document, project_id, timeout=timeout, checkpoint=checkpoint)


class NotificationCause(unittest.TestCase):
    setUp = body.NormalServe.setUp
    tearDown = body.NormalServe.tearDown
    task = body.NormalServe.task

    def scenario(self, cause):
        document = self.source.docs.pop("long-doc").model_copy(update={"content": SPAN + "普通正文。" * 25})
        self.ctx.extractor = FactExtractor(self.ctx.registry)
        if cause == "initial":
            self.source.docs[document.doc_id] = document
        created = Orchestrator(self.ctx).handle(body.CREATE_A)
        self.wid = created.data["watch_id"]
        self.scheduler = SchedulerService(self.ctx)
        if cause != "initial":
            OutboxConsumer(self.ctx).process()
            self.source.docs[document.doc_id] = document
            if cause == "rule_reevaluation":
                service = ChangeService(self.ctx)
                change = service.propose(self.wid, {"question": "请核查一期项目实际正式投产状态。"},
                                         {"question": "用户明确更新核查问题"})
                service.apply(change.change_id)
                root = self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, 2, change.change_id)
                CheckService(self.ctx).run(self.wid, cause, request_event_id=root.event_id)
            else:
                CheckService(self.ctx).run(self.wid, cause)
        first = self.ctx.store.list_runs(self.wid)[0]
        self.assertEqual(first.source_status, "incomplete")
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))
        self.scheduler._tick()
        body.Clock.current += timedelta(seconds=30 if cause in ("initial", "rule_reevaluation") else 300)
        self.scheduler._tick()
        run = self.ctx.store.list_runs(self.wid)[0]
        notifications = self.ctx.store.list_notifications(self.ctx.owner_id)
        self.assertEqual(run.trigger_reason.value, "scheduled_review")
        self.assertEqual(run.decision.value, "matched")
        self.assertEqual(len(notifications), 1)
        return run, notifications[0]

    def test_initial_continuation_is_existing_result(self):
        run, notification = self.scenario("initial")
        self.assertTrue(run.origin_request_event_id)
        self.assertEqual(notification.presentation_kind.value, "existing_result")
        self.assertTrue(notification.title.startswith("既有结果"))
        self.assertEqual(notification.trigger_reason, "scheduled_review")

    def test_direct_pending_continuation_keeps_cause_before_its_success_retirement(self):
        document = self.source.docs["long-doc"]
        self.source.docs["long-doc"] = document.model_copy(update={"content": SPAN + "普通正文。" * 25})
        self.ctx.extractor = FactExtractor(self.ctx.registry)
        created = Orchestrator(self.ctx).handle(body.CREATE_A)
        self.wid = created.data["watch_id"]
        first = self.ctx.store.list_runs(self.wid)[0]
        child_id = f"out-incomplete-{self.wid}-{first.run_id}"
        self.assertEqual(self.ctx.store.get_outbox_event(child_id).status, "pending")
        run = CheckService(self.ctx).run(self.wid, "scheduled_review", request_event_id=child_id)
        notification = self.ctx.store.list_notifications(self.ctx.owner_id)[0]
        self.assertEqual(run.status, "committed")
        self.assertEqual(run.trigger_reason.value, "scheduled_review")
        self.assertEqual(notification.presentation_kind.value, "existing_result")
        retired = self.ctx.store.get_outbox_event(child_id)
        self.assertEqual(retired.status, "cancelled")
        self.assertEqual(retired.payload["superseded_by_run_id"], run.run_id)

    def test_reevaluation_continuation_is_existing_result(self):
        run, notification = self.scenario("rule_reevaluation")
        self.assertEqual(run.rule_version, 2)
        self.assertEqual(notification.presentation_kind.value, "existing_result")
        self.assertTrue(notification.title.startswith("既有结果"))

    def test_user_cancel_before_commit_blocks_notification_even_with_saved_cause(self):
        document = self.source.docs["long-doc"]
        self.source.docs["long-doc"] = document.model_copy(update={"content": SPAN + "普通正文。" * 25})
        self.ctx.extractor = FactExtractor(self.ctx.registry)
        created = Orchestrator(self.ctx).handle(body.CREATE_A)
        self.wid = created.data["watch_id"]
        first = self.ctx.store.list_runs(self.wid)[0]
        child_id = f"out-incomplete-{self.wid}-{first.run_id}"
        original = CheckService.commit
        def cancel_then_commit(service, *args, **kwargs):
            root = self.ctx.store.get_outbox_event(first.request_event_id)
            root.status = "cancelled"
            self.ctx.store.enqueue(root)
            return original(service, *args, **kwargs)
        with patch.object(CheckService, "commit", new=cancel_then_commit):
            run = CheckService(self.ctx).run(self.wid, "scheduled_review", request_event_id=child_id)
        self.assertEqual(run.status, "stale")
        self.assertIn("根请求已取消", run.stale_reason)
        self.assertFalse(self.ctx.store.list_notifications(self.ctx.owner_id))
        descendants = [event for event in self.ctx.store.list_outbox(self.ctx.owner_id)
                       if event.payload.get("origin_request_event_id") == first.request_event_id]
        self.assertEqual([event.event_id for event in descendants], [child_id])

    def test_independent_scheduled_continuation_is_new_change(self):
        run, notification = self.scenario("scheduled_review")
        self.assertFalse(run.origin_request_event_id)
        self.assertEqual(notification.presentation_kind.value, "new_change")
        self.assertTrue(notification.title.startswith("新变化"))

    def test_independent_source_update_continuation_is_new_change(self):
        run, notification = self.scenario("source_update")
        self.assertFalse(run.origin_request_event_id)
        self.assertEqual(notification.presentation_kind.value, "new_change")

    def test_independent_check_without_new_evidence_keeps_no_alert(self):
        service = CheckService(self.ctx)
        for reason in ("scheduled_review", "source_update"):
            self.assertEqual(service._presentation_kind(reason, False).value, "no_alert")

    def test_missing_cross_scope_version_or_cancelled_cause_cannot_be_inherited(self):
        run, _notification = self.scenario("initial")
        service = CheckService(self.ctx)
        watch = self.ctx.store.get_watch(self.wid)
        self.assertEqual(service._presentation_trigger(watch, run), "initial")
        for changed in ({"owner_id": "foreign-owner"}, {"watch_id": "another-watch"},
                        {"rule_version": 2}, {"origin_request_event_id": "unverified-root"},
                        {"request_event_id": "missing-child"}, {"origin_request_event_id": ""}):
            with self.subTest(changed=changed):
                self.assertEqual(service._presentation_trigger(watch, run.model_copy(update=changed)),
                                 "scheduled_review")
        self.assertEqual(service._presentation_trigger(watch.model_copy(update={"version": 2}), run),
                         "scheduled_review")
        child = self.ctx.store.get_outbox_event(run.request_event_id)
        child.payload = {**child.payload, "origin_request_event_id": "unverified-root"}
        self.ctx.store.enqueue(child)
        self.assertEqual(service._presentation_trigger(watch, run), "scheduled_review")
        child.payload["origin_request_event_id"] = run.origin_request_event_id
        self.ctx.store.enqueue(child)
        root = self.ctx.store.get_outbox_event(run.origin_request_event_id)
        root.status = "cancelled"
        self.ctx.store.enqueue(root)
        self.assertEqual(service._presentation_trigger(watch, run), "scheduled_review")
