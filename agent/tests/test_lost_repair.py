"""Restore a missing writer retry, never guess a cause or reopen a terminal event.

Real services, CheckService, claim/ack, and restart/scheduler repairs; no API.
"""
from datetime import datetime
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from test_initial_request import CountingSource
from test_business_rules import CREATE_A, fresh_ctx
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document, OutboxEvent
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer, SchedulerService, _ensure_failure_retry, recover
from zhiyunbox.services import ChangeService, WatchService
from zhiyunbox.storage import NotFound


class LostFailureRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='zyb-lost-retry-')
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode='builtin', model_profile='', max_react_rounds=8)
        self.addCleanup(self.ctx.close)
        self.ctx.source = self.source = CountingSource()
        self.ctx.extractor = RevisionExtractor()
        self.planner = Mock(wraps=self.ctx.model.plan_tool_call)
        self.ctx.model.plan_tool_call = self.planner
        self.orch = Orchestrator(self.ctx)
        self.wid = self.orch.handle(CREATE_A).data['watch_id']
        OutboxConsumer(self.ctx).process()

    def task(self):
        return next(t for t in self.ctx.store.list_tasks(self.wid) if t.kind.value == 'retrieval')

    def failed_root(self, *, incomplete=False, lose=True):
        if incomplete:
            self.source.docs['partial'] = Document(doc_id='partial', company_id='huaxi', project_id='huaxi-p1',
                source_id=self.source.source_id, title='controlled disclosure', published_at='2026-07-01',
                content='一期项目2026年上半年已实现收入1200万元。')
            self.ctx.extractor.fail = True
        self.source.fail = not incomplete
        self.source.entered.clear()
        self.source.release = threading.Event()
        replies, errors = [], []
        def correct():
            try:
                replies.append(self.orch.handle('我关心的是这条产线能否贡献收入，不是投产就提醒', active_watch_id=self.wid))
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=correct, daemon=True)
        worker.start()
        try:
            self.assertTrue(self.source.entered.wait(5))
            self.assertTrue(any(r.get('status') == 'coalesced' for r in OutboxConsumer(self.ctx).process()))
        finally:
            self.source.release.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        result = replies[0].data['reevaluation']
        self.assertEqual(result['status'], 'failed')
        self.run = self.ctx.store.get_run(result['run_id'])
        self.root = self.ctx.store.get_outbox_event(result['request_event_id'])
        self.assertEqual(self.root.status, 'done')
        self.retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry'))
        self.assertEqual(self.ctx.store.retry_origin(self.retry)[0].event_id, self.root.event_id)
        self.deadline = self.retry.available_at
        self.assertEqual(self.deadline, self.task().next_run_at)
        if lose:
            # Lost-row fault is confined to this test's temporary database.
            with self.ctx.store.tx() as connection:
                connection.execute('DELETE FROM outbox WHERE event_id=?', (self.retry.event_id,))
        self.source.fail = False
        self.ctx.extractor.fail = False

    def due(self):
        instant = datetime.fromisoformat(self.deadline)
        class DueDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
        return patch('zhiyunbox.models.datetime', DueDateTime)

    def assert_one_recovered_run(self, actions):
        counts = self.source.search_calls, self.planner.call_count
        task = self.task().model_dump()
        queued = []
        with self.due():
            for action in actions:
                queued.append(recover(self.ctx)['requeued_checks'] if action == 'recover'
                              else SchedulerService(self.ctx).enqueue_due_checks())
            restored = self.ctx.store.get_outbox_event(self.retry.event_id)
            self.assertEqual((restored.status, restored.available_at), ('pending', self.deadline))
            self.assertEqual(restored.payload, self.retry.payload)
            self.assertEqual(self.task().model_dump(), task)
            self.assertEqual((self.source.search_calls, self.planner.call_count), counts)
            events = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.kind == 'check.requested' and e.status == 'pending']
            self.assertEqual([e.event_id for e in events], [self.retry.event_id])
            results = OutboxConsumer(self.ctx).process()
        real = [r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]
        self.assertEqual(len(real), 1)
        self.assertEqual(real[0]['request_event_id'], self.retry.event_id)
        self.assertEqual(real[0]['origin_request_event_id'], self.root.event_id)
        self.assertEqual(self.source.search_calls, counts[0] + 1)
        self.assertEqual(self.task().status.value, 'done')
        self.assertEqual(queued, [1] + [0] * (len(actions) - 1))

    def test_recover_twice_restores_one_writer_identity_and_runs_once(self):
        self.failed_root()
        self.assert_one_recovered_run(['recover', 'recover'])

    def test_scheduler_then_recover_restores_one_writer_identity_and_runs_once(self):
        self.failed_root()
        self.assert_one_recovered_run(['scheduler', 'recover'])

    def test_incomplete_writer_restores_document_progress_and_its_original_identity(self):
        self.failed_root(incomplete=True)
        self.assertTrue(self.retry.event_id.startswith('out-incomplete-'))
        self.assertTrue(self.retry.payload['incomplete'])
        self.assertIn('partial', self.task().coverage['document_states'])
        self.assert_one_recovered_run(['recover', 'scheduler'])
        self.assertTrue(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.wid))

    def test_restoration_before_due_does_not_reset_or_bypass_original_backoff(self):
        self.failed_root()
        counts = self.source.search_calls, self.planner.call_count
        watch = self.ctx.store.get_watch(self.wid)
        self.assertEqual(_ensure_failure_retry(self.ctx, watch), (True, True))
        self.assertEqual(_ensure_failure_retry(self.ctx, watch), (True, False))
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).available_at, self.deadline)
        self.assertEqual(OutboxConsumer(self.ctx).process(), [])
        self.assertEqual((self.source.search_calls, self.planner.call_count), counts)
        with self.due():
            results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get('status') == 'committed' for r in results))

    def test_two_independent_stores_restore_atomically_without_duplicate_work(self):
        self.failed_root()
        other = fresh_ctx(self.tmp.name, framework_mode='builtin', model_profile='')
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        results, errors = [], []
        def repair(ctx):
            try:
                barrier.wait(5)
                results.append(recover(ctx)['requeued_checks'])
            except Exception as exc:
                errors.append(exc)
        with self.due():
            threads = [threading.Thread(target=repair, args=(ctx,), daemon=True) for ctx in (self.ctx, other)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(6)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), [0, 1])
            before = self.source.search_calls
            consumed = OutboxConsumer(self.ctx).process()
        self.assertEqual(self.source.search_calls, before + 1)
        self.assertEqual(len([r for r in consumed if r.get('status') == 'committed']), 1)

    def test_terminal_and_cancelled_retry_records_are_never_reopened(self):
        self.failed_root(lose=False)
        for status in ('done', 'cancelled'):
            self.retry.status = status
            self.ctx.store.enqueue(self.retry)
            before = self.ctx.store.get_outbox_event(self.retry.event_id).model_dump()
            self.assertEqual(_ensure_failure_retry(self.ctx, self.ctx.store.get_watch(self.wid)), (False, False))
            self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).model_dump(), before)
        with self.due():
            self.assertEqual(recover(self.ctx)['requeued_checks'], 1)
        self.assertEqual(self.ctx.store.get_outbox_event(self.retry.event_id).status, 'cancelled')
        self.assertTrue(any(e.payload.get('recovery') and e.event_id != self.retry.event_id
                            for e in self.ctx.store.list_outbox(self.ctx.owner_id)))

    def test_missing_root_proof_keeps_conservative_recovery_without_guessing_origin(self):
        self.failed_root()
        with self.ctx.store.tx() as connection:
            connection.execute('DELETE FROM outbox WHERE event_id=?', (self.root.event_id,))
        with self.due():
            self.assertEqual(recover(self.ctx)['requeued_checks'], 1)
            results = OutboxConsumer(self.ctx).process()
        with self.assertRaises(NotFound):
            self.ctx.store.get_outbox_event(self.retry.event_id)
        self.assertEqual(len([r for r in results if r.get('status') == 'committed']), 1)
        self.assertTrue(all(not r.get('origin_request_event_id') for r in results))

    def test_cancelled_root_and_invalid_deadline_cannot_restore_a_missing_retry(self):
        self.failed_root()
        task = self.task()
        task.next_run_at = 'invalid'
        self.ctx.store.save_task(task)
        watch = self.ctx.store.get_watch(self.wid)
        self.assertEqual(_ensure_failure_retry(self.ctx, watch), (False, False))
        task.next_run_at = self.deadline
        self.ctx.store.save_task(task)
        self.root.status = 'cancelled'
        self.ctx.store.enqueue(self.root)
        self.assertEqual(_ensure_failure_retry(self.ctx, watch), (False, False))
        with self.assertRaises(NotFound):
            self.ctx.store.get_outbox_event(self.retry.event_id)

    def test_new_version_and_independent_source_update_are_not_absorbed(self):
        self.failed_root()
        self.ctx.store.enqueue(OutboxEvent(event_id='out-independent-source-update', owner_id=self.ctx.owner_id,
            watch_id=self.wid, aggregate_type='watch', aggregate_id=self.wid, version=2, kind='check.requested',
            payload={'watch_id':self.wid,'reason':'source_update'}))
        with self.due():
            self.assertEqual(recover(self.ctx)['requeued_checks'], 1)
            before = self.source.search_calls
            results = OutboxConsumer(self.ctx).process()
        self.assertEqual(self.source.search_calls, before + 2)
        self.assertEqual({r['trigger_reason'] for r in results if r.get('status') == 'committed'},
                         {'source_update', 'scheduled_review'})
        old_watch = self.ctx.store.get_watch(self.wid)
        service = ChangeService(self.ctx)
        change = service.propose(self.wid, {'condition':'production'}, {'condition':'明确改回投产条件'})
        service.apply(change.change_id)
        self.assertEqual(_ensure_failure_retry(self.ctx, old_watch), (False, False))
        before = self.source.search_calls
        self.assertTrue(any(r.get('rule_version') == 3 for r in OutboxConsumer(self.ctx).process()))
        self.assertEqual(self.source.search_calls, before + 1)

    def test_unexpected_error_writer_restores_identity_and_keeps_its_backoff(self):
        service = ChangeService(self.ctx)
        change = service.propose(self.wid, {'condition':'income_evidence'}, {'condition':'明确改为收入条件'})
        service.apply(change.change_id)
        root = self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, 2, change.change_id)
        with patch('zhiyunbox.checks.decide', side_effect=RuntimeError('controlled unexpected decision failure')):
            with self.assertRaisesRegex(RuntimeError, 'controlled unexpected decision failure'):
                CheckService(self.ctx).run(self.wid, 'rule_reevaluation', request_event_id=root.event_id)
        failed = self.ctx.store.latest_request_attempt(self.ctx.owner_id, self.wid, root.event_id, 2)
        self.assertIsNotNone(failed)
        self.assertEqual((failed.status, failed.source_status), ('failed', 'error'))
        retry = self.ctx.store.get_outbox_event(f'out-incomplete-{self.wid}-{failed.run_id}')
        self.assertEqual(self.ctx.store.retry_origin(retry)[0].event_id, root.event_id)
        self.deadline = retry.available_at
        with self.ctx.store.tx() as connection:
            connection.execute('DELETE FROM outbox WHERE event_id=?', (retry.event_id,))
        counts = self.source.search_calls, self.planner.call_count
        self.assertEqual(_ensure_failure_retry(self.ctx, self.ctx.store.get_watch(self.wid)), (True, True))
        restored = self.ctx.store.get_outbox_event(retry.event_id)
        self.assertEqual((restored.available_at, restored.payload), (self.deadline, retry.payload))
        self.assertTrue(any(r.get('deferred') for r in OutboxConsumer(self.ctx).process()))
        self.assertEqual((self.source.search_calls, self.planner.call_count), counts)
        with self.due():
            self.assertEqual(recover(self.ctx)['requeued_checks'], 0)
            results = OutboxConsumer(self.ctx).process()
        self.assertEqual(len([r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]), 1)
        self.assertEqual(self.source.search_calls, counts[0] + 1)


if __name__ == '__main__':
    unittest.main()
