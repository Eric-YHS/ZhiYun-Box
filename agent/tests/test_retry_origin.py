"""Only retries proven to serve the completed exact request may be retired."""
from __future__ import annotations

import tempfile
import unittest
from unittest.mock import Mock, patch

from test_initial_request import CountingSource
from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import doc
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import OutboxEvent, now_iso
from zhiyunbox.runtime import OutboxConsumer
from zhiyunbox.services import ChangeService


class RetryOrigin(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zyb-retry-origin-test-")
        self.addCleanup(self.temp.cleanup)
        self.ctx = fresh_ctx(self.temp.name, framework_mode="builtin", max_react_rounds=8)
        self.addCleanup(self.ctx.close)
        self.source = CountingSource()
        self.ctx.source = self.source
        self.ctx.extractor = RevisionExtractor()
        self.planner = Mock(wraps=self.ctx.model.plan_tool_call)
        self.ctx.model.plan_tool_call = self.planner
        self.checks = CheckService(self.ctx)

    def fail_initial(self, extraction=False):
        self.watch = seed_watch(self.ctx)
        self.wid = self.watch.watch_id
        self.root = self.ctx.store.find_initial_request(self.ctx.owner_id, self.wid, 1)
        if extraction:
            self.source.docs = {"d1": doc(1, "一期项目已于2026年6月30日正式投产。")}
        self.source.fail = not extraction
        self.ctx.extractor.fail = extraction
        self.failed = self.checks.run(self.wid, "initial", request_event_id=self.root.event_id)
        self.assertEqual(self.failed.status, "failed")
        self.retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                          if e.watch_id == self.wid and e.payload.get("origin_run_id") == self.failed.run_id)
        self.assertEqual(self.retry.status, "pending")
        self.assertEqual(self.retry.payload["origin_request_event_id"], self.root.event_id)
        return self.failed

    def recover(self):
        self.source.fail = False
        self.ctx.extractor.fail = False
        return self.checks.run(self.wid, "initial", request_event_id=self.root.event_id)

    def event(self, event_id, *, reason="scheduled_review", version=1, payload=None):
        ev = OutboxEvent(event_id=event_id, owner_id=self.ctx.owner_id, watch_id=self.wid,
                         aggregate_type="watch", aggregate_id=self.wid, version=version,
                         kind="check.requested", payload={"watch_id": self.wid, "reason": reason, **(payload or {})},
                         available_at="2099-01-01T00:00:00+08:00")
        self.ctx.store.enqueue(ev)
        return ev

    def test_full_recovery_retires_exact_origin_and_due_does_no_more_work(self):
        for extraction in (False, True):
            with self.subTest(extraction=extraction):
                failed = self.fail_initial(extraction)
                recovered = self.recover()
                self.assertEqual((recovered.status, recovered.source_status, recovered.unread_documents),
                                 ("committed", "ok" if extraction else "no_material", 0))
                retired = self.ctx.store.get_outbox_event(self.retry.event_id)
                self.assertEqual(retired.status, "cancelled")
                self.assertEqual(retired.payload["origin_run_id"], failed.run_id)
                self.assertEqual(retired.payload["superseded_by_run_id"], recovered.run_id)
                self.assertEqual(self.ctx.store.get_run(failed.run_id).status, "failed")
                count = self.planner.call_count
                OutboxConsumer(self.ctx).process()
                self.assertEqual(self.planner.call_count, count)
                self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)

    def test_partial_committed_recovery_preserves_a_retry_that_really_finishes(self):
        self.fail_initial()
        self.source.docs = {d.doc_id: d for d in [doc(1, "一期项目已于2026年6月30日正式投产。"),
                                                 doc(2, "一期项目已于2026年6月30日正式投产。") ]}
        self.ctx.settings.max_react_rounds = 2
        self.ctx.settings.max_tool_calls = 2
        self.ctx.settings.max_tool_concurrency = 1
        partial = self.recover()
        self.assertEqual((partial.status, partial.source_status, partial.unread_documents), ("committed", "ok", 1))
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "pending")
        complete = self.checks.run(self.wid, "scheduled_review", request_event_id=self.retry.event_id)
        self.assertFalse(complete._request_reused)
        self.assertEqual(complete.unread_documents, 0)
        self.assertEqual(complete.origin_request_event_id, self.root.event_id)
        self.assertEqual(len(self.ctx.store.list_current_evidence(self.ctx.owner_id, self.wid)), 2)

    def test_other_initial_and_independent_source_or_rule_failure_retries_survive(self):
        self.fail_initial()
        other = self.event("out-other-initial", reason="initial")
        independent_runs = [self.checks.run(self.wid, "initial", request_event_id=other.event_id),
                            self.checks.run(self.wid, "source_update"),
                            self.checks.run(self.wid, "rule_reevaluation")]
        independent_retries = [f"out-retry-{self.wid}-{r.run_id}" for r in independent_runs]
        material = self.event("out-future-source", reason="source_update")
        rule = self.event("out-future-rule", reason="rule_reevaluation")
        self.recover()
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "cancelled")
        for eid in independent_retries + [other.event_id, material.event_id, rule.event_id]:
            self.assertEqual(self.ctx.store.get_outbox_event(eid).status, "pending", eid)

    def test_new_version_retry_survives_old_root_recovery(self):
        self.fail_initial()
        service = ChangeService(self.ctx)
        change = service.propose(self.wid, {"condition": "income_evidence"}, {"condition": "explicit"})
        service.apply(change.change_id)
        new_root = self.event("out-version-two-initial", reason="initial", version=2)
        failed_v2 = self.checks.run(self.wid, "initial", request_event_id=new_root.event_id)
        retry_v2 = f"out-retry-{self.wid}-{failed_v2.run_id}"
        recovered = self.recover()  # old root conservatively executes the current v2
        self.assertEqual((recovered.status, recovered.rule_version), ("committed", 2))
        self.assertEqual(self.ctx.store.get_outbox_event(retry_v2).status, "pending")
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "pending")

    def test_processing_retry_keeps_claim_then_acks_reused_result_as_its_owner(self):
        self.fail_initial()
        self.retry.available_at = now_iso()
        self.ctx.store.enqueue(self.retry)
        claimed = self.ctx.store.claim_outbox(limit=50, owner_id=self.ctx.owner_id, claim_owner="worker-original")
        retry = next(e for e in claimed if e.event_id == self.retry.event_id)
        self.recover()
        live = self.ctx.store.get_outbox_event(retry.event_id)
        self.assertEqual((live.status, live.claim_owner, live.claim_until),
                         ("processing", "worker-original", retry.claim_until))
        count = self.planner.call_count
        consumer = OutboxConsumer(self.ctx, claim_owner="worker-original")
        with patch.object(consumer, "_claim_events", return_value=iter([retry])):
            results = consumer.process()
        self.assertTrue(results[0]["request_reused"])
        self.assertNotIn("ownership_lost", results[0])
        self.assertEqual(self.planner.call_count, count)
        self.assertEqual(self.ctx.store.get_outbox_event(retry.event_id).status, "done")

    def test_retry_descendant_success_completes_root_and_retires_failed_siblings(self):
        self.fail_initial()
        failure = self.checks.run(self.wid, "scheduled_review", request_event_id=self.retry.event_id)
        self.assertEqual(failure.status, "failed")
        self.assertEqual(failure.origin_request_event_id, self.root.event_id)
        next_id = f"out-retry-{self.wid}-{failure.run_id}"
        child = self.ctx.store.get_outbox_event(next_id)
        self.assertEqual(child.payload["origin_request_event_id"], self.root.event_id)
        self.source.fail = False
        completed = self.checks.run(self.wid, "scheduled_review", request_event_id=child.event_id)
        self.assertEqual(completed.origin_request_event_id, self.root.event_id)
        self.assertEqual(completed.unread_documents, 0)
        for eid in (self.retry.event_id, child.event_id):
            self.assertEqual(self.ctx.store.get_outbox_event(eid).status, "cancelled")
        count = self.planner.call_count
        results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get("request_reused") and r.get("run_id") == completed.run_id for r in results))
        self.assertEqual(self.planner.call_count, count)

    def test_legacy_exact_writer_identity_is_proven_but_copied_metadata_is_not(self):
        self.fail_initial()
        copied = self.event("out-independent-copy", payload=dict(self.retry.payload))
        self.retry.payload.pop("origin_run_id")
        self.retry.payload.pop("origin_request_event_id")
        self.ctx.store.enqueue(self.retry)
        self.recover()
        retired = self.ctx.store.get_outbox_event(self.retry.event_id)
        self.assertEqual(retired.status, "cancelled")
        self.assertEqual(retired.payload["origin_run_id"], self.failed.run_id)
        self.assertEqual(self.ctx.store.get_outbox_event(copied.event_id).status, "pending")
        count = self.planner.call_count
        independent = self.checks.run(self.wid, "scheduled_review", request_event_id=copied.event_id)
        self.assertFalse(independent._request_reused)
        self.assertEqual(independent.origin_request_event_id, "")
        self.assertGreater(self.planner.call_count, count)

    def test_commit_failure_rolls_back_retry_retirement(self):
        self.fail_initial()
        self.source.docs = {"d1": doc(1, "一期项目已于2026年6月30日正式投产。")}
        with patch.object(self.checks, "_build_notification", side_effect=RuntimeError("commit failed after retirement")):
            with self.assertRaisesRegex(RuntimeError, "commit failed after retirement"):
                self.recover()
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "pending")
        self.assertNotIn("superseded_by_run_id", self.ctx.store.get_outbox_event(self.retry.event_id).payload)
        self.assertIsNone(self.ctx.store.find_completed_request(self.ctx.owner_id, self.wid, self.root.event_id, 1))
        self.recover()
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "cancelled")

    def test_unknown_partial_or_failed_coverage_is_never_complete(self):
        self.fail_initial()
        for status, source_status, unread, error in (
            ("failed", "failed", 0, "failed"), ("committed", "ok", None, ""),
            ("committed", "ok", 1, ""), ("stale", "ok", 0, ""),
            ("committed", "incomplete", 0, ""), ("committed", "ok", 0, "not complete")):
            with self.subTest(status=status, source=source_status, unread=unread, error=error):
                candidate = self.failed.model_copy(update={"run_id": "run-test-coverage", "status": status,
                                                           "source_status": source_status, "unread_documents": unread,
                                                           "error": error})
                self.ctx.store.save_run(candidate)
                self.assertEqual(self.ctx.store.retire_request_retries(
                    self.ctx.owner_id, self.wid, self.root.event_id, 1, candidate.run_id), [])
                self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, "pending")


if __name__ == "__main__":
    unittest.main()
