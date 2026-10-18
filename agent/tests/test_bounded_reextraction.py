"""Same-original re-extraction, real storage/verification and no external API.

Only the legacy accepted record is explicitly simulated. All new facts enter
through ExtractionService candidate JSON and ordinary CheckService admission.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import test_legacy_fact_review as legacy_fixtures
NEGATIVE = legacy_fixtures.NEGATIVE
from test_business_rules import fresh_ctx
from test_coverage_and_authorization import LocalSource
from zhiyunbox.extraction import ExtractionService
from zhiyunbox.llm import ModelError
from zhiyunbox.models import Document, Fact, VerificationStatus
from zhiyunbox.models import Notification
from zhiyunbox.rules import materialize_event, verify_candidate_fact, decide
from zhiyunbox.runtime import OutboxConsumer


class CandidateClient:
    name = 'controlled-reread-no-http'
    model = 'test-candidates'

    def __init__(self, *, empty=False, fail_at=0):
        self.calls = 0
        self.empty = empty
        self.fail_at = fail_at

    def complete_json(self, system, user, *, max_tokens, timeout):
        self.calls += 1
        if self.calls == self.fail_at:
            raise ModelError('受控请求失败', category='request_timeout')
        facts = []
        if not self.empty and NEGATIVE in user:
            facts = [{'project_ref': 'huaxi-p1', 'event_type': 'project_income',
                'statement_type': 'actual', 'effective_period': '2026H1',
                'metric': '营业收入', 'income_assertion': 'realized',
                'value': -300, 'unit': '万元', 'source_span': NEGATIVE}]
        return {'facts': facts}


def extractor(ctx, client):
    return ExtractionService(client, ctx.registry, chunk_chars=1400, overlap=100)


def resume_child(input_path, output_path):
    data = json.loads(Path(input_path).read_text(encoding='utf-8'))
    ctx = fresh_ctx(data['root'], owner=data['owner'], framework_mode='builtin', model_profile='')
    try:
        ctx.source = LocalSource([Document.model_validate(data['doc'])])
        client = CandidateClient()
        ctx.extractor = extractor(ctx, client)
        from zhiyunbox.checks import CheckService
        run = CheckService(ctx).run(data['watch'], 'scheduled_review')
        task = next(t for t in ctx.store.list_tasks(data['watch']) if t.kind.value == 'retrieval')
        result = {'run': run.model_dump(mode='json'), 'calls': client.calls,
                  'coverage': task.coverage, 'facts': [f.model_dump(mode='json') for f in
                      ctx.store.list_facts(ctx.owner_id, watch_id=data['watch'])]}
        with Path(output_path).open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False)
    finally:
        ctx.close()


class BoundedReextractionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = legacy_fixtures.LegacyFactReviewTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ctx = self.fixture.ctx
        self.watch = self.fixture.watch
        self.checks = self.fixture.checks

    def history(self, content=NEGATIVE):
        self.fixture.history(content)
        self.client = CandidateClient()
        self.ctx.extractor = extractor(self.ctx, self.client)
        self.fact_raw = self.ctx.store.get_fact(self.fixture.fact.fact_id).model_dump_json()
        self.evidence_raw = self.ctx.store.get_evidence(self.fixture.ev.evidence_id).model_dump_json()

    def task(self):
        return next(t for t in self.ctx.store.list_tasks(self.watch.watch_id) if t.kind.value == 'retrieval')

    def receipts(self):
        return self.task().coverage.get('reread_receipts') or {}

    def run_check(self):
        return self.checks.run(self.watch.watch_id, 'scheduled_review')

    def assert_history_unchanged(self):
        self.assertEqual(self.ctx.store.get_fact(self.fixture.fact.fact_id).model_dump_json(), self.fact_raw)
        self.assertEqual(self.ctx.store.get_evidence(self.fixture.ev.evidence_id).model_dump_json(), self.evidence_raw)

    def test_two_normal_checks_recover_once_and_keep_raw_history(self):
        self.history()
        first = self.run_check()
        second = self.run_check()
        self.assertEqual([(r.status, r.decision.value) for r in (first, second)],
                         [('committed', 'matched'), ('committed', 'matched')])
        self.assertEqual(self.client.calls, 1)
        self.assert_history_unchanged()
        self.assertEqual(len(self.ctx.store.list_evidence(self.ctx.owner_id, self.watch.watch_id)), 1)
        receipt = self.receipts()[self.fixture.ev.evidence_id]
        self.assertIn(self.fixture.fact.fact_id, receipt['fact_fingerprints'])
        self.assertEqual(receipt['semantic_completeness'], 'not_guaranteed')
        current = self.ctx.store.get_fact(first.matched_fact_ids[0])
        self.assertEqual((current.value, current.evidence_id), (-300, self.fixture.ev.evidence_id))

    def test_recovered_new_result_delivers_existing_result_once(self):
        self.history()
        first = self.run_check()
        note = self.ctx.store.get_notification(first.notification_id)
        self.assertEqual((note.after, note.presentation_kind.value, note.trigger_reason),
                         ('-300万元', 'existing_result', 'scheduled_review'))
        self.assertEqual(first.runtime['reread_new_fact_ids'], first.matched_fact_ids)
        OutboxConsumer(self.ctx).process()
        self.assertEqual(self.ctx.store.get_notification(note.notification_id).delivery_state, 'sent')
        second = self.run_check()
        self.assertEqual(second.notification_id, '')
        self.assertNotIn('reread_new_fact_ids', second.runtime)
        self.assertEqual(OutboxConsumer(self.ctx).process(), [])
        self.assertEqual(self.client.calls, 1)
        old = self.ctx.store.get_notification(self.fixture.note.notification_id)
        self.assertEqual((old.title, old.body), (self.fixture.note.title, self.fixture.note.body))
        self.assertEqual((old.attention_state, old.delivery_state), ('withdrawn', 'cancelled'))

    def test_duplicate_latest_good_in_equivalent_unit_does_not_borrow_repair_feedback(self):
        old_text = '一期项目2025年上半年实现营业收入-300万元。'
        good_text = '一期项目2026年上半年实现营业收入200万元。'
        self.history(old_text + good_text)
        old = self.ctx.store.get_fact(self.fixture.fact.fact_id)
        old.effective_period, old.source_span = '2025H1', old_text
        self.ctx.store.save_fact(old)
        self.fact_raw = old.model_dump_json()
        materialize_event(self.ctx.store, old, self.fixture.ev)
        good = old.model_copy(update={'fact_id': 'already-known-good', 'effective_period': '2026H1',
            'value': 200, 'source_span': good_text, 'created_at': '2026-07-01T00:00:00+08:00'})
        verify_candidate_fact(good, self.fixture.ev, self.watch)
        self.ctx.store.save_fact(good)
        event = materialize_event(self.ctx.store, good, self.fixture.ev)
        before, after = self.checks._before_after(good)
        title, body = self.checks._compose(self.watch, good, decide(self.watch, [good]), before, after,
                                         self.fixture.note.presentation_kind)
        delivered = Notification(notification_id='correct-good-already-sent', owner_id=self.ctx.owner_id,
            watch_id=self.watch.watch_id, rule_version=self.watch.version, evidence_ids=[self.fixture.ev.evidence_id],
            event_id=event.event_id, event_fingerprint=event.fingerprint, event_revision=event.event_revision,
            after=after, title=title, body=body, delivery_state='sent', presentation_kind='existing_result')
        self.ctx.store.save_notification(delivered)
        delivered_raw = delivered.model_dump_json()
        def payload(system, user, *, max_tokens, timeout):
            self.client.calls += 1
            common = {'project_ref': 'huaxi-p1', 'event_type': 'project_income',
                'statement_type': 'actual', 'income_assertion': 'realized', 'metric': '营业收入'}
            return {'facts': [dict(common, value=-300, unit='万元', effective_period='2025H1', source_span=old_text),
                dict(common, value=.02, unit='亿元', effective_period='2026H1', source_span=good_text)]}
        self.client.complete_json = payload
        first = self.run_check()
        matched = self.ctx.store.get_fact(first.matched_fact_ids[0])
        self.assertEqual((matched.value, matched.unit), (.02, '亿元'))
        self.assertNotIn(matched.fact_id, first.runtime['reread_new_fact_ids'])
        self.assertEqual(first.notification_id, '')
        OutboxConsumer(self.ctx).process()
        self.run_check()
        self.assertEqual(self.client.calls, 1)
        self.assertEqual(self.ctx.store.get_notification(delivered.notification_id).model_dump_json(), delivered_raw)
        self.assertEqual([n.notification_id for n in self.ctx.store.list_notifications(self.ctx.owner_id)
                          if n.delivery_state == 'sent'], [delivered.notification_id])
        self.assert_history_unchanged()

    def test_empty_complete_extract_is_receipt_not_claimed_semantic_repair(self):
        self.history()
        self.client.empty = True
        self.assertEqual(self.run_check().decision.value, 'unresolved')
        self.assertEqual(self.run_check().decision.value, 'unresolved')
        self.assertEqual(self.client.calls, 1)
        self.assertEqual(self.receipts()[self.fixture.ev.evidence_id]['new_fact_ids'], [])
        self.assert_history_unchanged()

    def test_failure_has_no_receipt_then_real_retry_recovers(self):
        self.history()
        self.client.fail_at = 1
        first = self.run_check()
        self.assertEqual((first.status, first.source_status), ('failed', 'incomplete'))
        self.assertEqual(self.receipts(), {})
        self.assertTrue(self.task().next_run_at)
        self.assert_history_unchanged()
        self.assertEqual(self.run_check().decision.value, 'matched')
        self.assertEqual(self.client.calls, 2)
        self.assertEqual(self.run_check().decision.value, 'matched')
        self.assertEqual(self.client.calls, 2)

    def test_partial_checkpoint_resumes_across_new_process_and_does_not_repeat(self):
        self.history(NEGATIVE + '公开背景说明。' * 330)
        self.client.fail_at = 2
        first = self.run_check()
        self.assertEqual((first.status, first.source_status), ('failed', 'incomplete'))
        self.assertEqual(self.receipts(), {})
        entry = self.task().coverage['document_states'][self.fixture.doc.doc_id]
        self.assertEqual(entry['checkpoint']['completed_chunks'], 1)
        self.assertEqual(entry['reread_target']['evidence_id'], self.fixture.ev.evidence_id)
        root = Path(self.fixture.temp.name)
        input_path = root / 'resume-input.json'
        input_path.write_text(json.dumps({'root': str(root), 'owner': self.ctx.owner_id,
            'watch': self.watch.watch_id, 'doc': self.fixture.doc.model_dump(mode='json')},
            ensure_ascii=False), encoding='utf-8')
        self.ctx.close()
        results = []
        for number in (1, 2):
            output = root / f'child-{number}.json'
            child = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--resume',
                str(input_path), '--out', str(output)], capture_output=True, text=True,
                encoding='utf-8', timeout=30, env={**os.environ, 'PYTHONIOENCODING': 'utf-8',
                    'PYTHONPATH': os.pathsep.join((str(ROOT), str(ROOT / 'tests')))})
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            results.append(json.loads(output.read_text(encoding='utf-8')))
        self.assertEqual([r['run']['decision'] for r in results], ['matched', 'matched'])
        self.assertEqual([r['calls'] for r in results], [1, 0])
        self.assertTrue(results[0]['coverage']['reread_receipts'])
        # The second process still retained both historical objects exactly.
        from zhiyunbox.storage import Store
        store = Store(root / 'test.db')
        try:
            self.assertEqual(store.get_fact(self.fixture.fact.fact_id).model_dump_json(), self.fact_raw)
            self.assertEqual(store.get_evidence(self.fixture.ev.evidence_id).model_dump_json(), self.evidence_raw)
        finally:
            store.close()

    def test_old_complete_checkpoint_cannot_supply_old_candidates(self):
        self.history()
        old_client = CandidateClient(empty=True)
        old = extractor(self.ctx, old_client).extract(self.fixture.doc, self.watch.project_id, timeout=2)
        self.assertTrue(old.coverage['complete'])
        task = self.task()
        task.coverage = {'document_states': {self.fixture.doc.doc_id: {'status': 'extracted',
            'checkpoint': old.checkpoint, 'read_coverage': old.coverage}}}
        self.ctx.store.save_task(task)
        self.assertEqual(self.run_check().decision.value, 'matched')
        self.assertEqual(self.client.calls, 1)

    def test_other_legal_period_and_cross_document_edge_keep_ids(self):
        text = '一期项目2025年上半年实现营业收入500万元。'
        self.history(NEGATIVE + text)
        good = self.fixture.fact.model_copy(update={'fact_id': 'legal-old-period', 'value': 500,
            'effective_period': '2025H1', 'source_span': text})
        verify_candidate_fact(good, self.fixture.ev, self.watch)
        self.assertEqual(good.verification_status, VerificationStatus.ACCEPTED)
        self.ctx.store.save_fact(good)
        materialize_event(self.ctx.store, good, self.fixture.ev)
        original_good = good.model_dump_json()
        correction_text = '一期项目2025年上半年营业收入由500万元更正为600万元。'
        later_ev = self.fixture.ev.model_copy(update={'evidence_id': 'later-legal-correction',
            'doc_id': 'later-doc', 'content': correction_text, 'published_at': '2026-08-01'})
        later = good.model_copy(update={'fact_id': 'legal-correction', 'value': 600,
            'evidence_id': later_ev.evidence_id, 'source_span': correction_text})
        self.ctx.store.save_evidence(later_ev)
        verify_candidate_fact(later, later_ev, self.watch)
        self.ctx.store.save_fact(later)
        materialize_event(self.ctx.store, later, later_ev)
        original_edge = self.ctx.store.get_fact(later.fact_id).contradicts_fact_ids
        self.assertIn(good.fact_id, original_edge)
        self.run_check()
        self.assertEqual(self.ctx.store.get_fact(good.fact_id).model_dump_json(), original_good)
        self.assertEqual(self.ctx.store.get_fact(later.fact_id).contradicts_fact_ids, original_edge)
        self.assertIn(good.fact_id, [f.fact_id for f in self.ctx.store.list_current_facts(
            self.ctx.owner_id, self.watch.watch_id)])
        self.assert_history_unchanged()

    def test_receipt_union_handles_new_rejected_fact_without_erasing_prior(self):
        self.history()
        self.run_check()
        first = self.receipts()[self.fixture.ev.evidence_id]['fact_fingerprints']
        another = self.fixture.fact.model_copy(update={'fact_id': 'another-old-error', 'value': 999})
        self.ctx.store.save_fact(another)
        self.run_check()
        union = self.receipts()[self.fixture.ev.evidence_id]['fact_fingerprints']
        self.assertEqual(set(union), set(first) | {another.fact_id})
        self.assertEqual(self.client.calls, 2)
        self.run_check()
        self.assertEqual(self.client.calls, 2)

    def test_raw_fact_change_requires_new_reread(self):
        self.history()
        self.run_check()
        old = self.ctx.store.get_fact(self.fixture.fact.fact_id)
        old.value = 999
        self.ctx.store.save_fact(old)
        self.run_check()
        self.assertEqual(self.client.calls, 2)
        self.run_check()
        self.assertEqual(self.client.calls, 2)

    def test_partial_or_unknown_source_does_not_trigger_repair(self):
        self.history()
        ev = self.ctx.store.get_evidence(self.fixture.ev.evidence_id)
        ev.read_coverage = {'complete': False}
        self.ctx.store.save_evidence(ev)
        self.run_check()
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.receipts(), {})

    def test_unknown_provider_does_not_trigger_repair(self):
        self.history()
        self.ctx.source.source_id = 'another-provider'
        self.run_check()
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.receipts(), {})

    def test_old_cursor_and_known_hash_cannot_hide_archived_target(self):
        self.history()
        class StrictSource(LocalSource):
            known = None
            def search(source, company_id='', project_id='', since='', limit=20,
                       timeout=None, known_hashes=None):
                source.known = known_hashes
                # Successful query of the current window does not return the old doc.
                return []
        self.ctx.source = StrictSource([self.fixture.doc])
        task = self.task()
        task.source_cursors_by_provider[self.ctx.source.source_id] = '2026-07-01|legacy-doc'
        self.ctx.store.save_task(task)
        run = self.run_check()
        self.assertEqual(run.decision.value, 'matched')
        self.assertNotIn(self.fixture.doc.doc_id, self.ctx.source.known)
        self.assertEqual(self.client.calls, 1)
        self.assert_history_unchanged()

    def test_live_new_hash_wins_and_uses_normal_evidence_version(self):
        self.history()
        newer = self.fixture.doc.model_copy(update={'content': NEGATIVE + '本次补充了背景说明。'})
        self.ctx.source = LocalSource([newer])
        run = self.run_check()
        self.assertEqual(run.decision.value, 'matched')
        current = self.ctx.store.find_evidence_by_doc(self.ctx.owner_id, self.watch.watch_id, newer.doc_id)
        self.assertNotEqual(current.evidence_id, self.fixture.ev.evidence_id)
        self.assertEqual(current.supersedes_evidence_id, self.fixture.ev.evidence_id)
        self.assertEqual(current.content, newer.content)
        self.assertEqual(self.receipts(), {})
        self.assert_history_unchanged()

    def test_live_partial_wins_and_does_not_reread_old_success_as_complete(self):
        self.history()
        partial = self.fixture.doc.model_copy(update={'coverage_complete': False, 'coverage_note': '缺页'})
        self.ctx.source = LocalSource([partial])
        run = self.run_check()
        self.assertEqual((run.status, run.source_status), ('failed', 'incomplete'))
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.receipts(), {})
        self.assert_history_unchanged()

    def test_receipt_and_new_facts_roll_back_together_when_task_save_fails(self):
        self.history()
        original = self.ctx.store.save_task
        def fail_receipt(task):
            if task.coverage.get('reread_receipts'):
                raise RuntimeError('controlled receipt write failure')
            return original(task)
        with patch.object(self.ctx.store, 'save_task', side_effect=fail_receipt):
            run = self.run_check()
        self.assertEqual((run.status, run.source_status), ('failed', 'incomplete'))
        self.assertEqual(self.receipts(), {})
        self.assertEqual([f.fact_id for f in self.ctx.store.list_facts(self.ctx.owner_id,
            watch_id=self.watch.watch_id)], [self.fixture.fact.fact_id])
        self.assert_history_unchanged()
        self.assertEqual(self.run_check().decision.value, 'matched')
        self.assertEqual(self.client.calls, 2)

    def test_expired_budget_does_not_treat_unfinished_review_as_disproof(self):
        self.history()
        self.ctx.settings.max_round_seconds = 0
        run = self.run_check()
        self.assertEqual((run.status, run.source_status), ('failed', 'incomplete'))
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.receipts(), {})

    def test_source_failure_prevents_archived_reread_and_success_watermark(self):
        self.history()
        def fail(**kwargs):
            raise RuntimeError('controlled source failure')
        self.ctx.source.search = fail
        run = self.run_check()
        self.assertEqual((run.status, run.source_status), ('failed', 'failed'))
        self.assertEqual(self.client.calls, 0)
        self.assertEqual(self.receipts(), {})
        self.assertEqual(self.task().last_success_at, '')

    def test_current_verify_is_reused_and_repair_verify_is_outside_write_tx(self):
        self.history()
        old_calls = []
        def business(fact, evidence, watch):
            if fact.fact_id == self.fixture.fact.fact_id:
                old_calls.append(fact.fact_id)
            self.assertFalse(self.ctx.store.conn.in_transaction)
            return verify_candidate_fact(fact, evidence, watch)
        def new(fact, evidence, watch):
            self.assertFalse(self.ctx.store.conn.in_transaction)
            return verify_candidate_fact(fact, evidence, watch)
        with patch('zhiyunbox.checks.verify_candidate_fact', side_effect=business), \
             patch('zhiyunbox.react.verify_candidate_fact', side_effect=new):
            self.assertEqual(self.run_check().decision.value, 'matched')
        self.assertEqual(old_calls, [self.fixture.fact.fact_id])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--resume', required=True)
    parser.add_argument('--out', required=True)
    args = parser.parse_args()
    resume_child(args.resume, args.out)
