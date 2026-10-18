"""Serial isolated-trial request recovery, with real business state and no API."""
import contextlib
import io
import tempfile
import unittest
from unittest.mock import patch

from test_business_rules import CREATE_A, fresh_ctx
from zhiyunbox import cli
from zhiyunbox.models import DraftStatus, WatchDraft
from zhiyunbox.orchestrator import Orchestrator
from zhiyunbox.services import ChangeService, WatchService


class TrialRequestRecovery(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.ctx = fresh_ctx(self.temporary.name, model_profile='', framework_mode='builtin', framework_model='offline')
        self.addCleanup(self.ctx.close)
        self.orch = Orchestrator(self.ctx)
        self.initial_patcher = patch.object(self.orch.executor, 'initial_check', return_value={'status': 'coalesced'})
        self.initial = self.initial_patcher.start()
        self.addCleanup(self.initial_patcher.stop)

    def request(self, text=CREATE_A, source='corpus'):
        return cli._trial_request(self.ctx, self.orch, source, text)

    def test_repeat_keeps_same_watch_and_does_not_initial_check_twice(self):
        first = self.request()
        second = self.request()
        self.assertEqual(first.data['watch_id'], second.data['watch_id'])
        self.assertTrue(second.data['trial_reused'])
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 1)
        self.initial.assert_called_once()

    def test_repeat_preserves_corrected_condition_reason_and_stopped_status(self):
        wid = self.request().data['watch_id']
        service = ChangeService(self.ctx)
        ch = service.propose(wid, {'condition': 'income_evidence', 'reason': '关心成本改善'},
                             {'condition': '用户明确修改条件', 'reason': '用户明确修改理由'})
        service.apply(ch.change_id)
        WatchService(self.ctx).stop(wid)
        before = self.ctx.store.get_watch(wid).model_dump(mode='json')
        reply = self.request()
        self.assertEqual(reply.data['watch_id'], wid)
        self.assertEqual(self.ctx.store.get_watch(wid).model_dump(mode='json'), before)
        self.assertIn('stopped', reply.text)
        self.assertIn('关心成本改善', reply.text)
        self.initial.assert_called_once()

    def test_saved_initial_failure_reuses_watch_and_existing_retry_without_wake(self):
        # Execute actual CheckService failure through Orchestrator, then retry trial.
        self.initial_patcher.stop()
        from zhiyunbox.sources import SourceUnavailable
        class Source:
            source_id = 'controlled-failure'
            calls = 0
            def search(source, **kwargs):
                source.calls += 1
                raise SourceUnavailable('controlled source failed')
        self.ctx.source = source = Source()
        first = self.request()
        wid = first.data['watch_id']
        self.assertEqual(first.data['first_check']['status'], 'failed')
        before_runs = [r.model_dump(mode='json') for r in self.ctx.store.list_runs(wid)]
        before_calls = source.calls
        self.assertGreater(before_calls, 0)
        second = self.request()
        self.assertEqual(second.data['watch_id'], wid)
        self.assertEqual([r.model_dump(mode='json') for r in self.ctx.store.list_runs(wid)], before_runs)
        self.assertEqual(source.calls, before_calls)
        self.assertTrue(any(t.next_run_at for t in self.ctx.store.list_tasks(wid)))

    def test_pending_clarification_keeps_draft_and_full_bound_reply(self):
        text = '帮我盯住华曦新材料，有收入证据时提醒我'
        first = self.request(text)
        did = first.data['draft_id']
        before = self.ctx.store.get_draft(did).model_dump(mode='json')
        second = self.request(text)
        self.assertEqual(second.data['draft_id'], did)
        self.assertEqual(self.ctx.store.get_draft(did).model_dump(mode='json'), before)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            cli._print_reply(self.ctx, second)
        self.assertIn('--draft', stream.getvalue())
        self.assertIn(did, stream.getvalue())
        self.assertIn('--owner=', stream.getvalue())
        self.initial.assert_not_called()

    def test_ready_crash_window_keeps_saved_draft_and_does_not_create(self):
        key = cli._trial_request_key(self.ctx.owner_id, 'corpus', CREATE_A)
        draft = WatchDraft(draft_id='ready-crash-window', owner_id=self.ctx.owner_id,
                           original_user_text=CREATE_A, status=DraftStatus.READY)
        self.ctx.store.save_draft(draft)
        self.ctx.store.put_idempotent(key, {'draft_id': draft.draft_id, 'version': 1})
        reply = self.request()
        self.assertEqual(reply.data['draft_id'], draft.draft_id)
        self.assertIn('尚未完成', reply.text)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))
        self.initial.assert_not_called()

    def test_unmapped_legacy_or_save_before_key_window_refuses_to_guess_source(self):
        first = self.orch.handle(CREATE_A)  # Legacy ordinary creation with no trial key.
        before = self.ctx.store.get_watch(first.data['watch_id']).model_dump(mode='json')
        for source in ('corpus', 'cninfo'):
            reply = self.request(source=source)
            self.assertEqual(reply.data['status'], 'unbound_trial_request')
            self.assertIn('--draft', reply.text)
            self.assertNotIn('watch_id', reply.data)
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 1)
        self.assertEqual(self.ctx.store.get_watch(first.data['watch_id']).model_dump(mode='json'), before)
        self.initial.assert_called_once()

    def test_other_source_and_text_create_independent_requests(self):
        first = self.request()
        second = self.request(source='cninfo')
        third = self.request(text=CREATE_A.replace('新增产能', '成本改善'))
        self.assertEqual(len({r.data.get('watch_id') for r in (first, second, third)}), 3)
        self.assertEqual(len(self.ctx.store.list_watches(self.ctx.owner_id)), 3)
        self.assertEqual(self.initial.call_count, 3)

    def test_other_owner_is_new_request_in_same_database(self):
        first = self.request()
        other = fresh_ctx(self.temporary.name, owner='other-trial-owner', model_profile='',
                          framework_mode='builtin', framework_model='offline')
        self.addCleanup(other.close)
        orch = Orchestrator(other)
        with patch.object(orch.executor, 'initial_check', return_value={'status': 'coalesced'}):
            second = cli._trial_request(other, orch, 'corpus', CREATE_A)
        self.assertNotEqual(first.data['watch_id'], second.data['watch_id'])
        self.assertEqual(len(other.store.list_watches(other.owner_id)), 1)

    def test_bad_mapping_or_foreign_draft_never_creates(self):
        key = cli._trial_request_key(self.ctx.owner_id, 'corpus', CREATE_A)
        for saved in ({}, {'draft_id': ''}, {'draft_id': 7}):
            self.ctx.store.put_idempotent(key, saved)
            with self.assertRaises(ValueError):
                self.request()
        draft = WatchDraft(draft_id='foreign-draft', owner_id='someone-else', original_user_text=CREATE_A)
        self.ctx.store.save_draft(draft)
        self.ctx.store.put_idempotent(key, {'draft_id': draft.draft_id})
        with self.assertRaises(PermissionError):
            self.request()
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))
        self.initial.assert_not_called()

    def test_cancelled_draft_is_not_reactivated(self):
        key = cli._trial_request_key(self.ctx.owner_id, 'corpus', CREATE_A)
        draft = WatchDraft(draft_id='cancelled-draft', owner_id=self.ctx.owner_id,
                           original_user_text=CREATE_A, status=DraftStatus.CANCELLED)
        self.ctx.store.save_draft(draft)
        self.ctx.store.put_idempotent(key, {'draft_id': draft.draft_id})
        reply = self.request()
        self.assertNotIn('draft_id', reply.data)
        self.assertEqual(self.ctx.store.get_draft(draft.draft_id).status, DraftStatus.CANCELLED)
        self.assertFalse(self.ctx.store.list_watches(self.ctx.owner_id))


if __name__ == '__main__':
    unittest.main()
