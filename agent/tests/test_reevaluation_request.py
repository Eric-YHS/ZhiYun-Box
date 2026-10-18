"""A correction's synchronous and queued checks share its exact durable request.

Real orchestration, CheckService, leases and Outbox; controlled local model/source.
No API, real database or timing sleeps. Independent causes remain executable.
"""
from datetime import datetime
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from test_initial_request import CountingSource
from test_business_rules import CREATE_A, fresh_ctx, seed_watch
from test_source_revision import RevisionExtractor
from zhiyunbox.checks import CheckService
from zhiyunbox.models import Document, OutboxEvent, now_iso
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.runtime import OutboxConsumer, SchedulerService, WatchExecutor, recover
from zhiyunbox.services import ChangeService, WatchService


class ReevaluationRequestIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='zyb-reevaluation-')
        self.addCleanup(self.tmp.cleanup)
        self.ctx = fresh_ctx(self.tmp.name, framework_mode='builtin', model_profile='', max_react_rounds=8)
        self.addCleanup(self.ctx.close)
        self.source = CountingSource()
        self.ctx.source = self.source
        self.ctx.extractor = RevisionExtractor()
        self.planner = Mock(wraps=self.ctx.model.plan_tool_call)
        self.ctx.model.plan_tool_call = self.planner
        self.orch = Orchestrator(self.ctx)
        created = self.orch.handle(CREATE_A)
        self.wid = created.data['watch_id']
        OutboxConsumer(self.ctx).process()

    def counts(self):
        return self.source.search_calls, self.planner.call_count

    def correct(self):
        reply = self.orch.handle('我关心的是这条产线能否贡献收入，不是投产就提醒',
                                 active_watch_id=self.wid)
        self.change_id = reply.data['change_id']
        self.event = self.ctx.store.find_reevaluation_request(
            self.ctx.owner_id, self.wid, self.ctx.store.get_watch(self.wid).version, self.change_id)
        self.assertIsNotNone(self.event)
        return reply.data['reevaluation']

    def task(self):
        return next(t for t in self.ctx.store.list_tasks(self.wid) if t.kind.value == 'retrieval')

    def due(self):
        instant = datetime.fromisoformat(self.task().next_run_at)

        class DueDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        return patch('zhiyunbox.models.datetime', DueDateTime)

    def replay(self, event=None):
        return CheckService(self.ctx).run(self.wid, 'rule_reevaluation',
                                          request_event_id=(event or self.event).event_id)

    def test_sync_success_and_queued_reuse_exact_run_without_planning_or_progress_mutation(self):
        sync = self.correct()
        original = self.ctx.store.get_run(sync['run_id'])
        self.assertEqual(original.request_event_id, self.event.event_id)
        self.assertEqual((original.rule_version, original.trigger_reason.value), (2, 'rule_reevaluation'))
        self.assertEqual((original.status, original.source_status), ('committed', 'no_material'))
        counts, tasks = self.counts(), [t.model_dump() for t in self.ctx.store.list_tasks(self.wid)]
        generation = self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation
        recorder = Mock()
        results = OutboxConsumer(self.ctx, scheduler=recorder).process()
        self.assertTrue(any(r.get('run_id') == original.run_id and r.get('request_reused') for r in results))
        self.assertEqual(self.replay().run_id, original.run_id)
        self.assertEqual(self.counts(), counts)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)
        self.assertEqual(self.ctx.store.get_execution(self.ctx.owner_id, self.wid).lease_generation, generation)
        self.assertEqual([t.model_dump() for t in self.ctx.store.list_tasks(self.wid)], tasks)
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, 'done')
        self.assertFalse(self.ctx.store.get_run(original.run_id)._request_reused)
        recorder._record_check.assert_not_called()

    def test_same_failed_root_waits_for_real_due_time_then_retries_once(self):
        self.source.fail = True
        sync = self.correct()
        self.assertEqual((sync['status'], sync['source_status']), ('failed', 'failed'))
        counts, before = self.counts(), self.task().model_dump()
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry')]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].payload['origin_request_event_id'], self.event.event_id)
        self.assertEqual(retries[0].payload['origin_run_id'], sync['run_id'])
        self.source.fail = False
        results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get('deferred') and r.get('origin_request_event_id') == self.event.event_id for r in results))
        self.assertEqual(self.counts(), counts)
        self.assertEqual(self.task().model_dump(), before)
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).available_at, self.task().next_run_at)
        with self.due():
            recovered = OutboxConsumer(self.ctx).process()
        real = [r for r in recovered if r.get('status') == 'committed' and not r.get('request_reused')]
        self.assertEqual(len(real), 1)
        self.assertEqual(self.source.search_calls, counts[0] + 1)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 3)
        self.assertEqual(self.replay().run_id, real[0]['run_id'])
        self.assertIn(self.ctx.store.get_outbox_event(retries[0].event_id).status, ('done', 'cancelled'))

    def test_incomplete_keeps_document_progress_through_backoff_and_recovers(self):
        self.source.docs['partial-doc'] = Document(doc_id='partial-doc', company_id='huaxi', project_id='huaxi-p1',
            source_id=self.source.source_id, published_at='2026-07-01', title='controlled disclosure',
            content='一期项目2026年上半年已实现收入1200万元。')
        self.ctx.extractor.fail = True
        sync = self.correct()
        self.assertEqual((sync['status'], sync['source_status']), ('failed', 'incomplete'))
        before, counts = self.task().model_dump(), self.counts()
        self.assertIn('partial-doc', before['coverage']['document_states'])
        self.assertFalse(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.wid))
        self.ctx.extractor.fail = False
        self.assertTrue(any(r.get('deferred') for r in OutboxConsumer(self.ctx).process()))
        self.assertEqual(self.counts(), counts)
        self.assertEqual(self.task().model_dump(), before)
        with self.due():
            self.assertEqual(self.repair('scheduler'), 0)
            self.assertEqual(self.repair('recover'), 0)
            results = OutboxConsumer(self.ctx).process()
        self.assertEqual(len([r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]), 1)
        self.assertTrue(self.ctx.store.list_facts(self.ctx.owner_id, watch_id=self.wid))
        self.assertEqual(self.task().coverage['unfinished_documents'], 0)

    def test_manual_different_change_source_update_and_legacy_resume_are_independent(self):
        self.source.fail = True
        self.correct()
        self.source.fail = False
        counts = self.counts()
        manual = WatchExecutor(self.ctx).wake(self.wid, 'rule_reevaluation')
        self.assertEqual(manual['request_event_id'], '')
        self.assertFalse(manual['request_reused'])
        for index, payload in enumerate(({'reason':'source_update'},
                {'reason':'rule_reevaluation','change_id':'chg_independent'},
                {'reason':'rule_reevaluation'})):
            self.ctx.store.enqueue(OutboxEvent(event_id=f'out-other-cause-{index}', owner_id=self.ctx.owner_id,
                watch_id=self.wid, aggregate_type='watch', aggregate_id=self.wid, version=2, kind='check.requested',
                payload={'watch_id':self.wid, **payload}))
        results = OutboxConsumer(self.ctx).process()
        self.assertEqual(len([r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]), 3)
        self.assertEqual(self.source.search_calls, counts[0] + 4)
        for index in range(3):
            self.assertEqual(self.ctx.store.get_outbox_event(f'out-other-cause-{index}').status, 'done')

    def test_old_version_does_not_reuse_and_stopped_watch_cannot_run(self):
        self.correct()
        svc = ChangeService(self.ctx)
        next_change = svc.propose(self.wid, {'condition':'production'}, {'condition':'明确改回投产条件'})
        svc.apply(next_change.change_id)
        counts = self.counts()
        run = self.replay()
        self.assertFalse(run._request_reused)
        self.assertEqual(run.rule_version, 3)
        self.assertEqual(self.source.search_calls, counts[0] + 1)
        current = self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, 3, next_change.change_id)
        self.assertNotEqual(self.replay(current).run_id, run.run_id)
        WatchService(self.ctx).stop(self.wid)
        counts = self.counts()
        with self.assertRaises(ValueError):
            self.replay(current)
        self.assertEqual(self.counts(), counts)

    def test_restart_after_sync_commit_uses_persisted_result_before_any_tool(self):
        sync = self.correct()
        self.ctx.close()
        other = fresh_ctx(self.tmp.name, framework_mode='builtin', model_profile='')
        self.addCleanup(other.close)
        other.source = CountingSource()
        other.model.plan_tool_call = Mock(side_effect=AssertionError('reuse before model'))
        results = OutboxConsumer(other).process()
        self.assertTrue(any(r.get('run_id') == sync['run_id'] and r.get('request_reused') for r in results))
        self.assertEqual(other.source.search_calls, 0)
        other.model.plan_tool_call.assert_not_called()
        self.assertEqual(other.store.get_outbox_event(self.event.event_id).status, 'done')

    def test_consumer_crash_before_ack_recovers_the_same_completed_request(self):
        sync = self.correct()
        counts = self.counts()
        finish = self.ctx.store.finish_outbox
        def crash(event_id, **kwargs):
            if event_id == self.event.event_id:
                raise RuntimeError('controlled crash before reevaluation ack')
            return finish(event_id, **kwargs)
        with patch.object(self.ctx.store, 'finish_outbox', side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, 'controlled crash'):
                OutboxConsumer(self.ctx).process()
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, 'processing')
        self.ctx.store.requeue_expired_claims(now='2099-01-01T00:00:00+08:00')
        results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get('run_id') == sync['run_id'] and r.get('request_reused') for r in results))
        self.assertEqual(self.counts(), counts)
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)

    def test_foreign_owner_action_and_cancelled_requests_have_no_tool_access(self):
        self.correct()
        counts = self.counts()
        change = self.ctx.store.get_change(self.change_id)
        self.ctx.store.save_change(change.model_copy(update={'change_id':'chg_foreign', 'owner_id':'other-owner'}))
        self.ctx.store.save_change(change.model_copy(update={'change_id':'chg_other_target',
            'changed_watch_ids':['watch_other'], 'target_watch_ids':['watch_other'], 'watch_id':'watch_other'}))
        for index, patch_values in enumerate(({'owner_id':'other-owner'},
                {'payload':{**self.event.payload,'reason':'source_update'}}, {'status':'cancelled'},
                {'payload':{**self.event.payload,'change_id':''}},
                {'payload':{**self.event.payload,'undo':'yes'}},
                {'payload':{**self.event.payload,'change_id':'chg_foreign'}},
                {'payload':{**self.event.payload,'change_id':'chg_other_target'}}, {'version':3})):
            event = self.event.model_copy(update={'event_id':f'out-invalid-reeval-{index}', **patch_values})
            self.ctx.store.enqueue(event)
            with self.assertRaises((PermissionError, ValueError)):
                self.replay(event)
        self.assertEqual(self.counts(), counts)

    def inflight(self, fail):
        self.source.entered.clear()
        self.source.release = threading.Event()
        self.source.fail = fail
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
            results = OutboxConsumer(self.ctx).process()
            self.assertTrue(any(r.get('status') == 'coalesced' for r in results))
            self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 2)
        finally:
            self.source.release.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.change_id = replies[0].data['change_id']
        self.event = self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, 2, self.change_id)
        return replies[0].data['reevaluation']

    def test_concurrent_claim_coalesces_then_same_root_success_is_reused(self):
        sync = self.inflight(False)
        counts = self.counts()
        self.assertEqual(self.replay().run_id, sync['run_id'])
        self.assertTrue(self.replay()._request_reused)
        self.assertEqual(self.counts(), counts)

    def test_concurrent_claim_does_not_lose_failed_root_recovery(self):
        sync = self.inflight(True)
        self.assertEqual(sync['status'], 'failed')
        self.assertEqual(self.ctx.store.get_outbox_event(self.event.event_id).status, 'done')
        retries = [e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry')]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].payload['origin_request_event_id'], self.event.event_id)
        self.source.fail = False
        with self.due():
            results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get('status') == 'committed' and not r.get('request_reused') for r in results))
        self.assertEqual(len(self.ctx.store.list_runs(self.wid)), 3)

    def test_batch_confirmation_binds_each_actual_target_request(self):
        other = seed_watch(self.ctx, 'yuanlan-p2')
        OutboxConsumer(self.ctx).process()
        svc = ChangeService(self.ctx)
        change = svc.propose(self.wid, {'condition':'income_evidence'}, {'condition':'两条都改成收入条件'},
                             target_watch_ids=[self.wid, other.watch_id])
        reply = self.orch.handle(f'确认 chg={change.change_id} tok={change.confirmation_token}')
        results = reply.data['reevaluations']
        self.assertEqual(len(results), 2)
        self.assertEqual(len({r['request_event_id'] for r in results}), 2)
        for result in results:
            request = self.ctx.store.get_outbox_event(result['request_event_id'])
            self.assertEqual((request.owner_id, request.watch_id, request.version, request.payload['change_id']),
                             (self.ctx.owner_id, result['watch_id'], 2, change.change_id))
        counts = self.counts()
        consumed = OutboxConsumer(self.ctx).process()
        self.assertEqual({r['run_id'] for r in consumed if r.get('request_reused')}, {r['run_id'] for r in results})
        self.assertEqual(self.counts(), counts)

    def test_apply_and_undo_roles_are_distinct_even_with_same_change_id(self):
        self.correct()
        original_event = self.event
        change, watch, conflicts = ChangeService(self.ctx).undo(self.change_id)
        self.assertFalse(conflicts)
        undo = self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, watch.version,
                                                       self.change_id, undo=True)
        self.assertIsNotNone(undo)
        self.assertNotEqual(undo.event_id, original_event.event_id)
        self.assertIsNone(self.ctx.store.find_reevaluation_request(self.ctx.owner_id, self.wid, watch.version,
                                                                   self.change_id, undo=False))
        counts = self.counts()
        result = self.replay(undo)
        self.assertFalse(result._request_reused)
        self.assertEqual((result.rule_version, result.request_event_id), (3, undo.event_id))
        self.assertEqual(self.source.search_calls, counts[0] + 1)

    def repair(self, method):
        if method == 'scheduler':
            return SchedulerService(self.ctx).enqueue_due_checks()
        return recover(self.ctx)['requeued_checks']

    def assert_due_reuses_retry(self, method):
        self.source.fail = True
        self.correct()
        OutboxConsumer(self.ctx).process()
        counts = self.counts()
        self.source.fail = False
        with self.due():
            self.assertEqual(self.repair(method), 0)
            results = OutboxConsumer(self.ctx).process()
        real = [r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]
        self.assertEqual(len(real), 1)
        self.assertEqual(self.source.search_calls, counts[0] + 1)
        self.assertEqual(self.replay().run_id, real[0]['run_id'])
        self.assertEqual(self.task().status.value, 'done')
        self.assertFalse(any(e.payload.get('due_retry') or e.payload.get('recovery')
                             for e in self.ctx.store.list_outbox(self.ctx.owner_id)))

    def test_due_scheduler_reuses_proven_failure_retry_and_runs_once(self):
        self.assert_due_reuses_retry('scheduler')

    def test_due_recover_reuses_proven_failure_retry_and_runs_once(self):
        self.assert_due_reuses_retry('recover')

    def test_processing_retry_claim_is_preserved_by_both_repair_paths(self):
        self.source.fail = True
        self.correct()
        OutboxConsumer(self.ctx).process()
        self.source.fail = False
        with self.due():
            claimed = self.ctx.store.claim_outbox(owner_id=self.ctx.owner_id, claim_owner='real-worker')
            retry = next(e for e in claimed if e.payload.get('retry'))
            counts = self.counts()
            self.assertEqual(self.repair('scheduler'), 0)
            self.assertEqual(self.repair('recover'), 0)
            self.assertEqual(self.counts(), counts)
            current = self.ctx.store.get_outbox_event(retry.event_id)
            self.assertEqual((current.status, current.claim_owner), ('processing', 'real-worker'))
            for event in claimed:
                self.ctx.store.release_outbox(event.event_id, claim_owner='real-worker')
            results = OutboxConsumer(self.ctx).process()
        self.assertEqual(len([r for r in results if r.get('status') == 'committed' and not r.get('request_reused')]), 1)
        self.assertEqual(self.source.search_calls, counts[0] + 1)

    def assert_lost_retry_repaired(self, method):
        self.inflight(True)  # Genuine coalesced root is done; only its later failure retry can recover.
        retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry'))
        # Controlled lost-row fault in this test's temporary database only.
        with self.ctx.store.tx() as connection:
            connection.execute('DELETE FROM outbox WHERE event_id=?', (retry.event_id,))
        self.source.fail = False
        counts = self.counts()
        with self.due():
            self.assertEqual(self.repair(method), 1)
            results = OutboxConsumer(self.ctx).process()
        self.assertEqual(len([r for r in results if r.get('status') == 'committed']), 1)
        self.assertEqual(self.source.search_calls, counts[0] + 1)
        self.assertEqual(self.task().status.value, 'done')

    def test_lost_retry_is_really_repaired_by_scheduler(self):
        self.assert_lost_retry_repaired('scheduler')

    def test_lost_retry_is_really_repaired_by_recover(self):
        self.assert_lost_retry_repaired('recover')

    def test_terminal_retry_does_not_suppress_repair(self):
        self.inflight(True)
        retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry'))
        retry.status = 'cancelled'
        self.ctx.store.enqueue(retry)
        self.source.fail = False
        with self.due():
            self.assertEqual(self.repair('scheduler'), 1)
            results = OutboxConsumer(self.ctx).process()
        self.assertTrue(any(r.get('status') == 'committed' for r in results))
        self.assertEqual(self.ctx.store.get_outbox_event(retry.event_id).status, 'cancelled')

    def test_foreign_retry_owner_does_not_suppress_repair(self):
        self.inflight(True)
        retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry'))
        retry.owner_id = 'other-owner'
        self.ctx.store.enqueue(retry)
        counts = self.counts()
        with self.due():
            self.assertEqual(self.repair('recover'), 1)
        self.assertEqual(self.counts(), counts)

    def test_unproved_retry_root_does_not_suppress_repair(self):
        self.inflight(True)
        retry = next(e for e in self.ctx.store.list_outbox(self.ctx.owner_id) if e.payload.get('retry'))
        retry.payload['origin_request_event_id'] = 'out-unproved-root'
        self.ctx.store.enqueue(retry)
        counts = self.counts()
        with self.due():
            self.assertEqual(self.repair('scheduler'), 1)
        self.assertEqual(self.counts(), counts)


if __name__ == '__main__':
    unittest.main()
