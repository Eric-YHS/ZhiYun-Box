"""Document revisions replace current support while preserving historical evidence."""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document, Fact
from zhiyunbox.rules import decide
from zhiyunbox.runtime import OutboxConsumer


class RevisionExtractor:
    fail = False

    def extract(self, document, project=""):
        if self.fail:
            raise RuntimeError("controlled revised-document extraction failure")
        text = document.content
        base = dict(company_id="huaxi", project_id="huaxi-p1", source_span=text,
                    fact_id=f"fact-{document.doc_id}-{document.document_hash}")
        if "已实现收入" in text:
            amount = float(re.search(r"收入(\d+)万元", text).group(1))
            return [Fact(event_type="project_income", effective_period="2026H1",
                         income_assertion="realized", value=amount, unit="万元", **base)]
        if "试生产" in text or "正式投产" in text:
            date = re.search(r"(\d{4})年(\d+)月(\d+)日", text)
            return [Fact(event_type="trial_production" if "试生产" in text else "formal_production",
                         event_date=f"{date[1]}-{int(date[2]):02d}-{int(date[3]):02d}", **base)]
        return []


class SourceRevisionReview(unittest.TestCase):
    production = "一期项目已于2026年6月30日正式投产。"
    income = "一期项目2026年上半年已实现收入1200万元。"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zyb-source-revision-")
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name)
        self.addCleanup(self.ctx.close)
        self.ctx.settings.max_react_rounds = 8
        self.extractor = RevisionExtractor()
        self.ctx.extractor = self.extractor
        self.source = LocalSource([])
        self.ctx.source = self.source

    def document(self, text, published="2026-07-01", doc_id="revision-doc"):
        return Document(doc_id=doc_id, company_id="huaxi", project_id="huaxi-p1",
                        source_id="revision-source", title="revision source document",
                        published_at=published, content=text)

    def begin(self, text=None, mode="production"):
        self.watch = seed_watch(self.ctx, mode=mode)
        self.source.docs["revision-doc"] = self.document(text or self.production)
        self.first = CheckService(self.ctx).run(self.watch.watch_id, "initial")
        self.assertEqual(self.first.decision.value, "matched")
        self.old_fact = self.ctx.store.list_facts(self.ctx.owner_id,
                                                 watch_id=self.watch.watch_id)[0]
        self.old_notification = self.ctx.store.list_notifications(self.ctx.owner_id)[0]

    def revise(self, text):
        self.source.docs["revision-doc"] = self.document(text, "2026-08-01")
        return CheckService(self.ctx).run(self.watch.watch_id, "source_update")

    def facts(self, current=False):
        if current:
            return self.ctx.store.list_current_facts(self.ctx.owner_id, self.watch.watch_id)
        return self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id)

    def assert_history_and_withdrawal(self, expected_fact_count):
        evidence = self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)
        self.assertEqual(len(evidence), 2)
        self.assertEqual(evidence[1].supersedes_evidence_id, evidence[0].evidence_id)
        self.assertEqual(len(self.facts()), expected_fact_count)
        self.assertEqual(self.ctx.store.get_fact(self.old_fact.fact_id).verification_status.value,
                         "accepted", "history stays verified, but leaves current support")
        prior = self.ctx.store.get_notification(self.old_notification.notification_id)
        self.assertEqual(prior.attention_state, "withdrawn")
        self.assertEqual(prior.delivery_state, "cancelled")
        dispatches = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id)
                      if e.kind == "notification.dispatch" and e.aggregate_id == prior.notification_id]
        self.assertTrue(dispatches)
        self.assertTrue(all(e.status == "cancelled" for e in dispatches))

    def test_same_date_trial_replaces_formal_production_without_false_conflict(self):
        self.begin()
        second = self.revise("一期项目已于2026年6月30日进入试生产。")
        self.assertEqual(second.decision.value, "not_matched")
        self.assertEqual([f.event_type.value for f in self.facts(True)], ["trial_production"])
        self.assert_history_and_withdrawal(2)

    def test_later_date_trial_replaces_old_formal_production_and_withdraws_alert(self):
        self.begin()
        second = self.revise("一期项目已于2026年7月15日进入试生产。")
        self.assertEqual(second.decision.value, "not_matched")
        self.assertEqual(len(self.facts(True)), 1)
        self.assert_history_and_withdrawal(2)

    def test_deleted_production_support_is_unresolved_and_old_alert_cannot_dispatch(self):
        self.begin()
        second = self.revise("本公告说明公司管理安排，正文未披露任何项目状态。")
        self.assertEqual(second.decision.value, "unresolved")
        self.assertEqual(self.facts(True), [])
        self.assert_history_and_withdrawal(1)
        OutboxConsumer(self.ctx).process()
        self.assertEqual(self.ctx.store.get_notification(self.old_notification.notification_id)
                         .delivery_state, "cancelled")

    def test_deleted_income_support_is_unresolved_with_history_kept(self):
        self.begin(self.income, "income_evidence")
        second = self.revise("本公告说明公司管理安排，正文未披露任何项目收入。")
        self.assertEqual(second.decision.value, "unresolved")
        self.assertEqual(self.facts(True), [])
        self.assert_history_and_withdrawal(1)

    def test_amount_revision_has_one_new_alert_even_with_pending_initial_trigger(self):
        native_save = self.ctx.store.save_notification

        def same_second(notification):
            notification.created_at = "2026-10-18T02:00:00"
            native_save(notification)

        # Force same-second ordering to cover the observed latest-notification ambiguity.
        with patch.object(self.ctx.store, "save_notification", side_effect=same_second):
            self.begin(self.income, "income_evidence")
            second = self.revise("一期项目2026年上半年已实现收入900万元。")
            self.assertEqual(second.decision.value, "matched")
            current = self.facts(True)
            self.assertEqual([f.value for f in current], [900])
            self.assertIn(self.old_fact.fact_id, current[0].contradicts_fact_ids)
            self.assert_history_and_withdrawal(2)
            # Keep and consume the real watch.created and initial check.requested events.
            OutboxConsumer(self.ctx).process()
            OutboxConsumer(self.ctx).process()
        notifications = self.ctx.store.list_notifications(self.ctx.owner_id)
        active = [n for n in notifications if n.attention_state != "withdrawn"]
        self.assertEqual(len(notifications), 2, "one historic and one revised notification")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].event_revision, 2)
        self.assertEqual(active[0].delivery_state, "sent")
        self.assertEqual(active[0].before, "1,200万元")
        self.assertEqual(active[0].after, "900万元")

    def test_failed_extraction_preserves_successful_version_and_watermark_until_retry(self):
        self.begin()
        retrieval = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id)
                         if t.kind.value == "retrieval")
        old_cursor = dict(retrieval.source_cursors_by_provider)
        retrieval.last_success_at = "2026-01-01T00:00:00"
        self.ctx.store.save_task(retrieval)
        self.extractor.fail = True
        failed = self.revise("一期项目已于2026年6月30日进入试生产。")
        self.assertEqual((failed.status, failed.source_status, failed.decision.value),
                         ("failed", "incomplete", "unresolved"))
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)
        self.assertEqual([f.fact_id for f in self.facts(True)], [self.old_fact.fact_id])
        after = self.ctx.store.get_task(retrieval.task_id)
        self.assertEqual(after.last_success_at, "2026-01-01T00:00:00")
        self.assertEqual(after.source_cursors_by_provider, old_cursor)
        self.assertEqual(after.status.value, "failed")
        self.assertTrue(after.next_run_at)
        self.assertEqual(after.coverage["document_states"]["revision-doc"]["status"], "extract_failed")
        self.assertEqual(self.ctx.store.get_notification(self.old_notification.notification_id)
                         .attention_state, "unread")
        self.extractor.fail = False
        retry = CheckService(self.ctx).run(self.watch.watch_id, "scheduled_review")
        self.assertEqual((retry.status, retry.decision.value), ("committed", "not_matched"))
        self.assert_history_and_withdrawal(2)

    def test_independent_document_conflict_is_preserved(self):
        self.begin(self.income, "income_evidence")
        self.source.docs["independent-doc"] = self.document(
            "一期项目2026年上半年已实现收入900万元。", "2026-08-01", "independent-doc")
        second = CheckService(self.ctx).run(self.watch.watch_id, "source_update")
        self.assertEqual(second.decision.value, "unresolved")
        self.assertIn("冲突", second.decision_reason)
        self.assertEqual(sorted(f.value for f in self.facts(True)), [900, 1200])


if __name__ == "__main__":
    unittest.main(verbosity=2)
