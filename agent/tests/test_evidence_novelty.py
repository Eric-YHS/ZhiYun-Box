"""Novel material requires no prior committed receipt for this exact Evidence.

No clock ordering, recent-history cap, notification deletion or model API. Real
Store boundaries and normal creation/change/Scheduler paths cover the contract.
"""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_initial_request import CountingSource
from test_business_rules import fresh_ctx, CREATE_A
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import CheckRun, Document, Evidence, Fact, Watch, WatchCondition
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer, SchedulerService
from zhiyunbox.services import ChangeService
from zhiyunbox.storage import Store

SAME="2026-10-18T09:00:00+08:00"
LATER="2026-10-18T09:00:01+08:00"
FORMAL="一期项目已于2026年6月30日正式投产。"
INCOME="一期项目2026年上半年已实现收入1200万元。"


class ReceiptBoundaries(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="zyb-evidence-receipt-")
        self.addCleanup(self.temp.cleanup)
        self.store=Store(Path(self.temp.name)/"receipt.db")
        self.addCleanup(self.store.close)
        self.watch=Watch(watch_id="watch",owner_id="owner",company_id="huaxi",project_id="huaxi-p1",
                         condition=WatchCondition(mode="production"))
        self.evidence=Evidence(evidence_id="evidence",owner_id="owner",watch_id="watch",
                              doc_id="doc",document_hash="hash",retrieved_at=SAME,content=FORMAL)
        self.store.save_evidence(self.evidence)
        self.fact=Fact(fact_id="unsaved-candidate",evidence_id="evidence",event_type="formal_production")
        self.service=CheckService(SimpleNamespace(store=self.store,owner_id="owner"))

    def receipt(self, identifier="prior", **values):
        run=CheckRun(**{**dict(run_id=identifier,task_id="task",owner_id="owner",watch_id="watch",
            rule_version=1,status="committed",source_status="ok",finished_at=LATER,started_at=SAME,
            evidence_ids=["evidence"],unread_documents=0),**values})
        self.store.save_run(run)
        return run

    def is_new(self, current=""):
        return self.service._is_new_evidence(self.watch,self.fact,current_run_id=current)

    def test_same_second_success_is_old(self):
        self.receipt(finished_at=SAME)
        self.assertFalse(self.is_new())

    def test_finished_after_evidence_retrieval_is_old(self):
        self.receipt()
        self.assertFalse(self.is_new())

    def test_prior_receipt_beyond_twenty_empty_runs_is_old(self):
        self.receipt()
        for i in range(25):
            self.receipt(f"empty-{i}",evidence_ids=[],source_status="no_material")
        self.assertFalse(self.is_new())

    def test_success_under_previous_rule_is_old(self):
        self.receipt(rule_version=1)
        self.watch.version=2
        self.assertFalse(self.is_new())

    def test_complete_document_in_committed_prefix_is_old(self):
        self.receipt(unread_documents=3)
        self.assertFalse(self.is_new(),"Other unread documents do not erase this successful Evidence receipt")

    def test_current_first_commit_is_explicitly_excluded(self):
        self.receipt("current")
        self.assertTrue(self.is_new("current"))

    def test_excluding_current_does_not_erase_prior_receipt(self):
        self.receipt()
        self.receipt("current")
        self.assertFalse(self.is_new("current"))

    def test_failed_business_attempt_does_not_consume_new_material(self):
        self.receipt(status="failed",source_status="error",error="business decision failed")
        self.assertTrue(self.is_new())

    def test_failed_partial_attempt_is_not_a_receipt(self):
        self.receipt(status="failed",source_status="incomplete",unread_documents=1)
        self.assertTrue(self.is_new())

    def test_stale_attempt_is_not_a_receipt(self):
        self.receipt(status="stale")
        self.assertTrue(self.is_new())

    def test_coalesced_attempt_is_not_a_receipt(self):
        self.receipt(status="coalesced")
        self.assertTrue(self.is_new())

    def test_legacy_committed_incomplete_is_not_success(self):
        self.receipt(source_status="incomplete")
        self.assertTrue(self.is_new())

    def test_legacy_committed_source_failure_is_not_success(self):
        self.receipt(source_status="failed")
        self.assertTrue(self.is_new())

    def test_legacy_committed_with_error_is_not_success(self):
        self.receipt(error="failed decision")
        self.assertTrue(self.is_new())

    def test_legacy_committed_with_stale_reason_is_not_success(self):
        self.receipt(stale_reason="old lease generation")
        self.assertTrue(self.is_new())

    def test_unfinished_committed_record_is_not_success(self):
        self.receipt(finished_at="")
        self.assertTrue(self.is_new())

    def test_other_owner_receipt_does_not_consume(self):
        self.receipt(owner_id="other-owner")
        self.assertTrue(self.is_new())

    def test_other_watch_receipt_does_not_consume(self):
        self.receipt(watch_id="other-watch")
        self.assertTrue(self.is_new())

    def test_same_document_new_hash_evidence_is_new(self):
        self.receipt()
        newer=self.evidence.model_copy(update={"evidence_id":"new-evidence","document_hash":"new-hash"})
        self.store.save_evidence(newer)
        self.fact.evidence_id=newer.evidence_id
        self.assertTrue(self.is_new())

    def test_explicit_partial_evidence_cannot_prove_success(self):
        self.evidence.read_coverage={"complete":False}
        self.store.save_evidence(self.evidence)
        self.receipt()
        self.assertTrue(self.is_new())

    def test_explicit_evidence_error_cannot_prove_success(self):
        self.evidence.read_coverage={"complete":True,"error":"failed span"}
        self.store.save_evidence(self.evidence)
        self.receipt()
        self.assertTrue(self.is_new())

    def test_legacy_missing_coverage_and_whole_request_count_still_has_exact_receipt(self):
        self.receipt(unread_documents=None)
        self.assertFalse(self.is_new(),"Absence of old whole-request metadata does not erase a committed Evidence")


