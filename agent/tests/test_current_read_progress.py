"""Current diagnostics distinguish continuation from failure without rewriting history."""
import json

from test_business_rules import Base, seed_watch
from zhiyunbox.models import CheckRun, TaskStatus
from zhiyunbox.status import collect_status, collect_trace


class CurrentReadProgress(Base):
    def setUp(self):
        super().setUp()
        self.watch = seed_watch(self.ctx)
        self.task = next(t for t in self.ctx.store.list_tasks(self.watch.watch_id) if t.kind.value == 'retrieval')

    def set_progress(self, reason, error=''):
        self.task.coverage = {'document_states': {'long-doc': {'status': 'extract_partial', 'error': error,
            'read_coverage': {'complete': False, 'stop_reason': reason, 'next_offset': 200}}}}
        self.task.status = TaskStatus.FAILED
        self.task.last_error = '材料尚未完整读取，进度已保存'
        self.task.next_run_at = '2026-10-18T10:00:00+08:00'
        self.ctx.store.save_task(self.task)

    def summary(self):
        tasks = collect_status(self.ctx)['watches'][0]['tasks']
        return next(t for t in tasks if t['task_id'] == self.task.task_id)

    def test_current_reason_offset_and_retry_time_distinguish_timeout(self):
        for reason, error in [('document_budget', ''), ('request_timeout', '范围[200,300)请求超时')]:
            with self.subTest(reason=reason):
                self.set_progress(reason, error)
                before = self.ctx.store.get_task(self.task.task_id).model_dump_json()
                result = self.summary()
                self.assertEqual(result['read_progress'][0]['stop_reason'], reason)
                self.assertEqual(result['read_progress'][0]['next_offset'], 200)
                self.assertEqual(result['read_progress'][0]['error'], error)
                self.assertEqual(result['next_run_at'], self.task.next_run_at)
                self.assertEqual(result['plan_version'], self.task.plan_version)
                self.assertEqual(self.ctx.store.get_task(self.task.task_id).model_dump_json(), before)

    def test_current_progress_does_not_appear_as_historical_run_evidence(self):
        run = CheckRun(run_id='old-run', owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                       task_id=self.task.task_id, status='failed', source_status='incomplete',
                       rule_version=1, error='旧运行保存的错误')
        self.ctx.store.save_run(run)
        old_trace = collect_trace(self.ctx, run.run_id)
        self.set_progress('request_timeout', 'NEW_CURRENT_TASK_ERROR')
        self.assertEqual(collect_trace(self.ctx, run.run_id), old_trace)
        self.assertNotIn('NEW_CURRENT_TASK_ERROR', json.dumps(old_trace))
        self.assertIn('NEW_CURRENT_TASK_ERROR', json.dumps(self.summary()))

    def test_progress_output_is_bounded_and_omits_completed_documents(self):
        self.set_progress('request_timeout', 'x'*300)
        state = self.task.coverage['document_states']['long-doc']
        self.task.coverage['document_states'] = {f'doc-{i}': state for i in range(8)}
        self.task.coverage['document_states']['done'] = {'read_coverage': {'complete': True}}
        self.ctx.store.save_task(self.task)
        result = self.summary()
        self.assertEqual(len(result['read_progress']), 5)
        self.assertEqual(result['remaining_progress_documents'], 3)
        self.assertTrue(all(len(p['error']) == 200 for p in result['read_progress']))

    def test_foreign_task_cannot_expand_owned_watch_diagnostics(self):
        foreign = self.task.model_copy(update={'task_id': 'foreign-task', 'owner_id': 'another-owner',
            'last_error': 'FOREIGN_PRIVATE_ERROR', 'coverage': {'document_states': {'private-doc': {
                'read_coverage': {'complete': False, 'stop_reason': 'FOREIGN_PRIVATE_REASON'}}}}})
        self.ctx.store.save_task(foreign)
        text = json.dumps(collect_status(self.ctx))
        self.assertNotIn('FOREIGN_PRIVATE', text)
        self.assertNotIn('foreign-task', text)

    def test_old_or_malformed_progress_keeps_basic_status_readable(self):
        for states in ({}, [], {'broken': 'legacy'}, {'broken': {'read_coverage': 'legacy'}}):
            with self.subTest(states=states):
                self.task.coverage = {'document_states': states}
                self.ctx.store.save_task(self.task)
                result = self.summary()
                self.assertNotIn('read_progress', result)
                self.assertEqual(result['task_id'], self.task.task_id)
