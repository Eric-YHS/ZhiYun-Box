"""Explicit synthetic legacy accepted records, never genuine financial evidence.

Normal check, completed-request reuse and real claimed Outbox dispatch share the
current verifier; no API, extraction or historical raw Fact rewrites required.
"""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'tests'))
from test_business_rules import fresh_ctx,seed_watch
from test_coverage_and_authorization import LocalSource
from zhiyunbox.checks import (Budget,CheckService,FactReviewIncomplete,review_current_facts)
from zhiyunbox.models import (CheckRun,Document,Evidence,Fact,Notification,OutboxEvent,VerificationStatus,now_iso)
from zhiyunbox.rules import materialize_event,verify_candidate_fact
from zhiyunbox.services import ChangeService
from zhiyunbox.runtime import OutboxConsumer
from zhiyunbox.storage import Store

POSITIVE='一期项目2026年上半年实现营业收入300万元。'
NEGATIVE='一期项目2026年上半年实现营业收入-300万元。'

class LegacyFactReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='zyb-legacy-fact-')
        self.addCleanup(self.temp.cleanup)
        self.ctx=fresh_ctx(self.temp.name,framework_mode='builtin',model_profile='')
        self.addCleanup(self.ctx.close)
        self.watch=seed_watch(self.ctx,mode='income_evidence')
        self.checks=CheckService(self.ctx)

    def history(self,content=NEGATIVE,coverage=None):
        """Simulate old writer's full success and pending local notification."""
        self.doc=Document(doc_id='legacy-doc',company_id='huaxi',project_id='huaxi-p1',
            source_id='isolated-review',published_at='2026-07-01',content=content)
        self.ctx.source=LocalSource([self.doc])
        self.ev=Evidence(evidence_id='legacy-evidence',owner_id=self.ctx.owner_id,watch_id=self.watch.watch_id,
            company_id='huaxi',project_id='huaxi-p1',source_id=self.doc.source_id,doc_id=self.doc.doc_id,
            content=content,document_hash=self.doc.document_hash,published_at=self.doc.published_at,
            read_coverage={'complete':True} if coverage is None else coverage)
        self.fact=Fact(fact_id='legacy-positive',owner_id=self.ctx.owner_id,watch_id=self.watch.watch_id,
            evidence_id=self.ev.evidence_id,company_id='huaxi',project_id='huaxi-p1',
            event_type='project_income',effective_period='2026H1',income_assertion='realized',
            value=300,unit='万元',metric='营业收入',source_span=content,verification_status='accepted',
            note='SIMULATED old accepted record; not new verification')
        self.ctx.store.save_evidence(self.ev);self.ctx.store.save_fact(self.fact)
        self.event=materialize_event(self.ctx.store,self.fact,self.ev)
        self.root=self.ctx.store.find_initial_request(self.ctx.owner_id,self.watch.watch_id,self.watch.version)
        task=next(t for t in self.ctx.store.list_tasks(self.watch.watch_id) if t.kind.value=='retrieval')
        self.old=CheckRun(run_id='legacy-success',task_id=task.task_id,owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id,rule_version=self.watch.version,trigger_reason='initial',
            request_event_id=self.root.event_id,status='committed',source_status='ok',unread_documents=0,
            evidence_ids=[self.ev.evidence_id],fact_ids=[self.fact.fact_id],matched_fact_ids=[self.fact.fact_id],
            decision='matched',finished_at=now_iso(),runtime={'framework':'simulated_legacy','model':'not_called'})
        self.ctx.store.save_run(self.old)
        # Old writer had already acknowledged creation/initial. Normal claim and
        # acknowledgement helpers reproduce that historical state without deletes.
        for event in self.ctx.store.claim_outbox(owner_id=self.ctx.owner_id,claim_owner='legacy-writer'):
            self.ctx.store.finish_outbox(event.event_id,claim_owner='legacy-writer')
        self.note=Notification(notification_id='legacy-note',owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id,rule_version=self.watch.version,event_id=self.event.event_id,
            event_fingerprint=self.event.fingerprint,event_revision=self.event.event_revision,
            evidence_ids=[self.ev.evidence_id],presentation_kind='existing_result',
            after='300万元',
            title='SIMULATED old income +300',body='Original historical body +300, keep unchanged')
        self.ctx.store.save_notification(self.note)
        self.dispatch=OutboxEvent(event_id='legacy-dispatch',owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id,version=self.watch.version,kind='notification.dispatch',
            aggregate_type='notification',aggregate_id=self.note.notification_id,
            payload={'notification_id':self.note.notification_id,'revision':self.note.revision})
        self.ctx.store.enqueue(self.dispatch)

    def test_normal_run_rejects_old_wrong_fact_without_rewriting_history(self):
        self.history()
        raw=self.ctx.store.get_fact(self.fact.fact_id).model_dump_json()
        run=self.checks.run(self.watch.watch_id,'scheduled_review')
        self.assertEqual((run.status,run.decision.value),('committed','unresolved'))
        self.assertEqual(self.ctx.store.get_fact(self.fact.fact_id).model_dump_json(),raw)
        note=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((note.attention_state,note.delivery_state),('withdrawn','cancelled'))
        self.assertEqual((note.title,note.body),(self.note.title,self.note.body))

    def test_completed_wrong_request_executes_again_without_false_success(self):
        self.history()
        run=self.checks.run(self.watch.watch_id,'initial',request_event_id=self.root.event_id)
        self.assertNotEqual(run.run_id,self.old.run_id)
        self.assertFalse(run._request_reused)
        self.assertEqual(run.decision.value,'unresolved')
        self.assertEqual(self.ctx.store.get_fact(self.fact.fact_id).verification_status.value,'accepted')

    def test_correct_old_request_reuses_without_advancing_lease(self):
        self.history(POSITIVE)
        before=self.ctx.store.get_execution(self.ctx.owner_id,self.watch.watch_id).lease_generation
        run=self.checks.run(self.watch.watch_id,'initial',request_event_id=self.root.event_id)
        self.assertEqual(run.run_id,self.old.run_id)
        self.assertTrue(run._request_reused)
        self.assertEqual(self.ctx.source.queries,[])
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id,self.watch.watch_id).lease_generation,before)

    def test_actual_claimed_dispatch_withdraws_wrong_history(self):
        self.history()
        result=OutboxConsumer(self.ctx).process()
        self.assertEqual(result[0]['result'],'blocked_unverified')
        note=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((note.attention_state,note.delivery_state),('withdrawn','cancelled'))
        self.assertEqual(note.body,self.note.body)
        self.assertEqual(self.ctx.store.get_outbox_event(self.dispatch.event_id).status,'done')

    def test_correct_old_pending_dispatch_sent_once(self):
        self.history(POSITIVE)
        consumer=OutboxConsumer(self.ctx)
        self.assertEqual(consumer.process()[0]['result'],'delivered_to_inbox')
        self.assertEqual(consumer.process(),[])
        note=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((note.delivery_state,note.dispatch_claim_generation),('sent',1))

    def test_independent_document_revision_does_not_repeat_completed_request(self):
        self.history(POSITIVE)
        replacement=self.ev.model_copy(update={'evidence_id':'new-document-version',
            'content':'一期项目披露了其它事项。','document_hash':'independent-new-hash'})
        self.ctx.store.save_evidence(replacement)
        self.assertEqual(self.ctx.store.list_current_facts(self.ctx.owner_id,self.watch.watch_id),[])
        run=self.checks.run(self.watch.watch_id,'initial',request_event_id=self.root.event_id)
        self.assertEqual(run.run_id,self.old.run_id)
        self.assertTrue(run._request_reused)
        self.assertEqual(self.ctx.source.queries,[])

    def test_malformed_event_scope_finishes_once_without_releasing_loop(self):
        self.history(POSITIVE)
        with self.ctx.store.tx() as connection:
            connection.execute('DELETE FROM outbox WHERE event_id=?',(self.dispatch.event_id,))
        self.dispatch.watch_id=''
        self.ctx.store.enqueue(self.dispatch)
        consumer=OutboxConsumer(self.ctx)
        result=consumer.process()
        self.assertEqual([r['result'] for r in result],['blocked_event_scope'])
        self.assertEqual(consumer.process(),[])
        self.assertEqual(self.ctx.store.get_outbox_event(self.dispatch.event_id).status,'done')
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).delivery_state,'pending')

    def test_pending_requires_exact_evidence_and_current_event_revision(self):
        self.history(POSITIVE)
        self.note.evidence_ids=['other-evidence']
        self.ctx.store.save_notification(self.note)
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'],'blocked_unverified')
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).title,self.note.title)

    def same_document_amounts(self):
        self.history(NEGATIVE+POSITIVE.replace('300','200'))
        valid=self.fact.model_copy(update={'fact_id':'same-document-valid-200','value':200,
            'source_span':POSITIVE.replace('300','200')})
        self.ctx.store.save_fact(valid)
        materialize_event(self.ctx.store,valid,self.ev)
        return valid

    def test_same_document_valid_amount_cannot_support_wrong_pending_amount(self):
        self.same_document_amounts()
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'],'blocked_unverified')
        note=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((note.after,note.attention_state,note.delivery_state),
                         ('300万元','withdrawn','cancelled'))

    def test_rule_reevaluation_keeps_wrong_history_and_creates_correct_amount(self):
        valid=self.same_document_amounts()
        changes=ChangeService(self.ctx)
        change=changes.propose(self.watch.watch_id,{'reason':'明确修正关注理由'},
                               {'reason':'明确来源'},expected_version=self.watch.version)
        _,watch=changes.apply(change.change_id)
        request=self.ctx.store.find_reevaluation_request(self.ctx.owner_id,watch.watch_id,
                                                        watch.version,change.change_id)
        run=self.checks.run(watch.watch_id,'rule_reevaluation',request_event_id=request.event_id)
        self.assertEqual(run.matched_fact_ids,[valid.fact_id])
        self.assertNotEqual(run.notification_id,self.note.notification_id)
        current=self.ctx.store.get_notification(run.notification_id)
        self.assertEqual((current.after,current.attention_state),('200万元','unread'))
        old=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((old.title,old.body),(self.note.title,self.note.body))
        self.assertEqual(old.attention_state,'withdrawn')

    def test_legacy_missing_conclusion_is_not_guessed(self):
        self.history(POSITIVE)
        self.note.after='';self.ctx.store.save_notification(self.note)
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'],'blocked_unverified')

    def test_sent_history_is_not_rewritten_or_reverified(self):
        self.history()
        self.note.delivery_state='sent'
        self.ctx.store.save_notification(self.note)
        raw=self.note.model_dump_json()
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=AssertionError('historical send')):
            self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'],'already_sent')
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).model_dump_json(),raw)

    def test_claim_taken_during_review_cannot_send(self):
        self.history(POSITIVE)
        other=Store(self.ctx.store.db_path);self.addCleanup(other.close)
        consumer=OutboxConsumer(self.ctx,claim_owner='first-reviewer')
        def take(fact,evidence,watch):
            self.assertTrue(other.release_outbox(self.dispatch.event_id,claim_owner=consumer.claim_owner))
            self.assertEqual(other.claim_outbox(owner_id=self.ctx.owner_id,claim_owner='next-reviewer')[0].event_id,
                             self.dispatch.event_id)
            return verify_candidate_fact(fact,evidence,watch)
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=take):
            self.assertEqual(consumer.process()[0]['result'],'ownership_lost')
        event=self.ctx.store.get_outbox_event(self.dispatch.event_id)
        self.assertEqual((event.status,event.claim_owner),('processing','next-reviewer'))
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).delivery_state,'pending')

    def test_legacy_unknown_coverage_requires_successful_same_scope_receipt(self):
        self.history(POSITIVE,{})
        review=review_current_facts(self.ctx.store,self.watch,self.checks._budget())
        self.assertEqual(review.facts[0].verification_status.value,'accepted')
        self.old.status='failed';self.old.source_status='incomplete';self.ctx.store.save_run(self.old)
        self.assertFalse(review.matches(self.ctx.store,self.watch))
        review=review_current_facts(self.ctx.store,self.watch,self.checks._budget())
        self.assertEqual(review.facts[0].verification_status.value,'unresolved')

    def test_partial_coverage_cannot_borrow_old_success(self):
        self.history(POSITIVE,{'complete':False})
        review=review_current_facts(self.ctx.store,self.watch,self.checks._budget(),
                                    read_evidence_ids=[self.ev.evidence_id])
        self.assertEqual(review.facts[0].verification_status.value,'unresolved')
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'],'blocked_unverified')

    def test_unresolved_history_is_not_promoted_or_materialized_by_review(self):
        self.history(POSITIVE)
        self.fact.verification_status=VerificationStatus.UNRESOLVED
        self.ctx.store.save_fact(self.fact)
        review=review_current_facts(self.ctx.store,self.watch,self.checks._budget())
        self.assertEqual(review.facts[0].verification_status.value,'unresolved')

    def test_dispatch_budget_timeout_preserves_pending_valid_notification(self):
        self.history(POSITIVE)
        self.ctx.settings.max_round_seconds=.01
        def slow(fact,evidence,watch):
            self.assertFalse(self.ctx.store.conn.in_transaction)
            time.sleep(.025)
            return verify_candidate_fact(fact,evidence,watch)
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=slow):
            result=OutboxConsumer(self.ctx).process()
        self.assertEqual(result[0]['result'],'review_incomplete')
        note=self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((note.attention_state,note.delivery_state),('unread','pending'))
        event=self.ctx.store.get_outbox_event(self.dispatch.event_id)
        self.assertEqual(event.status,'pending')
        self.assertGreater(event.available_at,now_iso())

    def test_reuse_timeout_does_not_reset_execution_budget(self):
        self.history(POSITIVE)
        self.ctx.settings.max_round_seconds=.01
        def slow(*args):time.sleep(.025);return verify_candidate_fact(*args)
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=slow):
            run=self.checks.run(self.watch.watch_id,'initial',request_event_id=self.root.event_id)
        self.assertEqual((run.status,run.source_status),('failed','incomplete'))
        self.assertEqual(self.ctx.source.queries,[])
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).attention_state,'unread')

    def test_concurrent_fact_mutation_cannot_authorize_pending_dispatch(self):
        self.history(POSITIVE)
        other=Store(self.ctx.store.db_path);self.addCleanup(other.close)
        changed=False
        def mutate(fact,evidence,watch):
            nonlocal changed
            self.assertFalse(self.ctx.store.conn.in_transaction)
            if not changed:
                changed=True
                latest=other.get_fact(self.fact.fact_id);latest.value=999;other.save_fact(latest)
            return verify_candidate_fact(fact,evidence,watch)
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=mutate):
            result=OutboxConsumer(self.ctx).process()
        self.assertEqual(result[0]['result'],'review_incomplete')
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).delivery_state,'pending')

    def test_verifier_is_outside_write_transactions_on_all_entry_points(self):
        self.history(POSITIVE)
        calls=[]
        def check(*args):
            calls.append(self.ctx.store.conn.in_transaction)
            return verify_candidate_fact(*args)
        with patch('zhiyunbox.checks.verify_candidate_fact',side_effect=check):
            self.checks.run(self.watch.watch_id,'initial',request_event_id=self.root.event_id)
            self.checks.run(self.watch.watch_id,'scheduled_review')
            OutboxConsumer(self.ctx).process()
        self.assertGreaterEqual(len(calls),3)
        self.assertFalse(any(calls))

if __name__=='__main__':unittest.main()