class NoveltyBusinessPaths(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="zyb-novelty-business-")
        self.addCleanup(self.temp.cleanup)
        self.ctx=fresh_ctx(self.temp.name,framework_mode="builtin",max_react_rounds=8)
        self.addCleanup(self.ctx.close)
        self.ctx.source=CountingSource()
        self.ctx.extractor=RevisionExtractor()
        self.orch=Orchestrator(self.ctx)
        self.scheduler=SchedulerService(self.ctx)

    def document(self,text,doc_id="doc",published_at="2026-07-01"):
        self.ctx.source.docs[doc_id]=Document(doc_id=doc_id,company_id="huaxi",project_id="huaxi-p1",
            source_id=self.ctx.source.source_id,published_at=published_at,title="controlled original",content=text)

    def create(self,text=None):
        if text:
            self.document(text)
        reply=self.orch.handle(CREATE_A)
        self.wid=reply.data["watch_id"]
        OutboxConsumer(self.ctx).process()
        return self.ctx.store.get_run(reply.data["first_check"]["run_id"])

    def test_repeated_old_fact_produces_no_alert_or_dispatch_even_after_twenty_runs(self):
        self.create(FORMAL)
        for _ in range(25):
            result=self.scheduler._fire_watch(self.wid)
            self.assertEqual(result["decision"],"matched")
            self.assertIsNone(result["notification"],"Old facts cannot be returned as a fresh alert")
        OutboxConsumer(self.ctx).process()
        self.assertEqual(len(self.ctx.store.list_notifications(self.ctx.owner_id)),1)
        dispatch=[e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.kind=="notification.dispatch"]
        self.assertEqual(len(dispatch),1)
        self.assertEqual(dispatch[0].status,"done")

    def test_scheduled_race_after_condition_change_cannot_steal_existing_result_title(self):
        first=self.create(INCOME)
        self.assertEqual(first.status,"committed")
        self.assertEqual(first.decision.value,"unresolved")
        self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id),[])
        service=ChangeService(self.ctx)
        change=service.propose(self.wid,{"condition":"income_evidence"},{"condition":"改为收入证据条件"})
        service.apply(change.change_id)
        scheduled=self.scheduler._fire_watch(self.wid)
        self.assertEqual(scheduled["decision"],"matched")
        self.assertIsNone(scheduled["notification"])
        OutboxConsumer(self.ctx).process()
        OutboxConsumer(self.ctx).process()
        notes=self.ctx.store.list_notifications(self.ctx.owner_id)
        self.assertEqual(len(notes),1)
        self.assertEqual(notes[0].presentation_kind.value,"existing_result")
        self.assertEqual(notes[0].delivery_state,"sent")

    def test_failed_first_decision_keeps_first_successful_new_change(self):
        self.create()
        self.document(FORMAL)
        with patch("zhiyunbox.checks.decide",side_effect=RuntimeError("controlled business failure")):
            failure=self.scheduler._fire_watch(self.wid)
        self.assertEqual(failure["status"],"error")
        self.assertEqual(self.ctx.store.list_notifications(self.ctx.owner_id),[])
        self.assertEqual(self.ctx.store.list_runs(self.wid)[0].source_status,"error")
        recovered=self.scheduler._fire_watch(self.wid)
        self.assertEqual(recovered["status"],"committed")
        self.assertEqual(recovered["notification"]["kind"],"new_change")
        self.assertEqual(len(self.ctx.store.list_notifications(self.ctx.owner_id)),1)

    def test_new_hash_is_still_new_material_after_old_success(self):
        self.create(FORMAL)
        old=self.ctx.store.list_current_evidence(self.ctx.owner_id,self.wid)[0]
        # LocalSource filters by its stable disclosure cursor; a revision must
        # actually enter the new window rather than be hidden behind that cursor.
        self.document("一期项目已于2026年7月1日正式投产。",published_at="2026-08-01")
        run=CheckService(self.ctx).run(self.wid,"source_update")
        newer=self.ctx.store.list_current_evidence(self.ctx.owner_id,self.wid)[0]
        self.assertNotEqual(old.evidence_id,newer.evidence_id)
        self.assertNotEqual(old.document_hash,newer.document_hash)
        notification=self.ctx.store.get_notification(run.notification_id)
        self.assertEqual(notification.presentation_kind.value,"new_change")
        self.assertEqual(notification.evidence_ids,[newer.evidence_id])

    def test_real_complete_document_in_partial_batch_remains_old(self):
        self.ctx.settings.max_react_rounds=2
        self.ctx.settings.max_tool_calls=2
        self.ctx.settings.max_tool_concurrency=1
        self.document(INCOME,"d1")
        self.document(INCOME,"d2")
        # Observe the actual initial prefix before queued continuation consumes
        # the remaining document; the general create helper drains that queue.
        reply=self.orch.handle(CREATE_A)
        self.wid=reply.data["watch_id"]
        first=self.ctx.store.get_run(reply.data["first_check"]["run_id"])
        self.assertEqual((first.status,first.source_status,first.unread_documents),("committed","ok",1))
        evidence=self.ctx.store.list_current_evidence(self.ctx.owner_id,self.wid)
        self.assertEqual(len(evidence),1)
        fact=self.ctx.store.list_current_facts(self.ctx.owner_id,self.wid)[0]
        watch=self.ctx.store.get_watch(self.wid)
        self.assertFalse(CheckService(self.ctx)._is_new_evidence(watch,fact))


if __name__=="__main__":
    unittest.main()
