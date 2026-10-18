"""Simulated historical receipts; real verification, decisions and claimed Outbox.

Accepted zero-income evidence is true, but cannot authorize an income reminder.
Historical raw records and canonical amount bindings stay unchanged. No API.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / 'tests'))
from test_business_rules import fresh_ctx, seed_watch
from test_coverage_and_authorization import LocalSource
from zhiyunbox.checks import CheckService, review_current_facts
from zhiyunbox.models import CheckRun, Document, Evidence, Fact, Notification, OutboxEvent, now_iso
from zhiyunbox.rules import decide, materialize_event, verify_candidate_fact
from zhiyunbox.runtime import OutboxConsumer


class ConditionSupportGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='condition-guard-')
        self.addCleanup(temp.cleanup)
        self.ctx = fresh_ctx(temp.name, framework_mode='builtin', model_profile='')
        self.addCleanup(self.ctx.close)
        self.watch = seed_watch(self.ctx, mode='income_evidence')
        self.checks = CheckService(self.ctx)

    def history(self, text, value=None, assertion='realized', decision='matched'):
        """Explicit old-writer fixture, not evidence obtained from a real model."""
        store = self.ctx.store
        self.root = store.find_initial_request(self.ctx.owner_id, self.watch.watch_id, self.watch.version)
        for event in store.claim_outbox(owner_id=self.ctx.owner_id, claim_owner='old-writer'):
            store.finish_outbox(event.event_id, claim_owner='old-writer')
        doc = Document(doc_id='history-doc', source_id='isolated', company_id=self.watch.company_id,
                       project_id=self.watch.project_id, published_at='2026-07-01', content=text)
        self.ctx.source = LocalSource([doc])
        self.ev = Evidence(evidence_id='history-evidence', owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                           company_id=self.watch.company_id, project_id=self.watch.project_id,
                           source_id=doc.source_id, doc_id=doc.doc_id, document_hash=doc.document_hash,
                           content=text, read_coverage={'complete': True})
        self.fact = Fact(fact_id='history-fact', owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                         evidence_id=self.ev.evidence_id, company_id=self.watch.company_id,
                         project_id=self.watch.project_id, event_type='project_income', effective_period='2026H1',
                         income_assertion=assertion, value=value, unit='万元', source_span=text,
                         verification_status='accepted')
        store.save_evidence(self.ev); store.save_fact(self.fact)
        event = materialize_event(store, self.fact, self.ev)
        task = next(t for t in store.list_tasks(self.watch.watch_id) if t.kind.value == 'retrieval')
        self.old = CheckRun(run_id='old-success', task_id=task.task_id, owner_id=self.ctx.owner_id,
                            watch_id=self.watch.watch_id, rule_version=self.watch.version,
                            trigger_reason='initial', request_event_id=self.root.event_id,
                            status='committed', source_status='ok', unread_documents=0, decision=decision,
                            evidence_ids=[self.ev.evidence_id], fact_ids=[self.fact.fact_id],
                            matched_fact_ids=[self.fact.fact_id], finished_at=now_iso())
        store.save_run(self.old)
        self.note = Notification(notification_id='old-note', owner_id=self.ctx.owner_id,
                                 watch_id=self.watch.watch_id, rule_version=self.watch.version,
                                 evidence_ids=[self.ev.evidence_id], event_id=event.event_id,
                                 event_fingerprint=event.fingerprint, event_revision=event.event_revision,
                                 after=self.checks._before_after(self.fact)[1], title='Original title',
                                 body='Original body', presentation_kind='existing_result')
        store.save_notification(self.note)
        self.dispatch = OutboxEvent(event_id='old-dispatch', owner_id=self.ctx.owner_id,
                                    watch_id=self.watch.watch_id, version=self.watch.version,
                                    aggregate_type='notification', aggregate_id=self.note.notification_id,
                                    kind='notification.dispatch', payload={'revision': self.note.revision})
        store.enqueue(self.dispatch)
        self.raw = (self.ev.model_dump_json(), self.fact.model_dump_json())

    def assert_history_unchanged(self):
        store = self.ctx.store
        self.assertEqual((store.get_evidence(self.ev.evidence_id).model_dump_json(),
                          store.get_fact(self.fact.fact_id).model_dump_json()), self.raw)
        note = store.get_notification(self.note.notification_id)
        self.assertEqual((note.title, note.body), ('Original title', 'Original body'))

    def test_actual_zero_pending_is_blocked_for_both_old_amount_forms(self):
        for value in (None, 0):
            with self.subTest(value=value):
                # Separate real service/database per historical representation.
                case = type(self)('runTest'); case.setUp()
                try:
                    case.history('一期项目2026年上半年实现营业收入0万元。', value)
                    reviewed = review_current_facts(case.ctx.store, case.watch, case.checks._budget()).facts[0]
                    self.assertEqual(reviewed.verification_status.value, 'accepted')
                    self.assertEqual(decide(case.watch, [reviewed]).state.value, 'not_matched')
                    result = OutboxConsumer(case.ctx).process()
                    self.assertEqual(result[0]['result'], 'blocked_unverified')
                    n = case.ctx.store.get_notification(case.note.notification_id)
                    self.assertEqual((n.attention_state, n.delivery_state), ('withdrawn', 'cancelled'))
                    case.assert_history_unchanged()
                finally:
                    case.doCleanups()

    def test_actual_zero_matched_completed_receipt_is_not_reused(self):
        for value in (None, 0):
            with self.subTest(value=value):
                case = type(self)('runTest'); case.setUp()
                try:
                    case.history('一期项目2026年上半年实现营业收入0万元。', value)
                    run = case.checks.run(case.watch.watch_id, 'initial', request_event_id=case.root.event_id)
                    self.assertNotEqual(run.run_id, case.old.run_id)
                    self.assertFalse(run._request_reused)
                    self.assertEqual((run.status, run.decision.value), ('committed', 'not_matched'))
                    self.assertTrue(case.ctx.source.queries)
                    case.assert_history_unchanged()
                finally:
                    case.doCleanups()

    def test_zero_not_matched_completed_receipt_still_reuses(self):
        self.history('一期项目2026年上半年未实现收入。', 0, assertion='none', decision='not_matched')
        run = self.checks.run(self.watch.watch_id, 'initial', request_event_id=self.root.event_id)
        self.assertEqual(run.run_id, self.old.run_id)
        self.assertTrue(run._request_reused)
        self.assertEqual(self.ctx.source.queries, [])

    def test_normal_commit_retires_true_but_nonmatching_old_notice(self):
        self.history('一期项目2026年上半年未实现收入。', None, assertion='none')
        run = self.checks.run(self.watch.watch_id, 'rule_reevaluation')
        self.assertEqual(run.decision.value, 'not_matched')
        n = self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((n.attention_state, n.delivery_state), ('withdrawn', 'cancelled'))
        self.assertFalse(run.notification_id)
        self.assert_history_unchanged()

    def add_zero_evidence(self, period='2026H1'):
        text = ('一期项目2026年上半年未实现收入。' if period == '2026H1'
                else '一期项目2025年未实现收入。')
        ev = self.ev.model_copy(update={'evidence_id': 'zero-other-doc', 'doc_id': 'zero-other-doc',
                                       'document_hash': 'zero-other-hash', 'content': text})
        fact = Fact.model_validate({**self.fact.model_dump(), 'fact_id': 'zero-other-fact',
                                    'evidence_id': ev.evidence_id, 'income_assertion': 'none', 'value': 0,
                                    'effective_period': period, 'source_span': text})
        self.ctx.store.save_evidence(ev); self.ctx.store.save_fact(fact)
        materialize_event(self.ctx.store, fact, ev)

    def test_same_period_genuine_conflict_cannot_lend_positive_pending_support(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。', 1200)
        self.add_zero_evidence()
        review = review_current_facts(self.ctx.store, self.watch, self.checks._budget())
        self.assertEqual(len([f for f in review.facts if f.verification_status.value == 'accepted']), 2)
        self.assertEqual(decide(self.watch, review.facts).state.value, 'unresolved')
        self.assertEqual(review.supporting_fact_ids, set())
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'], 'blocked_unverified')
        self.assert_history_unchanged()

    def test_other_period_zero_does_not_block_valid_pending(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。', 1200)
        self.add_zero_evidence('2025')
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'], 'delivered_to_inbox')

    def test_ordinary_reevaluation_retires_pending_with_same_period_conflict(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。', 1200)
        self.add_zero_evidence()
        run = self.checks.run(self.watch.watch_id, 'rule_reevaluation')
        self.assertEqual((run.status, run.decision.value, run.notification_id), ('committed', 'unresolved', ''))
        n = self.ctx.store.get_notification(self.note.notification_id)
        self.assertEqual((n.attention_state, n.delivery_state), ('withdrawn', 'cancelled'))
        self.assert_history_unchanged()

    def test_later_conflict_does_not_rewrite_original_completed_receipt(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。', 1200)
        self.add_zero_evidence()
        run = self.checks.run(self.watch.watch_id, 'initial', request_event_id=self.root.event_id)
        self.assertEqual(run.run_id, self.old.run_id)
        self.assertTrue(run._request_reused)
        self.assertEqual(self.ctx.source.queries, [])

    def test_sent_historical_zero_notice_is_not_rewritten_or_resent(self):
        self.history('一期项目2026年上半年未实现收入。', 0, assertion='none')
        self.note.delivery_state = 'sent'; self.ctx.store.save_notification(self.note)
        raw = self.note.model_dump_json()
        self.assertEqual(OutboxConsumer(self.ctx).process()[0]['result'], 'already_sent')
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).model_dump_json(), raw)

    def test_valid_none_pending_and_prior_reuse_keep_canonical_token(self):
        self.history('一期项目2026年上半年已实现营业收入。')
        result = OutboxConsumer(self.ctx).process()
        self.assertEqual(result[0]['result'], 'delivered_to_inbox')
        run = self.checks.run(self.watch.watch_id, 'rule_reevaluation')
        self.assertEqual(run.notification_id, self.note.notification_id)
        self.assertEqual(self.ctx.store.get_notification(self.note.notification_id).after, '金额未披露')
        self.assert_history_unchanged()

    def test_valid_completed_original_support_survives_unrelated_new_revision(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。', 1200)
        self.ctx.store.save_evidence(self.ev.model_copy(update={
            'evidence_id': 'unrelated-new-version', 'document_hash': 'newhash', 'content': '其它公告内容。'}))
        run = self.checks.run(self.watch.watch_id, 'initial', request_event_id=self.root.event_id)
        self.assertEqual(run.run_id, self.old.run_id)
        self.assertTrue(run._request_reused)
        self.assertEqual(self.ctx.source.queries, [])

    def test_none_human_display_neutral_without_replacing_reason_or_native_binding(self):
        self.history('一期项目2026年上半年实现营业收入1200万元。')
        fact = verify_candidate_fact(self.fact.model_copy(deep=True), self.ev, self.watch)
        decision = decide(self.watch, [fact])
        decision.reason = '独立说明保留「金额未披露」原话'
        before, after = self.checks._before_after(fact)
        title, body = self.checks._compose(self.watch, fact, decision, before, after, self.note.presentation_kind)
        self.assertEqual(after, '金额未披露')
        self.assertIn('金额尚未核定', title)
        self.assertIn('现在：金额尚未核定', body)
        self.assertIn('依据：独立说明保留「金额未披露」原话', body)
        self.assertIn(self.fact.source_span, body)
        review = review_current_facts(self.ctx.store, self.watch, self.checks._budget())
        self.assertTrue(self.checks._notification_supports_fact(self.note, fact, review.supporting_fact_ids))


if __name__ == '__main__':
    unittest.main()
